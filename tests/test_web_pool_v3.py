"""Offline yukkcat v3 contract tests; no remote project or user database is used.

The projections below mirror the confirmed management API. In particular, v3
never echoes an access token, uses backend_status/available for account state,
and confirms imports through the returned receipt, not an input account ID.
"""
import base64
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from core import db
from core.task_runtime import RegisterTaskControl
from platforms.chatgpt import status_probe, token_refresh
from services import chatgpt_web_pool as service
from services.chatgpt_account_purpose import WEB_POOL_PURPOSE, credential_fingerprint


BASE_URL = "https://pool.example.invalid/management"
ADMIN_TOKEN = "offline-admin-token"
REMOTE_ID = "acct_saved"
_DEFAULT = object()


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(service, "engine", engine)
    monkeypatch.setattr(db, "engine", engine)
    saved = {}
    monkeypatch.setattr(service.config_store, "get", lambda key, default="": saved.get(key, default))
    monkeypatch.setattr(service.config_store, "get_all", lambda: dict(saved))
    monkeypatch.setattr(service.config_store, "set_many", saved.update)
    monkeypatch.setattr(requests.Session, "request", Mock(side_effect=AssertionError("real HTTP forbidden")))
    monkeypatch.setattr(token_refresh.cffi_requests.Session, "get", Mock(side_effect=AssertionError("real session HTTP forbidden")))
    monkeypatch.setattr(status_probe.cffi_requests, "get", Mock(side_effect=AssertionError("real probe HTTP forbidden")))
    yield saved
    engine.dispose()


def settings(**changes):
    return service.WebPoolSettings(**{
        "base_url": BASE_URL, "admin_token": ADMIN_TOKEN, "delay_seconds": 0,
        "request_timeout": 5, **changes,
    })


def v3_item(remote_id="acct_new", *, quota=5, available=True, unknown=False,
            unlimited=False, backend_status="正常", **changes):
    return {
        "id": remote_id, "email": "same@example.invalid", "user_id": "user-1",
        "backend_status": backend_status,
        "status_category": {"正常": "normal", "限流": "limited", "异常": "abnormal", "禁用": "disabled"}[backend_status],
        "available": available, "quota_remaining": quota, "quota_unknown": unknown,
        "quota_unlimited": unlimited,
        "quota_state": "unlimited" if unlimited else "unknown" if unknown else "known",
        **changes,
    }


def v3_page(items=(), *, total=None, page=1, page_size=500, **changes):
    total = len(items) if total is None else total
    return {"items": list(items), "total": total, "all_total": total,
            "page": page, "page_size": page_size, **changes}


def imported(item=None, **changes):
    item = v3_item() if item is None else item
    return {"added": 1, "skipped": 0, "synced": 1, "updated_ids": [item["id"]],
            "removed_ids": [], "errors": [], "events": [], "items": [item], **changes}


def local_account(config=None, *, token="new-web-at", state=None, email="same@example.invalid"):
    config = config or settings()
    extra = {
        "access_token": token, "refresh_token": "local-chatgpt-rt",
        "mail_refresh_token": "local-mailbox-rt", "mail_password": "local-mailbox-password",
        "session_token": "local-session", "cookies": "local-cookie",
        "account_purpose": WEB_POOL_PURPOSE, "chatgpt_web_only": True,
        "chatgpt_web_pool_target": config.target_id,
    }
    if state is not None:
        extra["sync_statuses"] = {"chatgpt2api": deepcopy(state)}
    with Session(service.engine) as session:
        row = db.AccountModel(platform="chatgpt", email=email, password="local-account-password",
                              user_id="user-1", token=token, status="registered")
        row.set_extra(extra)
        session.add(row)
        session.commit()
        session.refresh(row)
        return row


def resync_account(config=None, **changes):
    state = {
        "remote_id": REMOTE_ID, "protocol": "yukkcat_v3", "imported": True,
        "ready": False, "needs_resync": True, "uncertain": False,
        "credential_fingerprint": credential_fingerprint("previous-web-at"),
        **changes,
    }
    return local_account(config, state=state)


def sync_state(account_id):
    with Session(service.engine) as session:
        return session.get(db.AccountModel, account_id).get_extra()["sync_statuses"]["chatgpt2api"]


def mock_http(monkeypatch, handler):
    calls = []

    def request(session, method, url, **kwargs):
        assert url.startswith(BASE_URL + "/api/accounts")
        assert session.trust_env is False
        assert kwargs["allow_redirects"] is False
        assert kwargs["headers"]["Authorization"] == f"Bearer {ADMIN_TOKEN}"
        # Each request must remain within the configured timeout; polling may
        # shorten it to the remaining overall operation deadline.
        assert 0 < kwargs["timeout"] <= 5
        parts = urlsplit(url)
        call = {"method": method, "path": parts.path.removeprefix("/management"),
                "query": parse_qs(parts.query), "payload": deepcopy(kwargs.get("json"))}
        calls.append(call)
        value = handler(call)
        if isinstance(value, Exception):
            raise value
        status, body = value if isinstance(value, tuple) else (200, value)
        return SimpleNamespace(status_code=status, json=lambda: deepcopy(body))

    monkeypatch.setattr(requests.Session, "request", request)
    return calls


def scripted_http(monkeypatch, responses):
    steps = iter(responses)

    def handler(call):
        method, path, response = next(steps)
        assert (call["method"], call["path"]) == (method, path)
        return response

    return mock_http(monkeypatch, handler)


def run(config, register=None):
    return service.replenish(
        config, control=RegisterTaskControl(), log=lambda _: None,
        register=register if register is not None else Mock(side_effect=AssertionError("real registration forbidden")),
        progress=lambda _: None, should_continue=lambda: True,
    )


def assert_pending_resync(row, config):
    state = sync_state(row.id)
    assert state["imported"] is True
    assert state["remote_id"] == REMOTE_ID
    assert state["needs_resync"] is True
    assert state["ready"] is False
    assert state["credential_fingerprint"] == credential_fingerprint("previous-web-at")
    assert service.pending_count(config) == 1


@pytest.mark.parametrize("protocol", ["auto", "legacy", "yukkcat_v3"])
def test_protocol_setting_round_trips_without_exposing_admin_token(protocol):
    config = settings(protocol=protocol)
    service.save_settings(config)
    assert service.WebPoolSettings.from_store().protocol == protocol
    assert config.public_dict()["protocol"] == protocol
    assert ADMIN_TOKEN not in str(config.public_dict())


@pytest.mark.parametrize("is_v3", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_auto_detects_both_protocols_including_empty_inventory(monkeypatch, is_v3, empty):
    data = v3_page([] if empty else [v3_item()]) if is_v3 else {
        "items": [] if empty else [{"status": "正常", "quota": 5, "access_token": "old-at"}],
    }
    scripted_http(monkeypatch, [("GET", "/api/accounts", data)])
    result = service.check_quota(settings())
    assert result["protocol"] == ("yukkcat_v3" if is_v3 else "legacy")
    assert result["total_accounts"] == (0 if empty else 1)
    assert result["remaining_quota"] == (0 if empty else 5)


@pytest.mark.parametrize("protocol,data", [
    ("legacy", v3_page([v3_item()])),
    ("yukkcat_v3", {"items": [{"status": "正常", "quota": 5, "access_token": "legacy-at"}]}),
])
def test_explicit_protocol_mismatch_fails_before_registration(monkeypatch, protocol, data):
    scripted_http(monkeypatch, [("GET", "/api/accounts", data)])
    register = Mock()
    with pytest.raises(service.PoolError):
        run(settings(protocol=protocol), register)
    register.assert_not_called()
    assert service.daily_used() == 0


def test_v3_backend_status_and_available_override_legacy_fields_and_quota(monkeypatch):
    items = [
        v3_item("acct_zero", quota=0, available=True, status="禁用"),
        v3_item("acct_blocked", quota=100, available=False, status="正常"),
        v3_item("acct_limited", quota=100, available=False, backend_status="限流"),
        v3_item("acct_abnormal", quota=100, available=False, backend_status="异常"),
        v3_item("acct_disabled", quota=100, available=False, backend_status="禁用"),
    ]
    scripted_http(monkeypatch, [("GET", "/api/accounts", v3_page(items))])
    snapshot = service.check_quota(settings())
    assert snapshot["normal_accounts"] == 2
    assert snapshot["available_accounts"] == 1
    assert snapshot["remaining_quota"] == 0
    assert snapshot["limited_accounts"] == snapshot["abnormal_accounts"] == snapshot["disabled_accounts"] == 1


def test_all_pages_contribute_to_snapshot_and_cached_summary(monkeypatch):
    calls = scripted_http(monkeypatch, [
        ("GET", "/api/accounts", v3_page([v3_item("acct_1", quota=2), v3_item("acct_2", quota=3)], total=5, page_size=2)),
        ("GET", "/api/accounts", v3_page([v3_item("acct_3", quota=7), v3_item("acct_4", quota=11)], total=5, page=2, page_size=2)),
        ("GET", "/api/accounts", v3_page([v3_item("acct_5", quota=13)], total=5, page=3, page_size=2)),
    ])
    config = settings()
    snapshot = service.check_quota(config)
    assert snapshot["total_accounts"] == snapshot["available_accounts"] == 5
    assert snapshot["remaining_quota"] == 36
    assert [call["query"] for call in calls[1:]] == [
        {"page": ["2"], "page_size": ["2"]}, {"page": ["3"], "page_size": ["2"]},
    ]
    assert service.last_snapshot(config) == snapshot
    assert "access_token" not in str(service.last_snapshot(config))


@pytest.mark.parametrize("bad_page", [
    pytest.param(v3_page([v3_item("acct_1")], total=2, page=2, page_size=1), id="duplicate-id"),
    pytest.param(v3_page([v3_item("acct_2")], total=3, page=2, page_size=1), id="changed-total"),
    pytest.param(v3_page([v3_item("acct_2")], total=2, page=2, page_size=1, all_total=3), id="changed-all-total"),
    pytest.param(v3_page([v3_item("acct_2")], total=2, page=2, page_size=2), id="changed-page-size"),
    pytest.param(v3_page([v3_item("acct_2")], total=2, page=1, page_size=1), id="wrong-page"),
    pytest.param(v3_page([], total=2, page=2, page_size=1), id="early-empty-page"),
    pytest.param(v3_page([v3_item("acct_2"), v3_item("acct_3")], total=2, page=2, page_size=1), id="extra-items"),
    pytest.param({"items": None}, id="bad-items"),
    pytest.param((503, {}), id="later-page-http-error"),
    pytest.param(requests.Timeout("private-upstream-url"), id="later-page-timeout"),
    pytest.param({"items": [], "error": "private-upstream-error"}, id="later-page-business-error"),
])
def test_inconsistent_or_failed_pagination_never_becomes_zero(monkeypatch, bad_page):
    scripted_http(monkeypatch, [
        ("GET", "/api/accounts", v3_page([v3_item("acct_1")], total=2, page_size=1)),
        ("GET", "/api/accounts", bad_page),
    ])
    config = settings(target_value=100)
    register = Mock()
    with pytest.raises(service.PoolError):
        run(config, register)
    register.assert_not_called()
    assert service.daily_used() == 0
    assert service.last_snapshot(config) is None


@pytest.mark.parametrize("changes", [
    {"page_size": 501}, {"page_size": 0}, {"page_size": True}, {"page": 2},
    {"total": -1}, {"total": True}, {"all_total": True},
])
def test_invalid_pagination_metadata_stops_before_registering(monkeypatch, changes):
    scripted_http(monkeypatch, [("GET", "/api/accounts", v3_page([], **changes))])
    register = Mock()
    with pytest.raises(service.PoolError):
        run(settings(), register)
    register.assert_not_called()
    assert service.daily_used() == 0


@pytest.mark.parametrize("changes", [
    {"available": "true"}, {"quota_unknown": 0}, {"quota_unlimited": "false"},
    {"quota_remaining": None}, {"quota_remaining": True}, {"backend_status": "unexpected"}, {"id": ""},
])
def test_invalid_v3_item_never_triggers_registration(monkeypatch, changes):
    item = v3_item()
    item.update(changes)
    scripted_http(monkeypatch, [("GET", "/api/accounts", v3_page([item]))])
    register = Mock()
    with pytest.raises(service.PoolError):
        run(settings(), register)
    register.assert_not_called()


@pytest.mark.parametrize("unknown,unlimited", [(True, False), (False, True), (True, True)])
def test_unknown_and_unlimited_are_explicit_and_block_numeric_refill(monkeypatch, unknown, unlimited):
    item = v3_item(quota=0, unknown=unknown, unlimited=unlimited)
    mock_http(monkeypatch, lambda call: v3_page([item]))
    config = settings(target_mode="quota", target_value=10)
    snapshot = service.check_quota(config)
    assert snapshot["remaining_quota"] is None
    assert snapshot["quota_known"] is False
    assert snapshot["unknown_quota_accounts"] == int(unknown and not unlimited)
    assert snapshot["unlimited_accounts"] == int(unlimited)
    assert snapshot["available_accounts"] == 1
    assert service.last_snapshot(config)["remaining_quota"] is None
    register = Mock()
    with pytest.raises(service.PoolError):
        run(config, register)
    register.assert_not_called()
    assert service.daily_used() == 0


@pytest.mark.parametrize("unknown,unlimited", [(True, False), (False, True), (True, True)])
def test_available_account_target_accepts_unknown_or_unlimited_quota(monkeypatch, unknown, unlimited):
    mock_http(monkeypatch, lambda call: v3_page([v3_item(quota=0, unknown=unknown, unlimited=unlimited)]))
    register = Mock()
    result = run(settings(target_mode="available_accounts", target_value=1), register)
    assert result.attempts == result.registrations == 0
    assert result.snapshot["available_accounts"] == 1
    register.assert_not_called()
    assert service.daily_used() == 0


def test_available_mode_can_import_pending_unknown_quota_account(monkeypatch):
    config = settings(target_mode="available_accounts", target_value=2)
    pending = local_account(config)
    items = [v3_item("acct_existing", quota=0, unlimited=True)]
    calls = []

    def handler(call):
        calls.append(call)
        if call["method"] == "GET":
            return v3_page(items)
        assert call["path"] == "/api/accounts"
        item = v3_item("acct_new", quota=0, unknown=True)
        items.append(item)
        return imported(item)

    mock_http(monkeypatch, handler)
    register = Mock()
    result = run(config, register)
    assert result.success == 1
    assert result.registrations == 0
    assert result.snapshot["available_accounts"] == 2
    assert result.snapshot["remaining_quota"] is None
    assert sync_state(pending.id)["remote_id"] == "acct_new"
    assert service.pending_count(config) == 0
    register.assert_not_called()
    assert len([call for call in calls if call["method"] == "POST"]) == 1


def test_import_sends_only_at_email_and_records_returned_stable_id(monkeypatch):
    config = settings(protocol="yukkcat_v3")
    row = local_account(config)
    calls = scripted_http(monkeypatch, [("POST", "/api/accounts", imported())])
    result = service.upload_account(row.id, config, service.WebPoolClient(config))
    assert calls[0]["payload"] == {
        "accounts": [{"access_token": "new-web-at", "email": row.email}],
        "sync_after_import": True, "return_items": True,
    }
    assert result["ready"] is True
    state = sync_state(row.id)
    assert state["remote_id"] == "acct_new"
    assert state["protocol"] == "yukkcat_v3"
    assert state["credential_fingerprint"] == credential_fingerprint("new-web-at")
    assert state["needs_resync"] is False
    assert state["uncertain"] is False
    assert service.pending_count(config) == 0
    for secret in ("new-web-at", "local-account-password", "local-chatgpt-rt", "local-mailbox-rt", "local-session", "local-cookie"):
        assert secret not in str(state)
    for secret in ("local-account-password", "local-mailbox-password", "local-chatgpt-rt", "local-mailbox-rt", "local-session", "local-cookie"):
        assert secret not in str(calls)


def test_same_email_different_tokens_use_each_mutations_id_projection(monkeypatch):
    config = settings(protocol="yukkcat_v3")
    first = local_account(config, token="first-at")
    second = local_account(config, token="second-at")
    calls = scripted_http(monkeypatch, [
        ("POST", "/api/accounts", imported(v3_item("acct_first"))),
        ("POST", "/api/accounts", imported(v3_item("acct_second"))),
    ])
    client = service.WebPoolClient(config)
    service.upload_account(first.id, config, client)
    service.upload_account(second.id, config, client)
    assert sync_state(first.id)["remote_id"] == "acct_first"
    assert sync_state(second.id)["remote_id"] == "acct_second"
    assert [call["payload"]["accounts"][0]["access_token"] for call in calls] == ["first-at", "second-at"]
    assert service.pending_count(config) == 0


def test_duplicate_token_import_can_confirm_a_skipped_account_without_token_echo(monkeypatch):
    config = settings(protocol="yukkcat_v3")
    row = local_account(config)
    scripted_http(monkeypatch, [("POST", "/api/accounts", imported(added=0, skipped=1))])
    result = service.upload_account(row.id, config, service.WebPoolClient(config))
    assert result["imported"] is True
    assert result["remote_id"] == "acct_new"


@pytest.mark.parametrize("key,bad", [
    ("added", -1), ("added", True), ("skipped", "0"), ("synced", None),
    ("updated_ids", []), ("updated_ids", ["acct_wrong"]), ("removed_ids", ["acct_new"]),
    ("errors", {}), ("events", {}), ("items", [v3_item("acct_wrong")]),
])
def test_malformed_or_unconfirmed_import_retains_local_pending_account(monkeypatch, key, bad):
    config = settings(protocol="yukkcat_v3")
    row = local_account(config)
    response = imported()
    response[key] = bad
    scripted_http(monkeypatch, [("POST", "/api/accounts", response)])
    with pytest.raises(service.PoolError):
        service.upload_account(row.id, config, service.WebPoolClient(config))
    state = sync_state(row.id)
    assert state["imported"] is False
    assert state["ready"] is False
    assert state["uncertain"] is True
    assert service.pending_count(config) == 1


def test_import_with_sync_errors_is_not_counted_as_ready(monkeypatch):
    config = settings(protocol="yukkcat_v3")
    response = imported(errors=[{"id": "acct_new", "error": "refresh failed"}])
    scripted_http(monkeypatch, [("POST", "/api/accounts", response)])
    result = service.upload_account(local_account(config).id, config, service.WebPoolClient(config))
    assert result["ready"] is False


@pytest.mark.parametrize("available,quota", [(True, 0), (False, 100)])
def test_v3_import_readiness_uses_available_and_not_positive_quota(monkeypatch, available, quota):
    config = settings(protocol="yukkcat_v3", target_mode="available_accounts")
    response = imported(v3_item(available=available, quota=quota))
    scripted_http(monkeypatch, [("POST", "/api/accounts", response)])
    result = service.upload_account(local_account(config).id, config, service.WebPoolClient(config))
    assert result["imported"] is True
    assert result["ready"] is available


@pytest.mark.parametrize("old_id,uncertain", [(REMOTE_ID, False), ("stale-id", True), ("", False)])
def test_resync_imports_directly_without_using_old_id(monkeypatch, old_id, uncertain):
    config = settings(protocol="yukkcat_v3")
    row = resync_account(config, remote_id=old_id, uncertain=uncertain)
    calls = scripted_http(monkeypatch, [("POST", "/api/accounts", imported())])
    assert service.upload_account(row.id, config, service.WebPoolClient(config))["ready"]
    assert calls[0]["payload"]["accounts"] == [{"access_token": row.token, "email": row.email}]
    state = sync_state(row.id)
    assert state["remote_id"] == "acct_new" and not state["needs_resync"]
    assert state["credential_fingerprint"] == credential_fingerprint(row.token)


def test_resync_above_target_without_registering(monkeypatch):
    config = settings(target_value=1)
    row = resync_account(config)
    healthy = v3_page([v3_item()])
    calls = scripted_http(monkeypatch, [
        ("GET", "/api/accounts", healthy), ("GET", "/api/accounts", healthy),
        ("POST", "/api/accounts", imported()), ("GET", "/api/accounts", healthy),
    ])
    result = run(config)
    assert result.success == 1 and result.registrations == 0
    assert len([entry for entry in calls if entry["method"] == "POST"]) == 1
    assert not sync_state(row.id)["needs_resync"]


def test_unconfirmed_resync_retains_local_pending_account_and_stops_registration(monkeypatch):
    config = settings(target_value=10)
    row = resync_account(config)
    scripted_http(monkeypatch, [
        ("GET", "/api/accounts", v3_page()), ("GET", "/api/accounts", v3_page()),
        ("POST", "/api/accounts", requests.Timeout("not confirmed")),
    ])
    result = run(config)
    assert result.retryable_failure and result.registrations == result.success == service.daily_used() == 0
    assert_pending_resync(row, config)


def test_legacy_auto_detection_upload_and_quota_semantics_remain_compatible(monkeypatch):
    config = settings()
    row = local_account(config, token="legacy-at")
    legacy = {"status": "正常", "quota": 5, "access_token": "legacy-at"}
    calls = scripted_http(monkeypatch, [
        ("GET", "/api/accounts", {"items": [legacy, {"status": "限流", "quota": 99}]}),
        ("POST", "/api/accounts", {"added": 1, "skipped": 0, "refreshed": 1, "errors": [], "items": [legacy]}),
    ])
    client = service.WebPoolClient(config)
    snapshot = client.snapshot()
    assert snapshot["protocol"] == "legacy"
    assert snapshot["remaining_quota"] == 5
    assert snapshot["available_accounts"] == 1
    result = service.upload_account(row.id, config, client)
    assert result["ready"] is True
    assert calls[-1]["payload"] == {"accounts": [{"access_token": "legacy-at", "email": row.email}]}
    assert service.pending_count(config) == 0


def test_legacy_uncertain_import_reconciles_exact_token_without_another_post(monkeypatch):
    config = settings(protocol="legacy")
    row = local_account(config, token="legacy-at", state={"imported": False, "uncertain": True})
    calls = scripted_http(monkeypatch, [("GET", "/api/accounts", {
        "items": [{"status": "正常", "quota": 5, "access_token": "legacy-at"}],
    })])
    result = service.upload_account(row.id, config, service.WebPoolClient(config))
    assert result["ready"] is True
    assert len(calls) == 1
    assert sync_state(row.id)["uncertain"] is False


def test_legacy_unknown_quota_still_fails_closed(monkeypatch):
    scripted_http(monkeypatch, [("GET", "/api/accounts", {
        "items": [{"status": "正常", "quota": 0, "image_quota_unknown": True}],
    })])
    register = Mock()
    with pytest.raises(service.PoolError):
        run(settings(), register)
    register.assert_not_called()
    assert service.daily_used() == 0


def set_local(row, *, status=None, **overrides):
    with Session(service.engine) as session:
        stored = session.get(db.AccountModel, row.id)
        if status is not None:
            stored.status = status
        stored.set_extra({**stored.get_extra(), **overrides})
        session.add(stored)
        session.commit()


def recovery_auth(monkeypatch, *, session_status=200, profile_status=200,
                  profile=_DEFAULT, access_token="recovered-at"):
    session_http = Mock(return_value=SimpleNamespace(status_code=session_status, json=lambda: {"accessToken": access_token}))
    profile = {"id": "user-1", "email": "same@example.invalid"} if profile is _DEFAULT else profile
    profile_http = Mock(return_value=SimpleNamespace(status_code=profile_status, text=json.dumps(profile), headers={}))
    monkeypatch.setattr(token_refresh.cffi_requests.Session, "get", session_http)
    monkeypatch.setattr(status_probe.cffi_requests, "get", profile_http)
    monkeypatch.setattr(token_refresh.TokenRefreshManager, "refresh_by_oauth_token", Mock(side_effect=AssertionError("OAuth forbidden")))
    return session_http, profile_http


def web_jwt(user_id="user-1", email="same@example.invalid", *, expiry=4_000_000_000, other_id=None):
    claims = {
        "exp": expiry,
        "https://api.openai.com/auth": {"user_id": user_id, "chatgpt_user_id": other_id or user_id},
        "https://api.openai.com/profile": {"email": email, "email_verified": True},
    }
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


@pytest.mark.parametrize("start,saved_id", [("invalid", "stale-id"), ("expired", ""), ("missing", None)])
def test_recovery_saves_local_identity_before_import_without_remote_account_lookup(monkeypatch, start, saved_id):
    config = settings(target_value=5)
    token = web_jwt(expiry=1) if start == "expired" else "" if start == "missing" else web_jwt()
    state = {"imported": True, "remote_id": saved_id, "ready": True} if saved_id is not None else None
    row = local_account(config, token=token, state=state)
    if start == "invalid":
        set_local(row, status="invalid")
    recovered = web_jwt(expiry=4_000_000_001)
    auth, me = recovery_auth(monkeypatch, access_token=recovered)
    healthy = v3_item("acct_recovered")
    # Neither unrelated remote states nor a stale saved ID select local work.
    remote = [v3_item("stale-id", available=False, backend_status="异常", status_reason_code="auth_invalid")]

    def handler(call):
        assert call["path"] == "/api/accounts"
        if call["method"] == "GET":
            return v3_page(remote)
        assert call["method"] == "POST"
        with Session(service.engine) as session:
            assert session.get(db.AccountModel, row.id).token == recovered
        assert sync_state(row.id)["auth_recovery"]["outcome"] == "verified"
        assert call["payload"] == {"accounts": [{"access_token": recovered, "email": row.email}],
                                   "sync_after_import": True, "return_items": True}
        remote.append(healthy)
        return imported(healthy)

    calls = mock_http(monkeypatch, handler)
    assert run(config).success == 1
    assert service.daily_used() == 0
    assert [call["method"] for call in calls] == ["GET", "POST", "GET"]
    assert sync_state(row.id)["remote_id"] == "acct_recovered"
    assert run(config).attempts == 0  # a stale prior local 401/status is not a new failure
    auth.assert_called_once()
    me.assert_called_once()
    assert not any(value in str(service.last_snapshot(config)) for value in (row.email, "acct_recovered", "user-1"))


def test_remote_abnormal_record_does_not_select_local_recovery(monkeypatch):
    config = settings(target_value=5)
    row = local_account(config, token=web_jwt(), state={"imported": True, "ready": True, "remote_id": REMOTE_ID})
    abnormal = v3_item(REMOTE_ID, available=False, backend_status="异常", status_reason_code="auth_invalid")
    other = v3_item("another", email="another@example.invalid", user_id="user-2")
    calls = scripted_http(monkeypatch, [("GET", "/api/accounts", v3_page([abnormal, other]))])
    auth, me = recovery_auth(monkeypatch)
    assert run(config).attempts == 0
    auth.assert_not_called()
    me.assert_not_called()
    assert len(calls) == 1 and sync_state(row.id)["ready"] is True


@pytest.mark.parametrize("status", ["deleted", "banned", "deactivated", "wrong-target", "no-session"])
def test_local_deleted_or_ineligible_accounts_are_not_retried_or_uploaded(monkeypatch, status):
    config = settings(target_value=5)
    row = local_account(config, token=web_jwt(expiry=1), state={"imported": True, "needs_resync": True})
    if status == "deactivated":
        set_local(row, chatgpt_local={"auth": {"state": "account_deactivated"}})
    elif status == "wrong-target":
        set_local(row, chatgpt_web_pool_target="different-target")
    elif status == "no-session":
        set_local(row, session_token="")
    else:
        set_local(row, status=status)
    calls = scripted_http(monkeypatch, [("GET", "/api/accounts", v3_page([v3_item()]))])
    auth, me = recovery_auth(monkeypatch)
    assert run(config).attempts == 0
    assert len(calls) == 1
    auth.assert_not_called()
    me.assert_not_called()


@pytest.mark.parametrize("failure", ["session-401", "no-at", "me-401", "deactivated", "session-429", "me-503", "identity"])
def test_unusable_local_credentials_never_uploaded(monkeypatch, failure):
    config = settings(target_value=5)
    row = local_account(config, token=web_jwt(expiry=1))
    profile = ( {"email": "wrong@example.invalid", "id": "user-1"} if failure == "identity"
               else {"error": {"code": "account_deactivated"}} if failure == "deactivated" else _DEFAULT)
    auth, _ = recovery_auth(monkeypatch, session_status={"session-401": 401, "session-429": 429}.get(failure, 200),
                            access_token="" if failure == "no-at" else "recovered-at", profile=profile,
                            profile_status={"me-401": 401, "me-503": 503, "deactivated": 403}.get(failure, 200))
    calls = mock_http(monkeypatch, lambda call: v3_page([v3_item()]))
    result = run(config)
    assert result.success == result.registrations == service.daily_used() == 0
    assert all(call["method"] == "GET" for call in calls)
    with Session(service.engine) as session:
        stored = session.get(db.AccountModel, row.id)
        assert stored.token == row.token
        assert (stored.status == "deleted") == (failure == "deactivated")
    if failure in {"session-401", "no-at", "me-401", "deactivated"}:
        assert not result.retryable_failure
        assert run(config).attempts == 0
        auth.assert_called_once()
    else:
        assert result.retryable_failure
        assert run(config).retryable_failure
        assert auth.call_count == 2


def test_retry_after_unconfirmed_import_uses_same_verified_at_without_refresh(monkeypatch):
    config = settings(target_value=5)
    row = local_account(config, token="")
    auth, me = recovery_auth(monkeypatch)
    first = scripted_http(monkeypatch, [
        ("GET", "/api/accounts", v3_page()),
        ("POST", "/api/accounts", requests.Timeout("private upstream response")),
    ])
    result = run(config)
    assert result.retryable_failure and result.registrations == service.daily_used() == 0
    assert "private upstream response" not in str(result)
    assert sync_state(row.id)["auth_recovery"]["outcome"] == "verified"
    with Session(service.engine) as session:
        assert session.get(db.AccountModel, row.id).token == "recovered-at"
    second = scripted_http(monkeypatch, [
        ("GET", "/api/accounts", v3_page()), ("POST", "/api/accounts", imported(skipped=1, added=0)),
        ("GET", "/api/accounts", v3_page([v3_item()])),
    ])
    assert run(config).success == 1
    assert first[-1]["payload"] == second[1]["payload"]
    auth.assert_called_once()
    assert me.call_count == 2


def test_remote_read_failure_does_not_lose_local_recovery(monkeypatch):
    config = settings(target_value=5)
    row = local_account(config, token="")
    recovery_auth(monkeypatch)
    calls = scripted_http(monkeypatch, [("GET", "/api/accounts", (503, {}))])
    with pytest.raises(service.PoolError, match="503"):
        run(config)
    assert [call["method"] for call in calls] == ["GET"]
    assert sync_state(row.id)["auth_recovery"]["outcome"] == "verified"
    with Session(service.engine) as session:
        assert session.get(db.AccountModel, row.id).token == "recovered-at"
    assert service.daily_used() == 0


def test_unknown_quota_blocks_new_registration_after_local_recovery(monkeypatch):
    config = settings(target_value=5)
    local_account(config, token="")
    recovery_auth(monkeypatch)
    item = v3_item(unknown=True)
    calls = scripted_http(monkeypatch, [
        ("GET", "/api/accounts", v3_page()), ("POST", "/api/accounts", imported(item)),
        ("GET", "/api/accounts", v3_page([item])),
    ])
    with pytest.raises(service.QuotaUnavailable):
        run(config)
    assert len(calls) == 3 and service.daily_used() == 0


def test_nonready_import_does_not_poison_verified_local_credentials_or_reimport_each_round(monkeypatch):
    config = settings(target_value=5, max_attempts_per_run=1)
    row = local_account(config, token="")
    auth, _ = recovery_auth(monkeypatch)
    item = v3_item(available=False, backend_status="异常")
    scripted_http(monkeypatch, [
        ("GET", "/api/accounts", v3_page()), ("POST", "/api/accounts", imported(item)),
        ("GET", "/api/accounts", v3_page([item])),
    ])
    assert run(config).success == 0
    state = sync_state(row.id)
    assert not state["ready"] and "auth_recovery" not in state
    healthy = v3_page([v3_item()])
    scripted_http(monkeypatch, [("GET", "/api/accounts", healthy)])
    assert run(config).attempts == 0
    auth.assert_called_once()


def test_local_probe_detects_revoked_unexpired_at_before_registration(monkeypatch):
    config = settings(target_value=5)
    old = web_jwt()
    row = local_account(config, token=old, state={"imported": True, "ready": True})
    timeline = []
    fresh = web_jwt(expiry=4_000_000_001)

    def probe(_url, *, headers, **kwargs):
        token = headers["Authorization"].removeprefix("Bearer ")
        timeline.append("probe-old" if token == old else "probe-fresh")
        return SimpleNamespace(status_code=401 if token == old else 200,
                               text=json.dumps({"id": "user-1", "email": row.email}), headers={})

    def refresh(*args, **kwargs):
        timeline.append("session")
        return SimpleNamespace(status_code=200, json=lambda: {"accessToken": fresh})

    def request(call):
        assert call["path"] == "/api/accounts"
        if call["method"] == "GET":
            return v3_page([v3_item()] if "import" in timeline else [])
        with Session(service.engine) as session:
            assert session.get(db.AccountModel, row.id).token == fresh
        timeline.append("import")
        return imported()

    monkeypatch.setattr(status_probe.cffi_requests, "get", probe)
    monkeypatch.setattr(token_refresh.cffi_requests.Session, "get", refresh)
    mock_http(monkeypatch, request)
    assert service.check_quota(config)["available_accounts"] == 0 and timeline == []
    assert run(config).success == 1 and service.daily_used() == 0
    assert timeline == ["probe-old", "session", "probe-fresh", "import"]


def test_healthy_probe_budget_rotates_and_does_not_resend_same_at(monkeypatch):
    config = settings(target_value=5, max_attempts_per_run=2)
    monkeypatch.setattr(service, "_LOCAL_PROBE_LIMIT", 1)
    rows = [local_account(config, email=f"u{i}@example.invalid", token=web_jwt(f"user-{i+2}", f"u{i}@example.invalid"),
                          state={"imported": True}) for i in range(2)]
    for i, row in enumerate(rows):
        with Session(service.engine) as session:
            stored = session.get(db.AccountModel, row.id)
            stored.user_id = f"user-{i+2}"
            session.add(stored)
            session.commit()
    observed = []

    def probe(_url, *, headers, **kwargs):
        token = headers["Authorization"].removeprefix("Bearer ")
        idx = next(i for i, row in enumerate(rows) if row.token == token)
        observed.append(idx)
        return SimpleNamespace(status_code=200, headers={}, text=json.dumps({"id": f"user-{idx+2}", "email": rows[idx].email}))

    monkeypatch.setattr(status_probe.cffi_requests, "get", probe)
    calls = mock_http(monkeypatch, lambda call: v3_page())
    register = Mock(return_value=None)
    assert run(config, register).registrations == 1
    assert run(config, register).registrations == 1
    assert observed == [0, 1]
    assert all(call["method"] == "GET" for call in calls)
