from __future__ import annotations

from services import inspection_service as service


def test_parse_statuses_drops_unknown_and_uses_defaults():
    assert service._parse_statuses("registered,unknown, trial") == ("registered", "trial")
    assert service._parse_statuses("") == service.DEFAULT_STATUSES


def test_update_settings_normalizes_values(monkeypatch):
    saved: dict[str, str] = {}

    monkeypatch.setattr(service.config_store, "set_many", lambda data: saved.update(data))
    monkeypatch.setattr(
        service.config_store,
        "get",
        lambda key, default="": saved.get(key, default),
    )

    settings = service.update_settings(
        {
            "inspection_enabled": True,
            "inspection_interval_minutes": 0,
            "inspection_concurrency": 999,
            "inspection_delay_seconds": -1,
            "inspection_account_statuses": ["registered", "nope"],
            "inspection_chat2api_token": "secret-token",
        }
    )

    assert saved["inspection_enabled"] == "1"
    assert saved["inspection_interval_minutes"] == "1"
    assert saved["inspection_concurrency"] == "20"
    assert saved["inspection_delay_seconds"] == "0.0"
    assert saved["inspection_account_statuses"] == "registered"
    assert settings.chat2api_token == "secret-token"


def test_update_settings_does_not_clear_chat2api_token(monkeypatch):
    saved: dict[str, str] = {"inspection_chat2api_token": "existing"}
    monkeypatch.setattr(service.config_store, "set_many", lambda data: saved.update(data))
    monkeypatch.setattr(
        service.config_store,
        "get",
        lambda key, default="": saved.get(key, default),
    )

    settings = service.update_settings({"inspection_chat2api_token": ""})

    assert saved["inspection_chat2api_token"] == "existing"
    assert settings.chat2api_token == "existing"


def test_update_settings_normalizes_account_filters(monkeypatch):
    saved: dict[str, str] = {}
    monkeypatch.setattr(service.config_store, "set_many", saved.update)
    monkeypatch.setattr(service.config_store, "get", lambda key, default="": saved.get(key, default))

    settings = service.update_settings(
        {
            "inspection_plus_status": "PLUS_ACTIVE,free",
            "inspection_sms_verified": "TRUE",
            "inspection_two_factor_status": "bound,pending",
            "inspection_quality_status": "degraded",
            "inspection_cleanup_status": "unknown-value",
        }
    )

    assert saved["inspection_plus_status"] == "plus_active,free"
    assert saved["inspection_sms_verified"] == "true"
    assert saved["inspection_two_factor_status"] == "bound,pending"
    assert saved["inspection_quality_status"] == "degraded"
    assert saved["inspection_cleanup_status"] == ""
    assert settings.plus_status == ("plus_active", "free")
    assert settings.sms_verified == "true"
    assert settings.two_factor_status == ("bound", "pending")
    assert settings.quality_status == ("degraded",)
    assert settings.cleanup_status == ()


def test_chat2api_url_rejects_non_http_urls():
    try:
        service._validate_webhook_url("file:///tmp/tokens.json")
    except ValueError as exc:
        assert "URL" in str(exc)
    else:
        raise AssertionError("invalid URL was accepted")


def test_public_config_masks_chat2api_token():
    settings = service.InspectionSettings(chat2api_token="secret-token")
    public = settings.public_dict()

    assert public["chat2api_token_configured"] is True
    assert public["chat2api_token_masked"] == "sec***ken"
    assert "secret-token" not in str(public)


def test_chat2api_protocol_normalization():
    assert service._normalize_chat2api_protocol("WEBHOOK") == "webhook"
    assert service._normalize_chat2api_protocol("chatgpt2api") == "chatgpt2api"
    assert service._normalize_chat2api_protocol("unknown") == "chatgpt2api"


def test_only_sms_verified_setting_defaults_off_and_round_trips(monkeypatch):
    saved: dict[str, str] = {}
    monkeypatch.setattr(service.config_store, "set_many", saved.update)
    monkeypatch.setattr(service.config_store, "get", lambda key, default="": saved.get(key, default))

    settings = service.update_settings({"inspection_only_sms_verified": "1"})
    assert settings.only_sms_verified is True
    assert settings.public_dict()["only_sms_verified"] is True

    settings = service.update_settings({"inspection_only_sms_verified": "0"})
    assert settings.only_sms_verified is False


def test_inspection_ccfp_settings_round_trip(monkeypatch):
    saved: dict[str, str] = {}
    monkeypatch.setattr(service.config_store, "set_many", saved.update)
    monkeypatch.setattr(service.config_store, "get", lambda key, default="": saved.get(key, default))

    settings = service.update_settings(
        {
            "inspection_ccfp_enabled": "1",
            "inspection_ccfp_level": "FULL",
            "inspection_ccfp_model": "",
            "inspection_ccfp_auto_mark_questionable": "1",
        }
    )

    assert saved["inspection_ccfp_enabled"] == "1"
    assert saved["inspection_ccfp_level"] == "full"
    assert saved["inspection_ccfp_model"] == "gpt-5.5"
    assert saved["inspection_ccfp_auto_mark_questionable"] == "1"
    assert settings.ccfp_enabled is True
    assert settings.ccfp_level == "full"
    assert settings.ccfp_model == "gpt-5.5"
    assert settings.ccfp_auto_mark_questionable is True


def test_prepare_ccfp_batch_respects_switch(monkeypatch):
    from services import ccfingerprint_check as ccfp

    calls = {}
    batch = object()

    def fake_build(level, model, **kwargs):
        calls.update({"level": level, "model": model, **kwargs})
        return batch

    monkeypatch.setattr(ccfp, "build_batch", fake_build)

    assert service.prepare_ccfp_batch(service.InspectionSettings()) is None
    assert service.prepare_ccfp_batch(
        service.InspectionSettings(
            ccfp_enabled=True,
            ccfp_level="standard",
            ccfp_model="gpt-5.5",
            ccfp_auto_mark_questionable=True,
        )
    ) is batch
    assert calls == {
        "level": "standard",
        "model": "gpt-5.5",
        "auto_mark_questionable": True,
    }


def test_select_account_ids_only_sms_verified_filters_before_limit(monkeypatch):
    class FakeRow:
        def __init__(self, row_id, verified):
            self.id = row_id
            self.email = f"user{row_id}@example.com"
            self._verified = verified

        def get_extra(self):
            return {"sms_verification": {"verified": self._verified}}

    rows = [FakeRow(1, False), FakeRow(2, True), FakeRow(3, True)]

    class FakeResult:
        def order_by(self, *_args):
            return self

        def all(self):
            return rows

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def exec(self, *_args):
            return FakeResult()

    monkeypatch.setattr(service, "Session", lambda *_args, **_kwargs: FakeSession())
    found, missing = service.select_account_ids(
        statuses=["registered"],
        only_sms_verified=True,
        max_accounts=1,
    )
    assert found == [2]
    assert missing == []


def test_select_account_ids_applies_plan_sms_2fa_and_quality_filters(monkeypatch):
    class FakeRow:
        def __init__(self, row_id, plus_status, verified, quality=""):
            self.id = row_id
            self.email = f"user{row_id}@example.com"
            self.platform = "chatgpt"
            self.status = "registered"
            self._extra = {
                "plus_check": {"status": plus_status},
                "sms_verification": {"verified": verified},
                "totp_secret": "totp",
                "chatgpt_quality_mark": {"status": quality} if quality else {},
            }

        def get_extra(self):
            return self._extra

    rows = [
        FakeRow(1, "plus_active", False, "normal"),
        FakeRow(2, "plus_active", True, "degraded"),
        FakeRow(3, "free", True, "degraded"),
    ]

    class FakeResult:
        def order_by(self, *_args):
            return self

        def all(self):
            return rows

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def exec(self, *_args):
            return FakeResult()

    monkeypatch.setattr(service, "Session", lambda *_args, **_kwargs: FakeSession())
    found, missing = service.select_account_ids(
        statuses=["registered"],
        plus_status=["plus_active", "free"],
        sms_verified="true",
        two_factor_status=["bound", "pending"],
        quality_status="degraded",
        max_accounts=2,
    )

    assert found == [2, 3]
    assert missing == []


def test_chat2api_protocol_payload_modes(monkeypatch):
    calls = []

    class Response:
        status_code = 200

    def fake_post(url, **kwargs):
        calls.append(kwargs["json"])
        return Response()

    monkeypatch.setattr(service.requests, "post", fake_post)
    account = service.SimpleNamespace(
        email="a@example.com", user_id="u", token="at", extra={"access_token": "at"},
        access_token="at", refresh_token="rt", id_token="id", session_token="", client_id="cid",
    )
    for protocol in ("chatgpt2api", "webhook"):
        ok, _ = service._upload_chat2api(
            account,
            {"auth": {}, "subscription": {}, "codex": {}},
            service.InspectionSettings(chat2api_enabled=True, chat2api_protocol=protocol, chat2api_url="https://example.com/import"),
        )
        assert ok is True
    assert list(calls[0]) == ["accounts"]
    assert isinstance(calls[1], dict) and "platform" in calls[1]


def test_select_account_ids_includes_web_pool_only_when_rt_ready(monkeypatch):
    class FakeRow:
        def __init__(self, row_id, with_rt):
            self.id = row_id
            self.email = f"web{row_id}@example.com"
            self.platform = "chatgpt"
            self.status = "registered"
            self._extra = {
                "account_purpose": "chatgpt_web_pool",
                "chatgpt_web_only": True,
                "access_token": "at",
            }
            if with_rt:
                self._extra["refresh_token"] = "rt"

        def get_extra(self):
            return self._extra

    rows = [FakeRow(1, False), FakeRow(2, True)]

    class FakeResult:
        def order_by(self, *_args):
            return self

        def all(self):
            return rows

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def exec(self, *_args):
            return FakeResult()

    monkeypatch.setattr(service, "Session", lambda *_args, **_kwargs: FakeSession())
    found, missing = service.select_account_ids(statuses=["registered"])

    assert found == [2]
    assert missing == []


def test_probe_persistence_can_skip_status_policy_for_web_pool():
    from services.chatgpt_sync import update_account_model_local_probe

    class FakeAccount:
        def __init__(self):
            self.status = "registered"
            self.extra = {"account_purpose": "chatgpt_web_pool"}
            self.updated_at = None

        def get_extra(self):
            return self.extra

        def set_extra(self, extra):
            self.extra = extra

    probe = {"auth": {"http_status": 401}, "codex": {}}

    keep = FakeAccount()
    update_account_model_local_probe(keep, probe, apply_status=False)
    assert keep.status == "registered"
    assert keep.extra["chatgpt_local"] == probe

    applied = FakeAccount()
    update_account_model_local_probe(applied, probe)
    assert applied.status == "invalid"


def test_web_pool_helper_is_available_at_module_scope():
    from services.chatgpt_account_purpose import is_web_pool_account

    assert service.is_web_pool_account is is_web_pool_account


def test_select_account_ids_includes_web_pool_with_rt_even_when_invalid(monkeypatch):
    class FakeRow:
        def __init__(self, row_id, status, with_rt):
            self.id = row_id
            self.email = f"web{row_id}@example.com"
            self.platform = "chatgpt"
            self.status = status
            self._extra = {"account_purpose": "chatgpt_web_pool"}
            if with_rt:
                self._extra["refresh_token"] = "rt"

        def get_extra(self):
            return self._extra

    rows = [
        FakeRow(1, "invalid", True),
        FakeRow(2, "invalid", False),
        FakeRow(3, "deleted", True),
    ]

    class FakeResult:
        def order_by(self, *_args):
            return self

        def all(self):
            return rows

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def exec(self, *_args):
            return FakeResult()

    monkeypatch.setattr(service, "Session", lambda *_args, **_kwargs: FakeSession())
    found, missing = service.select_account_ids(statuses=["invalid"])

    assert found == [1]
    assert missing == []


def test_web_pool_probe_never_downgrades_but_can_upgrade():
    from services.chatgpt_sync import update_account_model_local_probe

    class FakeAccount:
        def __init__(self, status):
            self.status = status
            self.extra = {"account_purpose": "chatgpt_web_pool"}
            self.updated_at = None

        def get_extra(self):
            return self.extra

        def set_extra(self, extra):
            self.extra = extra

    unauthorized = {"auth": {"state": "unauthorized", "http_status": 401}, "codex": {}}
    invalid = FakeAccount("invalid")
    update_account_model_local_probe(
        invalid, unauthorized, apply_status=True, allow_status_downgrade=False
    )
    assert invalid.status == "invalid"

    deleted = FakeAccount("deleted")
    update_account_model_local_probe(
        deleted, unauthorized, apply_status=True, allow_status_downgrade=False
    )
    assert deleted.status == "deleted"

    healthy = {"auth": {"state": "access_token_valid", "http_status": 200}, "codex": {}}
    revoked = FakeAccount("invalid")
    update_account_model_local_probe(
        revoked, healthy, apply_status=True, allow_status_downgrade=False
    )
    assert revoked.status == "registered"
