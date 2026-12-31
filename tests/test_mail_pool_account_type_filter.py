"""设置里选的导入类型要管到取号那一步。

outlook_accounts 一张表里混着 OAuth 号和 MailAPI URL 号，以前取号只按 id 顺序捞第一个
可用的：设置页明明选着 MailAPI URL，注册任务照样发下来一个 outlook OAuth 号，日志里
has_mailapi_url=False、收信后端 graph。选错类型等于换了套取码方式，必然收不到验证码，
所以这里按视图筛 account_type，且两类之间不互相顶替。
"""

import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.base_mailbox import OutlookMailbox, create_mailbox
from core.db import AccountModel, OutlookAccountModel
from core.task_runtime import FatalPoolRegisterError, NonRetryableRegisterError
from platforms.chatgpt.protocol.auth_flow import AuthFlow
from platforms.chatgpt.protocol.mailbox_adapter import MailboxProviderAdapter
from services.mail_imports import resolve_pool_account_type


@pytest.fixture
def engine(tmp_path, monkeypatch):
    import core.db as db

    test_engine = create_engine(f"sqlite:///{tmp_path / 'pool.db'}")
    SQLModel.metadata.create_all(test_engine)
    monkeypatch.setattr(db, "engine", test_engine)
    try:
        yield test_engine
    finally:
        test_engine.dispose()


def seed(engine, rows):
    with Session(engine) as session:
        for row in rows:
            session.add(OutlookAccountModel(**row))
        session.commit()


OAUTH_ROW = {
    "email": "oauth@outlook.com",
    "password": "pwd",
    "client_id": "cid",
    "refresh_token": "rt",
    "account_type": "microsoft_oauth",
}
MAILAPI_ROW = {
    "email": "mailapi@hotmail.com",
    "password": "",
    "account_type": "mailapi_url",
    "mailapi_url": "https://mailapi.icu/key?type=html&orderNo=1",
}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("mailapi", "mailapi_url"),
        ("outlook", "microsoft_oauth"),
        ("hotmail", "microsoft_oauth"),
        ("MailAPI", "mailapi_url"),
        # 旧库只存 microsoft/applemail，microsoft 就是 Outlook 视图
        ("microsoft", "microsoft_oauth"),
        # 没存过视图的库不筛选，保持整池取号的旧行为
        ("", ""),
        ("nonsense", ""),
        ("applemail", ""),
    ],
)
def test_view_decides_which_account_type_to_take(source, expected):
    assert resolve_pool_account_type(source) == expected


def test_create_mailbox_passes_the_configured_view_through():
    mailbox = create_mailbox(
        provider="microsoft",
        extra={"mail_import_source": "mailapi", "outlook_backend": "graph"},
    )

    assert mailbox._pool_account_type == "mailapi_url"


def test_mailapi_view_skips_oauth_accounts(engine):
    seed(engine, [OAUTH_ROW, MAILAPI_ROW])

    payload = OutlookMailbox(mail_import_source="mailapi")._pop_account()

    assert payload["email"] == "mailapi@hotmail.com"
    assert payload["account_type"] == "mailapi_url"


def test_outlook_view_skips_mailapi_accounts(engine):
    seed(engine, [MAILAPI_ROW, OAUTH_ROW])

    payload = OutlookMailbox(mail_import_source="outlook")._pop_account()

    assert payload["email"] == "oauth@outlook.com"


def test_outlook_view_still_takes_rows_imported_before_account_type_existed(engine):
    seed(engine, [MAILAPI_ROW, {"email": "legacy@outlook.com", "password": "pwd", "account_type": ""}])

    payload = OutlookMailbox(mail_import_source="outlook")._pop_account()

    assert payload["email"] == "legacy@outlook.com"


def test_mailapi_view_says_so_instead_of_handing_out_an_oauth_account(engine):
    seed(engine, [OAUTH_ROW])

    with pytest.raises(RuntimeError) as excinfo:
        OutlookMailbox(mail_import_source="mailapi")._pop_account()

    message = str(excinfo.value)
    assert "MailAPI URL" in message
    assert "不会拿来顶替" in message

    with Session(engine) as session:
        assert session.get(OutlookAccountModel, 1) is not None


def test_mailapi_view_distinguishes_already_registered_from_wrong_type(engine):
    seed(engine, [MAILAPI_ROW])
    with Session(engine) as session:
        session.add(
            AccountModel(platform="chatgpt", email="mailapi@hotmail.com", password="pwd")
        )
        session.commit()

    with pytest.raises(RuntimeError, match="都已经注册过了"):
        OutlookMailbox(mail_import_source="mailapi")._pop_account()


def test_pool_stays_unfiltered_when_no_view_was_ever_saved(engine):
    seed(engine, [MAILAPI_ROW])

    payload = OutlookMailbox()._pop_account()

    assert payload["email"] == "mailapi@hotmail.com"


def test_applied_filter_shows_up_in_the_task_log(engine):
    seed(engine, [MAILAPI_ROW])
    mailbox = OutlookMailbox(mail_import_source="mailapi")
    logs = []
    mailbox._log_fn = logs.append

    mailbox._pop_account()

    assert any("只取 account_type=mailapi_url" in line for line in logs)


@pytest.mark.parametrize("rows", [[], [dict(OAUTH_ROW, enabled=False)], [
    dict(OAUTH_ROW, email=f"{status}@example.org", status=status) for status in ("used", "failed", "in_use")
]])
def test_exhausted_pool_fails_before_network_and_allocation(engine, rows):
    seed(engine, rows)
    mailbox = OutlookMailbox(mail_import_source="outlook")
    flow = Mock(spec=AuthFlow)
    with patch.object(mailbox, "get_email") as claim, pytest.raises(NonRetryableRegisterError) as raised:
        AuthFlow.run_register(flow, MailboxProviderAdapter(mailbox))
    assert not raised.value.retryable
    assert "没有可用邮箱" in str(raised.value)
    assert "其他类型" not in str(raised.value)
    flow.check_proxy.assert_not_called()
    flow.warmup.assert_not_called()
    claim.assert_not_called()


def test_preflight_and_claim_share_eligibility_and_recheck_after_race(engine):
    seed(engine, [OAUTH_ROW, MAILAPI_ROW, dict(MAILAPI_ROW, email="used@outlook.com", status="used")])
    with Session(engine) as session:
        session.add(AccountModel(platform="chatgpt", email=OAUTH_ROW["email"].upper(), password="pw"))
        session.commit()
    mailbox = OutlookMailbox(mail_import_source="outlook")
    for check in (mailbox.preflight, mailbox.get_email):
        with pytest.raises(NonRetryableRegisterError, match="导入类型不匹配.*1 个其他类型"):
            check()
    other = OutlookMailbox(mail_import_source="mailapi")
    statements = []
    event.listen(engine, "before_cursor_execute", lambda conn, cursor, sql, *args: statements.append(sql))
    with patch.object(OutlookMailbox, "_pop_lock", None):
        other.preflight()
        other.preflight()
    assert statements and all(sql.startswith("SELECT") and "refresh_token" not in sql for sql in statements)
    with Session(engine) as session:
        row = session.get(OutlookAccountModel, 2)
        assert row.status == "available" and row.last_used is None
    assert other.get_email().email == MAILAPI_ROW["email"]
    with pytest.raises(NonRetryableRegisterError, match="都已经注册过了"):
        other.get_email()


@pytest.mark.parametrize("warmup_ok", [True, False])
def test_mailbox_claim_is_after_successful_warmup(warmup_ok):
    calls = []
    mailbox = Mock()
    mailbox.preflight.side_effect = lambda: calls.append("preflight")
    def claim():
        calls.append("claim")
        raise NonRetryableRegisterError("已耗尽")
    mailbox.get_email.side_effect = claim
    flow = Mock(spec=AuthFlow)
    flow.check_proxy.side_effect = lambda: calls.append("proxy") or True
    flow.warmup.side_effect = lambda: calls.append("warmup") or warmup_ok
    with pytest.raises(RuntimeError, match="已耗尽" if warmup_ok else "warmup"):
        AuthFlow.run_register(flow, MailboxProviderAdapter(mailbox))
    assert calls == ["preflight", "proxy", "warmup"] + (["claim"] if warmup_ok else [])


@pytest.mark.parametrize("provider", ["cfworker", "skymail", "cloudmail", "laoudo", "maliapi", "opentrashmail", "freemail", "luckmail"])
def test_missing_local_config_is_non_retryable(provider):
    with pytest.raises(NonRetryableRegisterError):
        create_mailbox(provider, {}).preflight()


def test_applemail_preflight_neither_creates_directory_nor_moves_cursor(tmp_path):
    from core.applemail_pool import _POOL_CURSORS

    directory = tmp_path / "pool"
    mailbox = create_mailbox("applemail", {"applemail_pool_dir": str(directory)})
    with pytest.raises(NonRetryableRegisterError):
        mailbox.preflight()
    assert not directory.exists()
    directory.mkdir()
    source = directory / "pool.json"
    source.write_text('[{"email":"a@example.org","client_id":"cid","refresh_token":"sample"}]', encoding="utf-8")
    mailbox.preflight()
    assert str(source.resolve()) not in _POOL_CURSORS
    source.write_text("[]", encoding="utf-8")
    with pytest.raises(FatalPoolRegisterError, match="小苹果邮箱池"):
        mailbox.preflight()
    with pytest.raises(FatalPoolRegisterError, match="小苹果邮箱池"):
        mailbox.get_email()
    assert str(source.resolve()) not in _POOL_CURSORS


def test_other_mail_sources_revalidate_at_claim_without_network(monkeypatch):
    freemail = create_mailbox("freemail", {"freemail_api_url": "https://mail.invalid"})
    freemail.preflight()
    freemail.api = ""
    with patch.object(freemail, "_get_session") as connect, pytest.raises(FatalPoolRegisterError):
        freemail.get_email()
    connect.assert_not_called()
    cloudmail = create_mailbox("cloudmail", {"cloudmail_api_base": "https://example.org", "api_key": "test"})
    cloudmail.preflight()
    monkeypatch.setattr(cloudmail, "_domain_candidates", lambda: [])
    with pytest.raises(FatalPoolRegisterError, match="域名"):
        cloudmail.get_email()


@pytest.mark.parametrize("provider", ["tempmail_lol", "gptmail", "moemail", "duckmail"])
def test_zero_config_sources_do_nothing_in_preflight(provider):
    mailbox = create_mailbox(provider)
    before = vars(mailbox).copy()
    with patch("requests.Session.request") as request, patch.object(mailbox, "get_email") as claim:
        mailbox.preflight()
        request.assert_not_called()
        claim.assert_not_called()
    assert vars(mailbox) == before


def test_legacy_null_registered_email_does_not_hide_all_inventory(engine):
    seed(engine, [OAUTH_ROW])
    with engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE accounts RENAME TO accounts_original")
        connection.exec_driver_sql("CREATE TABLE accounts (id INTEGER PRIMARY KEY, email TEXT)")
        connection.exec_driver_sql("INSERT INTO accounts (email) VALUES (NULL)")
    mailbox = OutlookMailbox(mail_import_source="outlook")
    mailbox.preflight()
    assert mailbox.get_email().email == OAUTH_ROW["email"]
