"""ChatGPT 登录服务：TOTP 传递、凭证落库和失败保留。"""

import base64
import json
import time
import unittest
from unittest import mock

from sqlmodel import Session, delete

from core.db import AccountModel, engine
from core.task_runtime import StopTaskRequested
from platforms.chatgpt.protocol.auth_flow import AuthResult
from services.chatgpt_login import (
    ChatGPTLoginResult,
    account_has_login_session,
    apply_login_result,
    login_account,
)


TOTP_SECRET = "JBSWY3DPEHPK3PXP"


def _jwt(payload):
    def encode(value):
        raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"{encode({'alg': 'none'})}.{encode(payload)}.signature"


class _FakeFlow:
    instances: list["_FakeFlow"] = []

    def __init__(
        self,
        config,
        sms_callback=None,
        env_overrides=None,
        account_callback=None,
    ):
        self.result = AuthResult()
        self.config = config
        self.sms_callback = sms_callback
        self.env_overrides = dict(env_overrides or {})
        self.account_callback = account_callback
        self.run_args = None
        self.instances.append(self)

    def run_protocol_login(self, mail_provider, email, password):
        self.run_args = (mail_provider, email, password)
        self.result.email = email
        self.result.access_token = "at-login"
        self.result.refresh_token = "rt-login"
        self.result.session_token = "session-login"
        self.result.id_token = "id-login"
        self.result.cookie_header = "cookie=login"
        return self.result


class ChatGPTLoginServiceTests(unittest.TestCase):
    def setUp(self):
        _FakeFlow.instances.clear()
        with Session(engine) as session:
            session.exec(delete(AccountModel))
            session.commit()

    def _run_login(self, **kwargs):
        with mock.patch("services.chatgpt_login.AuthFlow", _FakeFlow), mock.patch(
            "services.chatgpt_login._resolve_mail_provider",
            return_value=mock.Mock(),
        ), mock.patch(
            "services.chatgpt_login._build_sms_callback", return_value=None
        ):
            return login_account(
                config={"mailbox_otp_timeout_seconds": "30"},
                **kwargs,
            )

    def test_totp_and_password_are_handed_to_the_protocol_flow(self):
        result = self._run_login(
            email="login@example.invalid",
            password="pw-login",
            extra={"totp_secret": TOTP_SECRET},
        )

        self.assertTrue(result.success)
        self.assertEqual(result.access_token, "at-login")
        self.assertEqual(result.refresh_token, "rt-login")
        self.assertEqual(result.session_token, "session-login")
        self.assertEqual(result.id_token, "id-login")
        self.assertEqual(result.cookie_header, "cookie=login")

        flow = _FakeFlow.instances[-1]
        self.assertIsNone(flow.run_args[0])
        self.assertEqual(flow.run_args[1], "login@example.invalid")
        self.assertEqual(flow.run_args[2], "pw-login")
        self.assertEqual(flow.result.totp_secret, TOTP_SECRET)
        self.assertEqual(flow.env_overrides["PROTOCOL_LOGIN_NO_SIGNUP"], "1")
        self.assertEqual(flow.env_overrides["OAUTH_REFRESH_ONLY"], "0")
        self.assertEqual(flow.env_overrides["OAUTH_CODEX_RT_EXCHANGE"], "1")
        self.assertEqual(flow.env_overrides["WEBUI_ALLOW_LOGIN"], "1")
        self.assertEqual(flow.env_overrides["OTP_TIMEOUT"], "30")

        credentials = flow.account_callback("login@example.invalid")
        self.assertEqual(credentials["password"], "pw-login")
        self.assertEqual(credentials["totp_secret"], TOTP_SECRET)

    def test_web_pool_login_skips_sms_and_codex_refresh_token_exchange(self):
        with mock.patch("services.chatgpt_login.AuthFlow", _FakeFlow), mock.patch(
            "services.chatgpt_login._resolve_mail_provider",
            return_value=mock.Mock(),
        ), mock.patch(
            "services.chatgpt_login._build_sms_callback"
        ) as build_sms:
            result = login_account(
                email="web@example.invalid",
                password="pw-web",
                extra={
                    "account_purpose": "chatgpt_web_pool",
                    "chatgpt_web_only": True,
                },
                config={"mailbox_otp_timeout_seconds": "30"},
            )

        self.assertTrue(result.success)
        build_sms.assert_not_called()
        flow = _FakeFlow.instances[-1]
        self.assertIsNone(flow.sms_callback)
        self.assertEqual(flow.env_overrides["OAUTH_CODEX_RT_EXCHANGE"], "0")
        self.assertEqual(flow.env_overrides["OAUTH_CODEX_RT_BEFORE_CALLBACK"], "0")
        self.assertEqual(flow.env_overrides["OPENAI_DISABLE_PHONE_VERIFICATION"], "1")
        self.assertEqual(flow.env_overrides["OPENAI_PHONE_NUMBER"], "")
        self.assertNotIn("OPENAI_PHONE_MAX_ATTEMPTS", flow.env_overrides)

    def test_missing_password_fails_before_starting_a_flow(self):
        with mock.patch("services.chatgpt_login.AuthFlow") as flow_class:
            result = login_account(
                email="login@example.invalid",
                password="",
                extra={"totp_secret": TOTP_SECRET},
                config={"mailbox_otp_timeout_seconds": "30"},
            )

        self.assertFalse(result.success)
        self.assertIn("没有密码", result.error_message)
        flow_class.assert_not_called()

    def test_totp_login_does_not_resolve_or_touch_the_mailbox(self):
        with mock.patch("services.chatgpt_login.AuthFlow", _FakeFlow), mock.patch(
            "services.chatgpt_login._resolve_mail_provider"
        ) as resolve_provider, mock.patch(
            "services.chatgpt_login._build_sms_callback", return_value=None
        ):
            result = login_account(
                email="login@example.invalid",
                password="pw-login",
                extra={"totp_secret": TOTP_SECRET},
                config={"mailbox_otp_timeout_seconds": "30"},
            )

        self.assertTrue(result.success)
        resolve_provider.assert_not_called()
        self.assertIsNone(_FakeFlow.instances[-1].run_args[0])

    def test_access_and_refresh_without_session_is_not_a_successful_login(self):
        class _NoSessionFlow(_FakeFlow):
            def run_protocol_login(self, mail_provider, email, password):
                self.result.access_token = "at-only"
                self.result.refresh_token = "rt-only"
                return self.result

        with mock.patch("services.chatgpt_login.AuthFlow", _NoSessionFlow), mock.patch(
            "services.chatgpt_login._resolve_mail_provider",
            return_value=mock.Mock(),
        ), mock.patch(
            "services.chatgpt_login._build_sms_callback", return_value=None
        ):
            result = login_account(
                email="login@example.invalid",
                password="pw-login",
                extra={"totp_secret": TOTP_SECRET},
                config={"mailbox_otp_timeout_seconds": "30"},
            )

        self.assertFalse(result.success)
        self.assertEqual(result.access_token, "at-only")
        self.assertEqual(result.refresh_token, "rt-only")

    def test_task_interruption_is_not_swallowed_as_a_normal_failure(self):
        class _InterruptedFlow(_FakeFlow):
            def run_protocol_login(self, mail_provider, email, password):
                raise StopTaskRequested("stop")

        with mock.patch(
            "services.chatgpt_login.AuthFlow", _InterruptedFlow
        ), mock.patch(
            "services.chatgpt_login._resolve_mail_provider",
            return_value=mock.Mock(),
        ), mock.patch(
            "services.chatgpt_login._build_sms_callback", return_value=None
        ):
            with self.assertRaises(StopTaskRequested):
                login_account(
                    email="login@example.invalid",
                    password="pw-login",
                    extra={"totp_secret": TOTP_SECRET},
                    config={"mailbox_otp_timeout_seconds": "30"},
                )

    def test_successful_result_is_written_to_account_credentials(self):
        model = AccountModel(
            platform="chatgpt",
            email="login@example.invalid",
            password="pw-login",
            status="invalid",
        )
        model.set_extra({"access_token": "old-at", "totp_secret": TOTP_SECRET})
        result = ChatGPTLoginResult(
            success=True,
            email=model.email,
            access_token="at-new",
            refresh_token="rt-new",
            session_token="session-new",
            id_token="id-new",
            cookie_header="cookie=new",
            totp_secret=TOTP_SECRET,
        )

        patch = apply_login_result(model, result)
        extra = model.get_extra()

        self.assertEqual(patch["access_token"], "at-new")
        self.assertEqual(model.token, "at-new")
        self.assertEqual(model.status, "registered")
        self.assertEqual(extra["access_token"], "at-new")
        self.assertEqual(extra["refresh_token"], "rt-new")
        self.assertEqual(extra["session_token"], "session-new")
        self.assertEqual(extra["id_token"], "id-new")
        self.assertEqual(extra["cookies"], "cookie=new")
        self.assertTrue(extra["chatgpt_login"]["ok"])

    def test_failed_result_never_clears_existing_credentials(self):
        model = AccountModel(
            platform="chatgpt",
            email="login@example.invalid",
            password="pw-login",
            status="registered",
        )
        model.set_extra(
            {
                "access_token": "old-at",
                "refresh_token": "old-rt",
                "session_token": "old-session",
                "totp_secret": TOTP_SECRET,
                "keep_me": "yes",
            }
        )
        result = ChatGPTLoginResult(
            success=False,
            email=model.email,
            error_message="密码错误",
            totp_secret=TOTP_SECRET,
        )

        apply_login_result(model, result)
        extra = model.get_extra()

        self.assertEqual(extra["access_token"], "old-at")
        self.assertEqual(extra["refresh_token"], "old-rt")
        self.assertEqual(extra["session_token"], "old-session")
        self.assertEqual(extra["totp_secret"], TOTP_SECRET)
        self.assertEqual(extra["keep_me"], "yes")
        self.assertFalse(extra["chatgpt_login"]["ok"])
        self.assertEqual(model.status, "registered")

    def test_only_access_and_session_together_count_as_logged_in(self):
        model = AccountModel(
            platform="chatgpt",
            email="login@example.invalid",
            password="pw-login",
        )

        model.set_extra({"access_token": "at-only"})
        self.assertFalse(account_has_login_session(model))

        model.set_extra({"session_token": "session-only"})
        self.assertFalse(account_has_login_session(model))

        model.set_extra(
            {"access_token": "at", "session_token": "session"}
        )
        self.assertTrue(account_has_login_session(model))

    def test_expired_access_token_does_not_count_as_logged_in(self):
        model = AccountModel(
            platform="chatgpt",
            email="expired@example.invalid",
            password="pw-login",
        )
        model.set_extra(
            {
                "access_token": _jwt({"exp": int(time.time()) - 60}),
                "session_token": "session",
            }
        )

        self.assertFalse(account_has_login_session(model))


if __name__ == "__main__":
    unittest.main()
