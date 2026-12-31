"""密码 + TOTP 登录：MFA 完成后不能回退邮箱验证码。"""

import unittest
from unittest import mock

from platforms.chatgpt.protocol.auth_flow import (
    AccountDeactivatedError,
    AuthFlow,
    AuthResult,
)
from platforms.chatgpt.protocol.totp import verify_totp


TOTP_SECRET = "JBSWY3DPEHPK3PXP"
CALLBACK_URL = "https://chatgpt.com/api/auth/callback/openai?code=test&state=test"


class PasswordTotpLoginTests(unittest.TestCase):
    def _flow(self, authorize_step):
        flow = AuthFlow.__new__(AuthFlow)
        flow.result = AuthResult()
        flow._account_callback = None
        flow._is_existing_account = False
        flow._existing_page_type = ""
        flow._existing_email_verification_mode = ""
        flow._last_auth_landing_url = ""
        flow._env_overrides = {
            "LOCALAUTH_EXISTING_LOGIN_USE_LOGIN_HINT": "1",
            "OAUTH_CODEX_RT_BEFORE_CALLBACK": "0",
            "OAUTH_CODEX_RT_EXCHANGE": "0",
            "OTP_TIMEOUT": "30",
        }
        flow.check_proxy = mock.Mock(return_value=True)
        flow.warmup = mock.Mock(return_value=True)
        flow.get_csrf_token = mock.Mock(return_value="csrf")
        flow.get_auth_url = mock.Mock(return_value="https://auth.example/authorize")
        flow.auth_oauth_init = mock.Mock(return_value="device-id")
        flow.get_sentinel_token = mock.Mock(return_value="sentinel")
        flow._try_direct_password_login = mock.Mock(return_value=None)
        flow.authorize_continue = mock.Mock(return_value=authorize_step)
        flow._normalize_continue_url = mock.Mock(side_effect=lambda value: value)
        flow.submit_mfa_totp = mock.Mock(
            return_value={"continue_url": CALLBACK_URL}
        )
        flow.follow_redirect_chain = mock.Mock(
            return_value=(CALLBACK_URL, "https://chatgpt.com/")
        )
        flow._consume_callback_for_session = mock.Mock()
        flow.fetch_client_auth_session_dump = mock.Mock()
        flow.signup = mock.Mock(return_value=False)

        def get_auth_session():
            flow.result.access_token = "at-login"
            flow.result.session_token = "session-login"
            return flow.result.session_token, flow.result.access_token

        flow.get_auth_session = mock.Mock(side_effect=get_auth_session)
        return flow

    def test_password_then_totp_never_uses_the_mailbox(self):
        flow = self._flow(
            {
                "page": {"type": "login_password"},
                "continue_url": "https://auth.openai.com/log-in/password",
            }
        )
        flow.result.totp_secret = TOTP_SECRET
        flow.login_password_verify = mock.Mock(
            return_value={
                "page": {
                    "type": "mfa_challenge",
                    "payload": {"challenge_id": "challenge-from-payload"},
                }
            }
        )
        mail_provider = mock.Mock()

        result = flow.run_protocol_login(
            mail_provider,
            "login@example.invalid",
            "pw-login",
        )

        self.assertTrue(result.is_valid())
        code, challenge_id = flow.submit_mfa_totp.call_args.args
        self.assertEqual(challenge_id, "challenge-from-payload")
        self.assertTrue(verify_totp(TOTP_SECRET, code))
        mail_provider.prime.assert_not_called()
        mail_provider.wait_for_otp.assert_not_called()
        flow.signup.assert_not_called()

    def test_direct_password_page_bypasses_authorize_continue_and_mailbox(self):
        flow = self._flow({})
        flow.result.totp_secret = TOTP_SECRET
        flow._try_direct_password_login.return_value = {
            "page": {
                "type": "mfa_challenge",
                "payload": {"challenge_id": "direct-login-challenge"},
            }
        }
        mail_provider = mock.Mock()

        result = flow.run_protocol_login(
            mail_provider,
            "login@example.invalid",
            "pw-login",
        )

        self.assertTrue(result.is_valid())
        flow._try_direct_password_login.assert_called_once()
        flow.authorize_continue.assert_not_called()
        self.assertEqual(
            flow.submit_mfa_totp.call_args.args[1],
            "direct-login-challenge",
        )
        mail_provider.prime.assert_not_called()
        mail_provider.wait_for_otp.assert_not_called()

    def test_direct_password_page_runs_before_email_fallback_when_enabled(self):
        flow = self._flow({})
        flow.result.totp_secret = TOTP_SECRET
        flow._env_overrides["PROTOCOL_LOGIN_ALLOW_EMAIL_OTP_FALLBACK"] = "1"
        flow._try_direct_password_login.return_value = {
            "page": {
                "type": "mfa_challenge",
                "payload": {"challenge_id": "direct-before-fallback"},
            }
        }
        mail_provider = mock.Mock()

        result = flow.run_protocol_login(
            mail_provider,
            "login@example.invalid",
            "pw-login",
        )

        self.assertTrue(result.is_valid())
        flow._try_direct_password_login.assert_called_once()
        flow.authorize_continue.assert_not_called()
        self.assertEqual(
            flow.submit_mfa_totp.call_args.args[1],
            "direct-before-fallback",
        )
        mail_provider.wait_for_otp.assert_not_called()

    def test_direct_password_failure_retries_from_email_page_then_falls_back(self):
        flow = self._flow({})
        flow.result.totp_secret = TOTP_SECRET
        flow._env_overrides["PROTOCOL_LOGIN_ALLOW_EMAIL_OTP_FALLBACK"] = "1"
        flow._try_direct_password_login = mock.Mock(
            side_effect=RuntimeError(
                "密码登录失败: 401 - invalid_username_or_password"
            )
        )
        flow.authorize_continue.return_value = {
            "page": {"type": "email_otp_verification"},
            "continue_url": "https://auth.openai.com/email-verification",
        }
        flow.kickoff_otp_delivery = mock.Mock(return_value=True)
        flow.verify_otp = mock.Mock(
            return_value={
                "page": {"type": "external_url"},
                "continue_url": CALLBACK_URL,
            }
        )
        mail_provider = mock.Mock()
        mail_provider.wait_for_otp.return_value = "123456"
        order = mock.Mock()
        order.attach_mock(mail_provider.prime, "prime")
        order.attach_mock(flow.kickoff_otp_delivery, "resend")
        order.attach_mock(mail_provider.wait_for_otp, "wait")

        result = flow.run_protocol_login(
            mail_provider,
            "login@example.invalid",
            "pw-login",
        )

        self.assertTrue(result.is_valid())
        self.assertEqual(flow._try_direct_password_login.call_count, 2)
        flow.authorize_continue.assert_called_once()
        flow.kickoff_otp_delivery.assert_called_once()
        mail_provider.wait_for_otp.assert_called_once()
        self.assertEqual(
            [item[0] for item in order.mock_calls[:3]],
            ["prime", "resend", "wait"],
        )
        flow.verify_otp.assert_called_once_with("123456")
        flow.signup.assert_not_called()

    def test_account_callback_totp_still_prefers_direct_password_login(self):
        flow = self._flow({})
        flow.result.totp_secret = ""
        flow._account_callback = mock.Mock(
            return_value={
                "password": "pw-login",
                "totp_secret": TOTP_SECRET,
            }
        )
        flow._try_direct_password_login.return_value = {
            "page": {
                "type": "mfa_challenge",
                "payload": {"challenge_id": "totp-from-callback"},
            }
        }
        mail_provider = mock.Mock()

        result = flow.run_protocol_login(
            mail_provider,
            "login@example.invalid",
            "pw-login",
        )

        self.assertTrue(result.is_valid())
        flow._try_direct_password_login.assert_called_once()
        flow.authorize_continue.assert_not_called()
        self.assertEqual(
            flow.submit_mfa_totp.call_args.args[1],
            "totp-from-callback",
        )
        mail_provider.wait_for_otp.assert_not_called()

    def test_direct_password_helper_requests_password_sentinel(self):
        flow = AuthFlow.__new__(AuthFlow)
        flow.result = AuthResult()
        flow.result.device_id = "device-id"
        flow.session = mock.Mock()
        response = mock.Mock(
            status_code=200,
            url="https://auth.openai.com/log-in/password",
            text="",
        )
        flow.session.get.return_value = response
        flow._navigation_headers = mock.Mock(return_value={})
        flow._trace_http = mock.Mock()
        flow._get_cookie_value_by_name = mock.Mock(return_value="")
        flow.get_sentinel_token = mock.Mock(return_value="sentinel")
        flow.login_password_verify = mock.Mock(
            return_value={
                "page": {
                    "type": "mfa_challenge",
                    "payload": {"challenge_id": "challenge-id"},
                }
            }
        )

        step = flow._try_direct_password_login(
            "pw-login",
            referer="https://auth.openai.com/email-verification",
        )

        self.assertEqual(step["page"]["type"], "mfa_challenge")
        flow.get_sentinel_token.assert_called_once_with(
            "device-id",
            flow="password_verify",
        )
        flow.login_password_verify.assert_called_once_with("pw-login")

    def test_workspace_page_is_selected_before_callback(self):
        flow = self._flow(
            {
                "page": {"type": "login_password"},
                "continue_url": "https://auth.openai.com/log-in/password",
            }
        )
        flow.result.totp_secret = TOTP_SECRET
        flow.login_password_verify = mock.Mock(
            return_value={
                "page": {
                    "type": "mfa_challenge",
                    "payload": {"challenge_id": "challenge-id"},
                }
            }
        )
        workspace_step = {
            "page": {"type": "workspace"},
            "continue_url": "https://auth.openai.com/workspace",
            "oai-client-auth-session": {
                "workspaces": [
                    {"id": "personal-id", "kind": "personal"},
                    {"id": "organization-id", "kind": "organization"},
                ]
            },
        }
        flow.submit_mfa_totp.return_value = workspace_step
        flow.session = mock.Mock()
        workspace_response = mock.Mock(status_code=200)
        workspace_response.json.return_value = {
            "page": {"type": "external_url"},
            "continue_url": CALLBACK_URL,
        }
        flow.session.post.return_value = workspace_response
        flow._common_headers = mock.Mock(return_value={})
        flow._guard_phone_step = mock.Mock()
        flow._trace_http = mock.Mock()

        result = flow.run_protocol_login(
            mock.Mock(),
            "login@example.invalid",
            "pw-login",
        )

        self.assertTrue(result.is_valid())
        flow.session.post.assert_called_once_with(
            "https://auth.openai.com/api/accounts/workspace/select",
            headers={"Content-Type": "application/json"},
            json={"workspace_id": "organization-id"},
            timeout=30,
        )
        flow.follow_redirect_chain.assert_called_with(CALLBACK_URL)

    def test_email_otp_workspace_is_selected_before_callback(self):
        flow = self._flow(
            {
                "page": {"type": "email_otp_verification"},
                "continue_url": "https://auth.openai.com/email-verification",
            }
        )
        flow.kickoff_otp_delivery = mock.Mock(return_value=True)
        flow.verify_otp = mock.Mock(
            return_value={
                "page": {"type": "workspace"},
                "continue_url": "https://auth.openai.com/workspace",
                "oai-client-auth-session": {
                    "workspaces": [
                        {"id": "organization-id", "kind": "organization"},
                    ]
                },
            }
        )
        flow._select_workspace_if_needed = mock.Mock(
            return_value={
                "page": {"type": "external_url"},
                "continue_url": CALLBACK_URL,
            }
        )
        mail_provider = mock.Mock()
        mail_provider.wait_for_otp.return_value = "000000"

        result = flow.run_protocol_login(
            mail_provider,
            "login@example.invalid",
            "pw-login",
        )

        self.assertTrue(result.is_valid())
        flow._select_workspace_if_needed.assert_called_once()
        flow.follow_redirect_chain.assert_called_with(CALLBACK_URL)

    def test_direct_mfa_challenge_is_handled_before_signup_probe(self):
        flow = self._flow(
            {
                "page": {
                    "type": "mfa_challenge",
                    "payload": {"challenge_id": "direct-challenge"},
                }
            }
        )
        flow.result.totp_secret = TOTP_SECRET
        flow.login_password_verify = mock.Mock()
        mail_provider = mock.Mock()

        result = flow.run_protocol_login(
            mail_provider,
            "login@example.invalid",
            "pw-login",
        )

        self.assertTrue(result.is_valid())
        self.assertEqual(
            flow.submit_mfa_totp.call_args.args[1],
            "direct-challenge",
        )
        flow.login_password_verify.assert_not_called()
        mail_provider.wait_for_otp.assert_not_called()
        flow.signup.assert_not_called()

    def test_email_otp_page_fails_without_reading_mail_for_credential_only_login(self):
        flow = self._flow(
            {
                "page": {"type": "email_otp_verification"},
                "continue_url": "https://auth.openai.com/email-verification",
            }
        )
        flow.result.totp_secret = TOTP_SECRET
        flow.kickoff_otp_delivery = mock.Mock()
        flow.send_otp = mock.Mock()
        mail_provider = mock.Mock()

        with self.assertRaisesRegex(RuntimeError, "仅允许密码 \\+ TOTP"):
            flow.run_protocol_login(
                mail_provider,
                "login@example.invalid",
                "pw-login",
            )

        mail_provider.wait_for_otp.assert_not_called()
        flow.kickoff_otp_delivery.assert_not_called()
        flow.send_otp.assert_not_called()
        flow.signup.assert_not_called()

    def test_password_failure_falls_back_to_email_otp_when_enabled(self):
        flow = self._flow(
            {
                "page": {"type": "login_password"},
                "continue_url": "https://auth.openai.com/log-in/password",
            }
        )
        flow.result.totp_secret = TOTP_SECRET
        flow._env_overrides["PROTOCOL_LOGIN_ALLOW_EMAIL_OTP_FALLBACK"] = "1"
        flow.login_password_verify = mock.Mock(
            side_effect=RuntimeError(
                "密码登录失败: 401 - invalid_username_or_password"
            )
        )
        flow.kickoff_otp_delivery = mock.Mock(return_value=True)
        flow.verify_otp = mock.Mock(
            return_value={
                "page": {"type": "external_url"},
                "continue_url": CALLBACK_URL,
            }
        )
        mail_provider = mock.Mock()
        mail_provider.wait_for_otp.return_value = "123456"
        order = mock.Mock()
        order.attach_mock(mail_provider.prime, "prime")
        order.attach_mock(flow.kickoff_otp_delivery, "resend")
        order.attach_mock(mail_provider.wait_for_otp, "wait")

        result = flow.run_protocol_login(
            mail_provider,
            "login@example.invalid",
            "pw-login",
        )

        self.assertTrue(result.is_valid())
        flow.login_password_verify.assert_called_once_with("pw-login")
        flow.kickoff_otp_delivery.assert_called_once()
        mail_provider.wait_for_otp.assert_called_once()
        self.assertEqual(
            [item[0] for item in order.mock_calls[:3]],
            ["prime", "resend", "wait"],
        )
        flow.verify_otp.assert_called_once_with("123456")
        flow.signup.assert_not_called()
        flow.follow_redirect_chain.assert_called_with(CALLBACK_URL)

    def test_password_failure_stays_locked_without_fallback_flag(self):
        flow = self._flow(
            {
                "page": {"type": "login_password"},
                "continue_url": "https://auth.openai.com/log-in/password",
            }
        )
        flow.result.totp_secret = TOTP_SECRET
        flow._try_direct_password_login = mock.Mock(
            side_effect=RuntimeError(
                "密码登录失败: 401 - invalid_username_or_password"
            )
        )
        mail_provider = mock.Mock()

        with self.assertRaisesRegex(RuntimeError, "仅允许密码 \\+ TOTP"):
            flow.run_protocol_login(
                mail_provider,
                "login@example.invalid",
                "pw-login",
            )

        mail_provider.wait_for_otp.assert_not_called()
        flow.signup.assert_not_called()

    def test_email_otp_then_totp_is_completed_before_callback(self):
        flow = self._flow(
            {
                "page": {"type": "email_otp_verification"},
                "continue_url": "https://auth.openai.com/email-verification",
            }
        )
        flow.result.totp_secret = TOTP_SECRET
        flow._env_overrides["PROTOCOL_LOGIN_ALLOW_EMAIL_OTP_FALLBACK"] = "1"
        flow.kickoff_otp_delivery = mock.Mock(return_value=True)
        flow.verify_otp = mock.Mock(
            return_value={
                "page": {"type": "mfa_challenge"},
                "continue_url": "https://auth.openai.com/mfa-challenge/challenge-1",
            }
        )
        mail_provider = mock.Mock()
        mail_provider.wait_for_otp.return_value = "123456"

        result = flow.run_protocol_login(
            mail_provider,
            "login@example.invalid",
            "pw-login",
        )

        self.assertTrue(result.is_valid())
        flow.submit_mfa_totp.assert_called_once()
        self.assertTrue(
            verify_totp(TOTP_SECRET, flow.submit_mfa_totp.call_args.args[0])
        )
        self.assertEqual(
            flow.submit_mfa_totp.call_args.args[1],
            "challenge-1",
        )
        flow.signup.assert_not_called()

    def test_mfa_without_totp_secret_fails_explicitly(self):
        flow = self._flow(
            {
                "page": {
                    "type": "mfa_challenge",
                    "payload": {"challenge_id": "direct-challenge"},
                }
            }
        )

        with self.assertRaisesRegex(RuntimeError, "没有可用密钥"):
            flow.run_protocol_login(
                mock.Mock(),
                "login@example.invalid",
                "pw-login",
            )


class CodexLoginMailboxTests(unittest.TestCase):
    def test_codex_otp_branch_primes_before_resend_and_wait(self):
        flow = AuthFlow.__new__(AuthFlow)
        flow.result = AuthResult()
        flow.result.email = "login@example.invalid"
        flow.result.device_id = "device-id"
        flow._account_callback = None
        flow._env_overrides = {"OTP_TIMEOUT": "30"}
        flow._resolve_login_password = mock.Mock(
            return_value=("pw-login", True)
        )
        flow.get_sentinel_token = mock.Mock(return_value="sentinel")
        flow.authorize_continue = mock.Mock(
            return_value={
                "page": {"type": "email_otp_verification"},
                "continue_url": "https://auth.openai.com/email-verification",
            }
        )
        flow._normalize_continue_url = mock.Mock(side_effect=lambda value: value)
        flow.kickoff_otp_delivery = mock.Mock(return_value=True)
        flow.verify_otp = mock.Mock(return_value={"continue_url": CALLBACK_URL})
        flow._is_add_phone_state = mock.Mock(return_value=False)
        mail_provider = mock.Mock()
        mail_provider.wait_for_otp.return_value = "123456"
        order = mock.Mock()
        order.attach_mock(mail_provider.prime, "prime")
        order.attach_mock(flow.kickoff_otp_delivery, "resend")
        order.attach_mock(mail_provider.wait_for_otp, "wait")

        flow._codex_drive_login_from_log_in(mail_provider)

        self.assertEqual(
            [item[0] for item in order.mock_calls[:3]],
            ["prime", "resend", "wait"],
        )


class OAuthAccountDeactivationTests(unittest.TestCase):
    def _flow(self, drive_error):
        flow = AuthFlow.__new__(AuthFlow)
        flow._codex_rt_attempted = False
        flow._env_overrides = {"OAUTH_CODEX_RT_ALLOW_RETRY": "0"}
        flow._build_codex_authorize = mock.Mock(
            return_value=(
                "https://auth.openai.com/oauth/authorize?prompt=login",
                "state",
                "verifier",
                "http://localhost:1455/auth/callback",
                "client-id",
            )
        )
        flow._follow_authorize_for_callback = mock.Mock(
            return_value=("", "https://auth.openai.com/log-in")
        )
        flow._codex_drive_login_from_log_in = mock.Mock(side_effect=drive_error)
        flow._drop_query_keys = mock.Mock(
            return_value="https://auth.openai.com/oauth/authorize"
        )
        flow._sms_callback = None
        flow._is_add_phone_state = mock.Mock(return_value=False)
        return flow

    def test_deleted_account_is_not_swallowed_into_no_prompt_fallback(self):
        flow = self._flow(
            RuntimeError(
                "403 - You do not have an account because it has been deleted or deactivated."
            )
        )

        with self.assertRaisesRegex(
            AccountDeactivatedError, "deleted or deactivated"
        ):
            flow.oauth_codex_rt_exchange(mail_provider=mock.Mock())

        flow._follow_authorize_for_callback.assert_called_once()

    def test_non_account_errors_still_use_no_prompt_fallback(self):
        for message in (
            "403 - deactivated_workspace",
            "401 - invalid_username_or_password",
            "403 Forbidden",
        ):
            with self.subTest(message=message):
                flow = self._flow(RuntimeError(message))

                self.assertFalse(
                    flow.oauth_codex_rt_exchange(mail_provider=mock.Mock())
                )

                self.assertEqual(
                    flow._follow_authorize_for_callback.call_count,
                    2,
                )


if __name__ == "__main__":
    unittest.main()
