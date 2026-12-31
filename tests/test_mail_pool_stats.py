"""邮箱池统计回归：仅使用临时 SQLite / 临时池文件，不启动真实应用或访问邮箱。"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, select
from sqlmodel import create_engine

from core import applemail_pool
from core.db import AccountModel, OutlookAccountModel
from services.mail_imports import providers
from services.mail_imports.schemas import MailImportSnapshotRequest


STATS_FIELDS = ("used", "available", "in_use", "failed", "disabled", "other")
SENSITIVE_KEYS = {
    "password", "client_id", "refresh_token", "mailapi_url", "access_token", "token",
}
SECRET_VALUES = {
    "password": "offline-pool-credential-sentinel",
    "client_id": "offline-client-sentinel",
    "refresh_token": "offline-refresh-sentinel",
    "mailapi_url": "https://mail.example.test/private/offline-url-sentinel",
}


@pytest.fixture
def pool_engine(tmp_path, monkeypatch):
    """克隆测试表以覆盖旧库 NULL，不改变生产 metadata 或任何真实数据库。"""
    import core.db as db

    test_engine = create_engine(
        f"sqlite:///{tmp_path / 'mail-pool-stats.db'}",
        connect_args={"check_same_thread": False},
    )
    metadata = MetaData()
    AccountModel.__table__.to_metadata(metadata)
    pool_table = OutlookAccountModel.__table__.to_metadata(metadata)
    for column in ("status", "account_type", "enabled"):
        pool_table.c[column].nullable = True
    metadata.create_all(test_engine)
    monkeypatch.setattr(providers, "engine", test_engine)
    monkeypatch.setattr(db, "engine", test_engine)
    monkeypatch.setattr(
        providers,
        "config_store",
        SimpleNamespace(
            get=Mock(side_effect=AssertionError("snapshot must not read persistent config")),
        ),
    )
    try:
        yield test_engine
    finally:
        test_engine.dispose()


def seed_pool(engine, rows):
    """Core insert 保留 NULL，避免 ORM 默认值把 legacy NULL 改成 available。"""
    now = datetime.now(timezone.utc)
    with engine.begin() as connection:
        for values in rows:
            row = {
                "email": "unused@example.test",
                **SECRET_VALUES,
                "account_type": "microsoft_oauth",
                "enabled": True,
                "status": "available",
                "created_at": now,
                "updated_at": now,
                "last_used": None,
            }
            row.update(values)
            connection.execute(OutlookAccountModel.__table__.insert().values(**row))


def seed_accounts(engine, rows):
    now = datetime.now(timezone.utc)
    with engine.begin() as connection:
        for values in rows:
            row = {
                "platform": "chatgpt",
                "email": "unused@example.test",
                "password": "offline-account-credential-sentinel",
                "created_at": now,
                "updated_at": now,
            }
            row.update(values)
            connection.execute(AccountModel.__table__.insert().values(**row))


def microsoft_snapshot(*, source="", preview_limit=100):
    return providers.MicrosoftMailImportStrategy().get_snapshot(
        MailImportSnapshotRequest(
            type="microsoft", source=source, preview_limit=preview_limit,
        )
    )


def apple_snapshot(path, *, preview_limit=100):
    return providers.AppleMailImportStrategy().get_snapshot(
        MailImportSnapshotRequest(
            type="applemail", source="applemail", pool_dir=str(path.parent),
            pool_file=str(path), preview_limit=preview_limit,
        )
    )


def expected_stats(**values):
    counts = dict.fromkeys(STATS_FIELDS, 0)
    counts.update(values)
    return {"total": sum(counts.values()), **counts}


def assert_stats(snapshot, **values):
    assert snapshot.stats is not None
    assert snapshot.stats.model_dump() == expected_stats(**values)
    assert snapshot.count == snapshot.stats.total
    assert snapshot.stats.total == sum(getattr(snapshot.stats, key) for key in STATS_FIELDS)
    assert snapshot.usage_note
    assert not snapshot.error


def assert_no_credentials(payload):
    if isinstance(payload, dict):
        assert not SENSITIVE_KEYS.intersection(payload)
        for value in payload.values():
            assert_no_credentials(value)
    elif isinstance(payload, list):
        for value in payload:
            assert_no_credentials(value)
    serialized = json.dumps(payload, ensure_ascii=False)
    for value in SECRET_VALUES.values():
        assert value not in serialized
    assert "offline-account-credential-sentinel" not in serialized


def write_apple_records(path, records):
    path.write_text(
        json.dumps(
            [
                {
                    "email": email,
                    "mailbox": mailbox,
                    "password": SECRET_VALUES["password"],
                    "client_id": SECRET_VALUES["client_id"],
                    "refresh_token": SECRET_VALUES["refresh_token"],
                }
                for email, mailbox in records
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_microsoft_stats_use_all_rows_not_the_preview(pool_engine):
    seed_pool(pool_engine, [
        {"email": f"fresh{i}@outlook.com"} for i in range(105)
    ] + [
        {"email": "after-preview-used@outlook.com", "status": "used"},
        {"email": "after-preview-disabled@outlook.com", "enabled": False},
        {"email": "after-preview-in-use@outlook.com", "status": "in_use"},
    ])

    first = microsoft_snapshot(preview_limit=1)
    default = microsoft_snapshot()
    complete = microsoft_snapshot(preview_limit=500)

    for snapshot in (first, default, complete):
        assert_stats(snapshot, available=105, used=1, disabled=1, in_use=1)
    assert len(first.items) == 1
    assert len(default.items) == 100
    assert len(complete.items) == 108
    assert first.truncated is True
    assert default.truncated is True
    assert complete.truncated is False
    assert first.source == ""


def test_source_filter_runs_before_preview_and_supports_non_microsoft_mailapi(pool_engine):
    seed_pool(pool_engine, [
        {"email": f"old{i}@hotmail.com"} for i in range(101)
    ] + [
        {"email": "oauth@outlook.com"},
        {"email": "regional@OUTLOOK.CO.UK", "account_type": " MICROSOFT_OAUTH "},
        {"email": "legacy@outlook.fr", "account_type": ""},
        {"email": "legacy-null@outlook.de", "account_type": None},
        {"email": "other-oauth@example.test"},
        {"email": "not-outlook@evil-outlook.test"},
        {"email": "not-hotmail@evil-hotmail.test"},
        {"email": "alias@icloud.com", "account_type": " MAILAPI_URL "},
        {"email": "url@outlook.com", "account_type": "mailapi_url"},
        {"email": "url@custom.example.test", "account_type": "mailapi_url"},
    ])

    outlook = microsoft_snapshot(source="outlook", preview_limit=2)
    hotmail = microsoft_snapshot(source="hotmail", preview_limit=2)
    mailapi = microsoft_snapshot(source="mailapi", preview_limit=2)
    unfiltered = microsoft_snapshot(preview_limit=500)

    assert_stats(outlook, available=4)
    assert [item.email for item in outlook.items] == ["oauth@outlook.com", "regional@OUTLOOK.CO.UK"]
    assert outlook.source == "outlook"
    assert outlook.truncated is True
    assert_stats(hotmail, available=101)
    assert hotmail.source == "hotmail"
    assert hotmail.truncated is True
    assert_stats(mailapi, available=3)
    assert [item.email for item in mailapi.items] == ["alias@icloud.com", "url@outlook.com"]
    assert all(item.account_type == "mailapi_url" for item in mailapi.items)
    assert mailapi.source == "mailapi"
    assert mailapi.truncated is True
    assert_stats(unfiltered, available=111)
    assert unfiltered.truncated is False


def test_registered_fact_is_global_case_insensitive_and_not_multiplied(pool_engine):
    seed_pool(pool_engine, [
        {"email": "known@outlook.com", "status": "available"},
        {"email": "known-use@outlook.com", "status": "in_use"},
        {"email": "known-failed@outlook.com", "status": "failed"},
        {"email": "known-disabled@outlook.com", "enabled": False},
        {"email": "base+fresh@outlook.com"},
        {"email": "fresh@outlook.com"},
    ])
    seed_accounts(pool_engine, [
        {"email": "KNOWN@OUTLOOK.COM", "platform": "chatgpt"},
        {"email": "known@outlook.com", "platform": "other-platform"},
        {"email": "known@outlook.com", "platform": "chatgpt", "status": "failed"},
        {"email": "KNOWN-USE@OUTLOOK.COM", "platform": "other-platform"},
        {"email": "known-failed@outlook.com", "status": "inactive"},
        {"email": "known-disabled@outlook.com", "platform": "other-platform"},
        {"email": "base@outlook.com"},
    ])

    snapshot = microsoft_snapshot(source="outlook")

    assert_stats(snapshot, used=4, available=2)
    items = {item.email: item for item in snapshot.items}
    for email in ("known@outlook.com", "known-use@outlook.com", "known-failed@outlook.com", "known-disabled@outlook.com"):
        assert items[email].status == "used"
    assert items["known-disabled@outlook.com"].enabled is False
    assert items["base+fresh@outlook.com"].status == "available"
    assert_no_credentials(snapshot.model_dump(mode="json"))


def test_status_buckets_are_exclusive_and_match_exact_local_eligibility(pool_engine):
    seed_pool(pool_engine, [
        {"email": "available@outlook.com"},
        {"email": "null-status@outlook.com", "status": None},
        {"email": "empty-status@outlook.com", "status": ""},
        {"email": "requeued@outlook.com", "last_used": datetime.now(timezone.utc)},
        {"email": "used@outlook.com", "status": "used"},
        {"email": "used-disabled@outlook.com", "status": "used", "enabled": False},
        {"email": "disabled@outlook.com", "enabled": False},
        {"email": "disabled-in-use@outlook.com", "enabled": False, "status": "in_use"},
        {"email": "disabled-failed@outlook.com", "enabled": False, "status": "failed"},
        {"email": "null-enabled@outlook.com", "enabled": None},
        {"email": "in-use@outlook.com", "status": "in_use"},
        {"email": "failed@outlook.com", "status": "failed"},
        {"email": "unknown@outlook.com", "status": "new-status"},
        {"email": "dirty-available@outlook.com", "status": " AVAILABLE "},
    ])

    snapshot = microsoft_snapshot()

    assert_stats(snapshot, used=2, disabled=4, available=4, in_use=1, failed=1, other=2)
    assert {item.email: item for item in snapshot.items}["used-disabled@outlook.com"].enabled is False


def test_snapshot_does_not_change_status_timestamps_or_claim_a_mailbox(pool_engine):
    seed_pool(pool_engine, [
        {"email": "fresh@outlook.com"},
        {"email": "known@outlook.com", "status": "available"},
    ])
    seed_accounts(pool_engine, [{"email": "known@outlook.com"}])
    query = select(OutlookAccountModel.__table__).order_by(OutlookAccountModel.id)
    with pool_engine.connect() as connection:
        before = connection.execute(query).all()

    first = microsoft_snapshot()
    second = microsoft_snapshot()

    assert first.model_dump() == second.model_dump()
    with pool_engine.connect() as connection:
        assert connection.execute(query).all() == before


def test_empty_microsoft_pool_has_known_zero_stats(pool_engine):
    snapshot = microsoft_snapshot(source="mailapi")

    assert_stats(snapshot)
    assert snapshot.items == []
    assert snapshot.truncated is False


def test_apple_stats_count_duplicate_records_and_ignore_preview_limit(pool_engine, tmp_path, monkeypatch):
    path = tmp_path / "selected-pool.json"
    records = [(f"fresh{i}@example.test", "INBOX") for i in range(101)] + [
        ("KNOWN@example.test", "INBOX"),
        ("known@example.test", "Junk"),
        ("extra@example.test", "INBOX"),
    ]
    write_apple_records(path, records)
    other_file = tmp_path / "not-selected.json"
    write_apple_records(other_file, [("ignored@example.test", "INBOX")])
    seed_accounts(pool_engine, [
        {"email": "known@example.test", "platform": "chatgpt"},
        {"email": "KNOWN@EXAMPLE.TEST", "platform": "another-platform", "status": "inactive"},
    ])
    monkeypatch.setattr(applemail_pool, "_POOL_CURSORS", {str(path.resolve()): 17})
    before_file = path.read_bytes()
    before_cursor = dict(applemail_pool._POOL_CURSORS)

    default = apple_snapshot(path)
    complete = apple_snapshot(path, preview_limit=500)

    assert_stats(default, used=2, available=102)
    assert_stats(complete, used=2, available=102)
    assert default.source == "applemail"
    assert len(default.items) == 100
    assert default.truncated is True
    assert len(complete.items) == 104
    assert complete.truncated is False
    assert [item.status for item in complete.items[-3:]] == ["used", "used", "available"]
    assert default.filename == path.name
    assert path.read_bytes() == before_file
    assert applemail_pool._POOL_CURSORS == before_cursor
    assert_no_credentials(complete.model_dump(mode="json"))


def test_apple_rotation_is_not_consumption_and_does_not_exclude_registered(pool_engine, tmp_path, monkeypatch):
    path = tmp_path / "rotation.json"
    write_apple_records(path, [("used@example.test", "INBOX"), ("fresh@example.test", "INBOX")])
    seed_accounts(pool_engine, [{"email": "USED@EXAMPLE.TEST", "platform": "other-platform"}])
    monkeypatch.setattr(applemail_pool, "_POOL_CURSORS", {})
    before_file = path.read_bytes()
    before = apple_snapshot(path)

    taken = [
        applemail_pool.take_next_applemail_record(pool_file=str(path), pool_dir=str(tmp_path))[1]["email"]
        for _ in range(3)
    ]
    after = apple_snapshot(path)

    assert taken == ["used@example.test", "fresh@example.test", "used@example.test"]
    assert_stats(after, used=1, available=1)
    assert before.stats == after.stats
    assert path.read_bytes() == before_file


@pytest.mark.parametrize("content", ["[]", "", " \n\t"])
def test_apple_empty_files_are_known_empty_not_read_errors(pool_engine, tmp_path, content):
    path = tmp_path / "empty.json"
    path.write_text(content, encoding="utf-8")

    snapshot = apple_snapshot(path)

    assert_stats(snapshot)
    assert snapshot.items == []
    assert snapshot.truncated is False
    assert path.read_text(encoding="utf-8") == content


@pytest.mark.parametrize("content", [None, "{invalid-json", "[{}]", "offline-refresh-sentinel"])
def test_apple_bad_or_missing_file_reports_unknown_stats_without_secrets(pool_engine, tmp_path, content):
    path = tmp_path / "unreadable.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    snapshot = apple_snapshot(path)

    assert snapshot.stats is None
    assert snapshot.error
    assert snapshot.usage_note
    assert snapshot.items == []
    assert_no_credentials(snapshot.model_dump(mode="json"))
    if content is not None:
        assert path.read_text(encoding="utf-8") == content
    else:
        assert not path.exists()


@pytest.fixture
def snapshot_client(pool_engine):
    # 不 import main：只挂需要测试的路由，不触发真实应用启动或后台任务。
    from api.mail_imports import router

    app = FastAPI()
    app.include_router(router, prefix="/api")
    with TestClient(app) as client:
        yield client


def test_snapshot_route_passes_source_and_preview_limit(snapshot_client, pool_engine):
    seed_pool(pool_engine, [
        {"email": "oauth@outlook.com"},
        {"email": "one@icloud.com", "account_type": "mailapi_url"},
        {"email": "two@custom.example.test", "account_type": "mailapi_url", "status": "used"},
    ])

    response = snapshot_client.get(
        "/api/mail-imports/snapshot", params={"type": "microsoft", "source": "mailapi", "preview_limit": 1},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "mailapi"
    assert payload["stats"] == expected_stats(used=1, available=1)
    assert payload["count"] == 2
    assert payload["truncated"] is True
    assert [item["email"] for item in payload["items"]] == ["one@icloud.com"]
    assert_no_credentials(payload)


def test_snapshot_route_defaults_to_full_microsoft_pool(snapshot_client, pool_engine):
    seed_pool(pool_engine, [
        {"email": "oauth@outlook.com"},
        {"email": "api@icloud.com", "account_type": "mailapi_url"},
    ])

    response = snapshot_client.get("/api/mail-imports/snapshot", params={"type": "microsoft"})

    assert response.status_code == 200
    assert response.json()["stats"] == expected_stats(available=2)
    assert response.json()["source"] == ""


def test_snapshot_route_reads_only_explicit_apple_file(snapshot_client, tmp_path):
    path = tmp_path / "apple-api.json"
    write_apple_records(path, [("api@example.test", "INBOX")])

    response = snapshot_client.get(
        "/api/mail-imports/snapshot",
        params={"type": "applemail", "source": "applemail", "pool_dir": str(tmp_path), "pool_file": str(path)},
    )

    assert response.status_code == 200
    assert response.json()["stats"] == expected_stats(available=1)
    assert response.json()["usage_note"]
    assert_no_credentials(response.json())


@pytest.mark.parametrize("params", [
    {"type": "microsoft", "source": "not-a-source"},
    {"type": "microsoft", "preview_limit": 0},
    {"type": "microsoft", "preview_limit": 501},
    {"type": "microsoft", "preview_limit": "invalid"},
])
def test_snapshot_route_rejects_invalid_query(snapshot_client, params):
    response = snapshot_client.get("/api/mail-imports/snapshot", params=params)

    assert response.status_code == 422


@pytest.mark.parametrize("params", [
    {"type": "microsoft", "source": "applemail"},
    {"type": "applemail", "source": "outlook"},
])
def test_snapshot_route_rejects_provider_source_mismatch(snapshot_client, params):
    response = snapshot_client.get("/api/mail-imports/snapshot", params=params)

    assert response.status_code == 400
