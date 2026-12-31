import json
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests
from sqlmodel import Session, SQLModel, create_engine, select

from api import tasks
from core import db
from core.base_mailbox import MailboxAccount, OutlookMailbox, OutlookOAuthExpiredError
from core.base_platform import Account, BasePlatform
from services.mail_imports import providers
from services.mail_imports.schemas import MailImportDeleteRequest, MailImportExecuteRequest


EXPIRED = "AADSTS70000: The grant is expired."
MAILBOXES = ("first@outlook.com", "next@outlook.com")


def response(status, **payload):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(payload).encode("utf-8")
    return result


@pytest.fixture
def pool(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'outlook.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(providers, "engine", engine)
    with Session(engine) as session:
        for index, email in enumerate(MAILBOXES):
            session.add(db.OutlookAccountModel(
                email=email,
                password="mail-password",
                client_id="client-id",
                refresh_token=f"refresh-{index}",
            ))
        session.commit()
    try:
        yield engine
    finally:
        engine.dispose()


def rows(engine):
    with Session(engine) as session:
        return session.exec(select(db.OutlookAccountModel).order_by(db.OutlookAccountModel.id)).all()


@pytest.mark.parametrize("description", [
    EXPIRED,
    "The grant is expired.",
    "AADSTS70000: The token has expired.",
    "The refresh token has expired due to inactivity.",
])
def test_token_probe_recognizes_explicit_grant_expiry(monkeypatch, description):
    monkeypatch.setattr(requests, "post", lambda *a, **kw: response(
        400, error="invalid_grant", error_description=description,
    ))
    result = OutlookMailbox(token_endpoint="https://token.example.test").probe_oauth_availability(
        email=MAILBOXES[0], client_id="client-id", refresh_token="refresh-token",
    )
    assert result["reason"] == OutlookOAuthExpiredError.reason


@pytest.mark.parametrize("status,error,description", [
    (400, "invalid_grant", "AADSTS70000: Scopes requested are unauthorized."),
    (400, "invalid_grant", "The provided grant is invalid, expired, or revoked."),
    (400, "invalid_grant", "The refresh token has expired or is invalid."),
    (400, "invalid_scope", EXPIRED),
    (429, "invalid_grant", EXPIRED),
    (503, "invalid_grant", EXPIRED),
])
def test_token_probe_does_not_treat_scope_or_transient_failure_as_expiry(monkeypatch, status, error, description):
    monkeypatch.setattr(requests, "post", lambda *a, **kw: response(
        status, error=error, error_description=description,
    ))
    result = OutlookMailbox(token_endpoint="https://token.example.test").probe_oauth_availability(
        email=MAILBOXES[0], client_id="client-id", refresh_token="refresh-token",
    )
    assert result["reason"] == "oauth_token_failed"


def test_a_successful_scope_fallback_wins_over_an_expiry_response(monkeypatch):
    replies = iter([
        response(400, error="invalid_grant", error_description=EXPIRED),
        response(200, access_token="valid-access-token"),
    ])
    monkeypatch.setattr(requests, "post", lambda *a, **kw: next(replies))
    result = OutlookMailbox(token_endpoint="https://token.example.test").probe_oauth_availability(
        email=MAILBOXES[0], client_id="client-id", refresh_token="refresh-token",
    )
    assert result["ok"] and result["scope_label"] == "outlook_default"


@pytest.mark.parametrize("failure", ["expired", "scope", "network", "ordinary"])
def test_registration_retry_only_requeues_non_expired_outlook_claims(pool, monkeypatch, failure):
    picked = []
    token_requests = []

    def post(_endpoint, *, data, **kwargs):
        token_requests.append(data["refresh_token"])
        if data["refresh_token"] == "refresh-0":
            if failure == "expired":
                if len(token_requests) == 1:
                    return response(400, error="invalid_grant", error_description=EXPIRED)
                raise requests.Timeout("later token endpoint unavailable")
            if failure == "scope":
                return response(400, error="invalid_grant", error_description="Scopes requested are unauthorized.")
            if failure == "network":
                raise requests.Timeout("token endpoint unavailable")
        return response(200, access_token="valid-access-token", expires_in=3600)

    class Platform(BasePlatform):
        name = "outlook-test"
        display_name = name

        def __init__(self, config, mailbox):
            super().__init__(config)
            self.mailbox = mailbox

        def register(self, email, password=None):
            claim = self.mailbox.get_email()
            picked.append(claim.email)
            if len(picked) == 1:
                # Like ChatGPT priming, this swallows baseline errors before the registration
                # formula sees an ordinary exception and records the generic failed state.
                assert self.mailbox.get_current_ids(claim) == set()
                self.mailbox.set_account_status(claim, "failed")
                raise RuntimeError("ordinary registration failure after baselining")
            self.mailbox.set_account_status(claim, "used")
            return Account(platform=self.name, email=claim.email, password="test-pass")

        def check_valid(self, account):
            return True

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "request", lambda *a, **kw: response(200, value=[]))
    monkeypatch.setattr("core.registry.get", lambda _: Platform)
    monkeypatch.setattr(tasks, "_persist_task_snapshot", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "_save_task_log", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "_auto_upload_integrations", lambda *a, **kw: None)
    request = tasks.RegisterTaskRequest(
        platform=Platform.name, count=1, concurrency=1, register_retry_times=1,
        extra={"mail_provider": "microsoft", "mail_import_source": "outlook"},
    )
    task_id = f"outlook-quarantine-{failure}"
    tasks._create_task_record(task_id, request, "manual", None)
    tasks._run_register(task_id, request)

    first, second = rows(pool)
    assert tasks._task_store.snapshot(task_id)["success"] == 1
    if failure == "expired":
        assert picked == list(MAILBOXES)
        assert (first.status, second.status) == ("failed", "used")
    else:
        assert picked == [MAILBOXES[0], MAILBOXES[0]]
        assert (first.status, second.status) == ("used", "available")
    assert first.enabled and first.refresh_token == "refresh-0"


@pytest.mark.parametrize("backend", ["graph", "imap"])
def test_stale_quarantine_cannot_change_a_new_reservation(pool, monkeypatch, backend):
    first_mailbox = OutlookMailbox(backend=backend)
    first_claim = first_mailbox.get_email()
    first_mailbox.requeue_account(first_claim)
    live_claim = OutlookMailbox().get_email()
    assert first_claim.account_id == live_claim.account_id
    monkeypatch.setattr(requests, "post", lambda *a, **kw: response(
        400, error="invalid_grant", error_description=EXPIRED,
    ))
    with pytest.raises(OutlookOAuthExpiredError):
        first_mailbox.wait_for_code(first_claim)
    first_mailbox.finalize_account_attempt(first_claim, succeeded=False)

    assert rows(pool)[0].status == "in_use"


def test_expired_detached_credentials_do_not_mutate_pool(pool, monkeypatch):
    mailbox = OutlookMailbox()
    row = rows(pool)[0]
    detached = MailboxAccount(
        email=row.email, account_id=str(row.id),
        extra={"client_id": row.client_id, "refresh_token": row.refresh_token},
    )
    monkeypatch.setattr(requests, "post", lambda *a, **kw: response(
        400, error="invalid_grant", error_description=EXPIRED,
    ))
    with pytest.raises(OutlookOAuthExpiredError):
        mailbox.wait_for_code(detached)
    mailbox.finalize_account_attempt(detached, succeeded=False)
    assert rows(pool)[0].status == "available"


def test_disabled_claim_is_not_reenabled_on_registration_failure(pool):
    mailbox = OutlookMailbox()
    claim = mailbox.get_email()
    with Session(pool) as session:
        row = session.get(db.OutlookAccountModel, int(claim.account_id))
        row.enabled = False
        session.commit()
    mailbox.finalize_account_attempt(claim, succeeded=False)
    row = rows(pool)[0]
    assert not row.enabled and row.status == "in_use"
    assert OutlookMailbox().get_email().email == MAILBOXES[1]


def test_concurrent_claims_keep_quarantine_local_and_allow_replacement(pool, monkeypatch):
    first_mailbox, second_mailbox = OutlookMailbox(), OutlookMailbox()
    with ThreadPoolExecutor(max_workers=2) as executor:
        claims = list(executor.map(lambda mailbox: mailbox.get_email(), (first_mailbox, second_mailbox)))
    assert set(claim.email for claim in claims) == set(MAILBOXES)
    expired, other = claims
    before = {row.email: row for row in rows(pool)}[expired.email]
    monkeypatch.setattr(requests, "post", lambda *a, **kw: response(
        400, error="invalid_grant", error_description=EXPIRED,
    ))
    with pytest.raises(OutlookOAuthExpiredError):
        first_mailbox.wait_for_code(expired)
    first_mailbox.finalize_account_attempt(expired, succeeded=False)
    first_mailbox.requeue_account(expired)
    current = {row.email: row for row in rows(pool)}
    assert current[other.email].status == "in_use"
    assert current[expired.email].status == "failed"
    assert current[expired.email].id == before.id
    assert current[expired.email].created_at == before.created_at
    assert current[expired.email].refresh_token == before.refresh_token

    provider = providers.MicrosoftMailImportStrategy()
    provider.delete(MailImportDeleteRequest(type="microsoft", email=expired.email))
    first_mailbox.finalize_account_attempt(expired, succeeded=False)
    assert [row.email for row in rows(pool)] == [other.email]

    monkeypatch.setattr(requests, "post", lambda *a, **kw: response(200, access_token="valid-access-token"))
    imported = provider.execute(MailImportExecuteRequest(
        type="microsoft", content=f"{expired.email}----mail-password----client-id----new-refresh-token",
    ))
    assert imported.summary.success == 1
    first_mailbox.finalize_account_attempt(expired, succeeded=False)
    replacement = OutlookMailbox().get_email()
    assert replacement.email == expired.email
    assert replacement.extra["refresh_token"] == "new-refresh-token"


def test_poisoned_account_quarantine_skips_requeue_and_advances_pool(pool):
    from platforms.chatgpt.protocol.mailbox_adapter import MailboxProviderAdapter

    mailbox = OutlookMailbox()
    adapter = MailboxProviderAdapter(mailbox, kind="outlook", pooled=True)
    first_email = adapter.create_mailbox()
    assert first_email == MAILBOXES[0]
    first_claim = adapter.account
    assert first_claim is not None

    adapter.mark_dead("OpenAI 认证方式冲突（该邮箱已通过非密码方式注册）")
    mailbox.set_account_status(first_claim, "available")
    mailbox.requeue_account(first_claim)
    mailbox.finalize_account_attempt(first_claim, succeeded=False)

    first, second = rows(pool)
    assert first.status == "failed"
    assert second.status == "available"

    next_claim = OutlookMailbox().get_email()
    assert next_claim.email == MAILBOXES[1]

