"""账号邮箱验证码查询接口测试。"""

import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from api.accounts import router
from core.db import AccountModel, get_session


class _Provider:
    display_name = "微软邮箱"
    kind = "outlook"

    def __init__(self, code="654321"):
        self.code = code
        self.calls = []

    def peek_otp(self, email_addr, *, issued_after=None, wait=0.0):
        self.calls.append((email_addr, issued_after, wait))
        return self.code


class AccountEmailCodeApiTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(self.engine)

        def override_session():
            with Session(self.engine) as session:
                yield session

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_session] = override_session
        self.client = TestClient(app)

    def _add_account(self, *, email="login@example.com", platform="chatgpt", extra=None):
        with Session(self.engine) as session:
            account = AccountModel(
                platform=platform,
                email=email,
                password="pw",
                status="registered",
            )
            account.set_extra(extra or {})
            session.add(account)
            session.commit()
            session.refresh(account)
            return account.id

    def test_returns_latest_code_from_the_bound_mailbox(self):
        account_id = self._add_account(extra={"bound_email": "receiver@outlook.com"})
        provider = _Provider()

        with (
            mock.patch(
                "core.config_store.config_store.get_all",
                return_value={"mail_provider": "microsoft"},
            ),
            mock.patch(
                "services.chatgpt_otp_mailbox.resolve_otp_mail_provider",
                return_value=(provider, ""),
            ) as resolve,
        ):
            response = self.client.post(f"/accounts/{account_id}/email-code")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["code"], "654321")
        self.assertEqual(body["email"], "receiver@outlook.com")
        self.assertEqual(body["provider"], "微软邮箱")
        self.assertEqual(body["provider_kind"], "outlook")
        self.assertTrue(body["checked_at"])
        self.assertEqual(provider.calls, [("receiver@outlook.com", None, 0.0)])
        self.assertEqual(
            resolve.call_args.args,
            ("receiver@outlook.com",),
        )

    def test_missing_provider_is_reported_without_fake_code(self):
        account_id = self._add_account(extra={"bound_email": "receiver@outlook.com"})

        with (
            mock.patch("core.config_store.config_store.get_all", return_value={}),
            mock.patch(
                "services.chatgpt_otp_mailbox.resolve_otp_mail_provider",
                return_value=(None, "没有配置收件通道"),
            ),
        ):
            response = self.client.post(f"/accounts/{account_id}/email-code")

        self.assertEqual(response.status_code, 409)
        self.assertIn("没有配置收件通道", response.json()["detail"])

    def test_empty_mailbox_is_a_not_found_result(self):
        account_id = self._add_account(extra={"bound_email": "receiver@outlook.com"})

        with (
            mock.patch("core.config_store.config_store.get_all", return_value={}),
            mock.patch(
                "services.chatgpt_otp_mailbox.resolve_otp_mail_provider",
                return_value=(_Provider(code=""), ""),
            ),
        ):
            response = self.client.post(f"/accounts/{account_id}/email-code")

        self.assertEqual(response.status_code, 404)
        self.assertIn("暂未找到验证码", response.json()["detail"])

    def test_non_chatgpt_account_is_rejected_before_mailbox_lookup(self):
        account_id = self._add_account(platform="cursor")

        with mock.patch(
            "services.chatgpt_otp_mailbox.resolve_otp_mail_provider"
        ) as resolve:
            response = self.client.post(f"/accounts/{account_id}/email-code")

        self.assertEqual(response.status_code, 400)
        resolve.assert_not_called()

    def test_missing_account_is_a_404(self):
        response = self.client.post("/accounts/999999/email-code")

        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
