import unittest
from unittest import mock

from platforms.chatgpt.protocol import totp
from platforms.chatgpt.protocol.auth_flow import AuthFlow
from platforms.chatgpt.protocol.two_factor import (
    TwoFactorBindResult,
    bind_totp_inline,
    bind_totp_via_login,
    enroll_totp,
)
from platforms.chatgpt.registration_engine import ChatGPTRegistrationEngine
from services import chatgpt_two_factor

SECRET = "JBSWY3DPEHPK3PXP"


class _Resp:
    def __init__(self, status_code=200, payload=None, text="", *, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else ("{}" if payload is None else "")
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeSession:
    """按 URL 排队响应，顺便记下每个请求的 headers / body。"""

    def __init__(self, responses):
        self._responses = {url: list(items) for url, items in responses.items()}
        self.calls = []

    def _pop(self, method, url, headers, json_body):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json_body})
        queue = self._responses.get(url)
        if not queue:
            raise AssertionError(f"没有为 {method} {url} 准备响应")
        return queue.pop(0)

    def get(self, url, headers=None, timeout=None, **kwargs):
        return self._pop("GET", url, headers or {}, None)

    def post(self, url, headers=None, json=None, timeout=None, **kwargs):
        return self._pop("POST", url, headers or {}, json)


class _FakeFlow:
    def __init__(self, responses):
        self.session = _FakeSession(responses)
        self.result = mock.Mock(access_token="at-inline", totp_secret="")

    def _common_headers(self, referer=""):
        return {"Referer": referer}

    def _trace_http(self, *args, **kwargs):
        return None


def _bind_responses(*, mfa_enabled=False, enroll=None, activate_status=200):
    enroll_payload = (
        {"secret": SECRET, "session_id": "sess-1", "factor": {"id": "factor-1"}}
        if enroll is None
        else enroll
    )
    return {
        "https://chatgpt.com/backend-api/accounts/mfa_info": [
            _Resp(200, {"mfa_enabled": mfa_enabled, "factors": {"totp": mfa_enabled}}),
            _Resp(200, {"mfa_enabled": True, "factors": {"totp": True}}),
        ],
        "https://chatgpt.com/backend-api/accounts/mfa/enroll": [_Resp(200, enroll_payload)],
        "https://chatgpt.com/backend-api/accounts/mfa/user/activate_enrollment": [
            _Resp(activate_status, {"success": activate_status == 200}, text='{"message":"太频繁"}')
        ],
    }


class TotpTests(unittest.TestCase):
    def test_known_vector_matches_rfc_reference(self):
        # RFC 6238 附录 B 的 SHA1 向量：T = 59s 对应 94287082
        self.assertEqual(totp.hotp("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", 1, digits=8), "94287082")

    def test_code_is_six_digits_and_verifies_within_window(self):
        code = totp.totp_now(SECRET, at=1_700_000_000)
        self.assertRegex(code, r"^\d{6}$")
        self.assertTrue(totp.verify_totp(SECRET, code, at=1_700_000_000))
        # 前后各一个窗口都认，跨窗口提交不至于白跑一次
        self.assertTrue(totp.verify_totp(SECRET, code, at=1_700_000_000 + 30))
        self.assertFalse(totp.verify_totp(SECRET, code, at=1_700_000_000 + 300))

    def test_secret_is_normalized_before_decoding(self):
        spaced = "jbsw y3dp ehpk 3pxp"
        self.assertEqual(totp.totp_now(spaced, at=1_700_000_000), totp.totp_now(SECRET, at=1_700_000_000))

    def test_otpauth_uri_carries_secret_and_issuer(self):
        uri = totp.otpauth_uri(SECRET, "demo@example.com")
        self.assertTrue(uri.startswith("otpauth://totp/"))
        self.assertIn(f"secret={SECRET}", uri)
        self.assertIn("issuer=ChatGPT", uri)
        self.assertEqual(totp.otpauth_uri("", "demo@example.com"), "")


class EnrollTests(unittest.TestCase):
    def setUp(self):
        # 复核前那 2 秒是留给服务端落库的，测试里没有服务端
        patcher = mock.patch("platforms.chatgpt.protocol.two_factor.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_happy_path_enrolls_activates_and_returns_secret(self):
        flow = _FakeFlow(_bind_responses())

        result = enroll_totp(flow, "at-1")

        self.assertTrue(result.ok)
        self.assertEqual(result.secret, SECRET)
        self.assertEqual(result.factor_id, "factor-1")
        # 密钥要在返回之前就挂到 result 上，activate 再炸也不至于丢
        self.assertEqual(flow.result.totp_secret, SECRET)

        activate = [c for c in flow.session.calls if c["url"].endswith("activate_enrollment")][0]
        self.assertEqual(activate["json"]["factor_type"], "totp")
        self.assertEqual(activate["json"]["session_id"], "sess-1")
        self.assertTrue(totp.verify_totp(SECRET, activate["json"]["code"]))
        self.assertEqual(activate["headers"]["Authorization"], "Bearer at-1")

    def test_already_bound_account_is_not_re_enrolled(self):
        flow = _FakeFlow(_bind_responses(mfa_enabled=True))

        result = enroll_totp(flow, "at-1")

        self.assertFalse(result.ok)
        self.assertTrue(result.already_bound)
        self.assertEqual(result.secret, "")
        self.assertNotIn(
            "https://chatgpt.com/backend-api/accounts/mfa/enroll",
            [call["url"] for call in flow.session.calls],
        )

    def test_replace_existing_skips_the_already_bound_guard(self):
        flow = _FakeFlow(_bind_responses(mfa_enabled=True))

        result = enroll_totp(flow, "at-1", replace_existing=True)

        self.assertTrue(result.ok)
        self.assertEqual(result.secret, SECRET)
        enroll = [c for c in flow.session.calls if c["url"].endswith("/mfa/enroll")]
        self.assertEqual(len(enroll), 1)
        mfa_info_calls = [
            c
            for c in flow.session.calls
            if c["url"].endswith("/mfa_info")
        ]
        self.assertEqual(len(mfa_info_calls), 1)

    def test_workspace_account_id_scopes_all_mfa_requests(self):
        flow = _FakeFlow(_bind_responses())

        result = enroll_totp(
            flow,
            "at-1",
            account_id="team-workspace",
        )

        self.assertTrue(result.ok)
        self.assertEqual(len(flow.session.calls), 4)
        for call in flow.session.calls:
            self.assertEqual(
                call["headers"]["ChatGPT-Account-ID"],
                "team-workspace",
            )

    def test_replacement_requires_explicit_activation_confirmation(self):
        responses = _bind_responses(mfa_enabled=True)
        responses[
            "https://chatgpt.com/backend-api/accounts/mfa/user/activate_enrollment"
        ] = [_Resp(200, {})]

        result = enroll_totp(
            _FakeFlow(responses),
            "at-1",
            replace_existing=True,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.secret, SECRET)
        self.assertIn("未明确返回 success=true", result.summary())

    def test_enroll_without_secret_is_a_failure(self):
        flow = _FakeFlow(_bind_responses(enroll={"session_id": "sess-1"}))

        result = enroll_totp(flow, "at-1")

        self.assertFalse(result.ok)
        self.assertIn("secret", result.error_message)

    def test_unusable_secret_is_reported_instead_of_raising(self):
        flow = _FakeFlow(
            _bind_responses(enroll={"secret": "not base32!", "session_id": "sess-1"})
        )

        result = enroll_totp(flow, "at-1")

        self.assertFalse(result.ok)
        self.assertIn("Base32", result.error_message)

    def test_activate_failure_keeps_the_secret_for_the_caller(self):
        flow = _FakeFlow(_bind_responses(activate_status=429))

        result = enroll_totp(flow, "at-1")

        self.assertFalse(result.ok)
        self.assertEqual(result.secret, SECRET)
        self.assertIn("429", result.error_message)

    def test_probe_failure_stops_before_enrollment(self):
        flow = _FakeFlow({"https://chatgpt.com/backend-api/accounts/mfa_info": [_Resp(403)]})

        result = enroll_totp(flow, "at-1")

        self.assertFalse(result.ok)
        self.assertIn("mfa_info 403", result.summary())
        self.assertEqual([call["method"] for call in flow.session.calls], ["GET"])

    def test_activation_timeout_returns_the_already_issued_secret(self):
        flow = _FakeFlow(_bind_responses())

        with mock.patch("platforms.chatgpt.protocol.two_factor._activate", side_effect=TimeoutError):
            result = enroll_totp(flow, "at-1")

        self.assertFalse(result.ok)
        self.assertEqual(result.secret, SECRET)
        self.assertIn("TimeoutError", result.summary())

    def test_activation_is_not_reported_as_success_without_confirmation(self):
        responses = _bind_responses()
        responses["https://chatgpt.com/backend-api/accounts/mfa_info"][1] = _Resp(
            200, {"mfa_enabled": False, "factors": {}}
        )

        result = enroll_totp(_FakeFlow(responses), "at-1")

        self.assertFalse(result.ok)
        self.assertEqual(result.secret, SECRET)
        self.assertIn("激活后未确认启用", result.summary())

    def test_missing_access_token_short_circuits(self):
        flow = _FakeFlow({})
        self.assertFalse(enroll_totp(flow, "").ok)
        self.assertEqual(flow.session.calls, [])


class BindInlineTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("platforms.chatgpt.protocol.two_factor.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_inline_falls_back_to_flow_access_token(self):
        flow = _FakeFlow(_bind_responses())

        result = bind_totp_inline(flow)

        self.assertTrue(result.ok)
        enroll = [c for c in flow.session.calls if c["url"].endswith("/mfa/enroll")][0]
        self.assertEqual(enroll["headers"]["Authorization"], "Bearer at-inline")

    def test_inline_rejects_expired_web_access_token_without_network(self):
        import base64
        import json

        payload = base64.urlsafe_b64encode(
            json.dumps({"exp": 1}).encode()
        ).rstrip(b"=").decode()
        flow = _FakeFlow({})

        result = bind_totp_inline(flow, f"x.{payload}.y")

        self.assertFalse(result.ok)
        self.assertIn("已过期", result.error_message)
        self.assertEqual(flow.session.calls, [])

    def test_inline_never_raises(self):
        flow = _FakeFlow({})
        flow.result.access_token = "at-inline"

        result = bind_totp_inline(flow)

        self.assertFalse(result.ok)
        self.assertIn("没有为", result.error_message)

    def test_slow_path_requires_email_and_password(self):
        self.assertFalse(bind_totp_via_login(mock.Mock(), "", "pw").ok)
        self.assertFalse(bind_totp_via_login(mock.Mock(), "a@b.com", "").ok)


class BindLoginTests(unittest.TestCase):
    def test_replace_login_uses_old_totp_and_disables_signup(self):
        flow = mock.Mock(spec=AuthFlow)
        flow.result = mock.Mock(totp_secret="")
        flow._env_overrides = {}
        flow.run_protocol_login.return_value = mock.Mock(access_token="at-rotated")

        with mock.patch(
            "platforms.chatgpt.protocol.two_factor.AuthFlow",
            return_value=flow,
        ), mock.patch(
            "platforms.chatgpt.protocol.two_factor.enroll_totp",
            return_value=TwoFactorBindResult(ok=True),
        ) as enroll:
            result = bind_totp_via_login(
                mock.Mock(),
                "demo@example.com",
                "pw",
                totp_secret=SECRET,
                replace_existing=True,
                account_id="team-workspace",
            )

        self.assertTrue(result.ok)
        self.assertEqual(flow.result.totp_secret, SECRET)
        flow.run_protocol_login.assert_called_once_with(
            None,
            "demo@example.com",
            "pw",
        )
        self.assertEqual(flow._env_overrides["PROTOCOL_LOGIN_NO_SIGNUP"], "1")
        self.assertEqual(
            flow._env_overrides["OAUTH_CODEX_RT_BEFORE_CALLBACK"],
            "0",
        )
        self.assertEqual(flow._env_overrides["OAUTH_CODEX_RT_EXCHANGE"], "0")
        enroll.assert_called_once_with(
            flow,
            "at-rotated",
            replace_existing=True,
            account_id="team-workspace",
        )

    def test_replace_login_without_old_totp_does_not_start_network_login(self):
        flow = mock.Mock(spec=AuthFlow)
        flow.result = mock.Mock(totp_secret="")
        flow._env_overrides = {}

        with mock.patch(
            "platforms.chatgpt.protocol.two_factor.AuthFlow",
            return_value=flow,
        ):
            result = bind_totp_via_login(
                mock.Mock(),
                "demo@example.com",
                "pw",
                replace_existing=True,
            )

        self.assertFalse(result.ok)
        self.assertIn("旧 TOTP", result.summary())
        flow.run_protocol_login.assert_not_called()

    def test_auth_url_reuses_warmup_device_id(self):
        flow = AuthFlow.__new__(AuthFlow)
        flow.result = mock.Mock(device_id="")
        flow._common_headers = mock.Mock(return_value={})
        flow._get_cookie_value_by_name = mock.Mock(return_value="warmup-device")
        flow._remember_oauth_params = mock.Mock()
        flow._trace_http = mock.Mock()
        flow.session = mock.Mock()
        flow.session.post.return_value = _Resp(
            200,
            {"url": "https://auth.openai.com/authorize?state=test"},
        )

        flow.get_auth_url("csrf")

        self.assertEqual(flow.result.device_id, "warmup-device")
        request_url = flow.session.post.call_args.args[0]
        self.assertIn("ext-oai-did=warmup-device", request_url)

    def test_invalid_login_state_is_reported_before_otp(self):
        flow = mock.Mock(spec=AuthFlow, _last_sentinel_token="")
        response = _Resp(409, {"error": {"code": "invalid_state"}}, '{"error":{"code":"invalid_state"}}')
        response.headers = {"x-request-id": "request-1"}
        flow.session = mock.Mock()
        flow.session.post.return_value = response
        flow._common_headers.return_value = {}
        flow.authorize_continue.side_effect = AuthFlow.authorize_continue.__get__(flow)

        with mock.patch("platforms.chatgpt.protocol.two_factor.AuthFlow", return_value=flow):
            result = bind_totp_via_login(mock.Mock(), "demo@example.com", "pw")

        self.assertFalse(result.ok)
        self.assertIn("HTTP 409 invalid_state", result.summary())
        flow.verify_otp.assert_not_called()
        flow._consume_callback_for_session.assert_not_called()

    def test_otp_continuation_reaches_the_callback_before_enrollment(self):
        flow = mock.Mock(spec=AuthFlow, _last_sentinel_token="", _ua="test-agent")
        flow.result = mock.Mock(
            access_token="at-1",
            refresh_token="",
            session_token="",
            id_token="",
            cookie_header="",
            device_id="",
        )
        start_url = "https://auth.openai.com/continue"
        callback_url = "https://chatgpt.com/api/auth/callback/openai?code=test&state=test"
        flow.authorize_continue.return_value = {"page": {"type": "email_otp_verification"}}
        flow.verify_otp.return_value = {"continue_url": start_url}
        flow._extract_page_type.side_effect = AuthFlow._extract_page_type
        flow._extract_continue_url_from_step.side_effect = AuthFlow._extract_continue_url_from_step
        flow._normalize_continue_url.side_effect = lambda url: url
        flow._is_mfa_challenge_state.side_effect = AuthFlow._is_mfa_challenge_state
        flow.follow_redirect_chain.return_value = (callback_url, "https://chatgpt.com/")
        flow._consume_callback_for_session.side_effect = AuthFlow._consume_callback_for_session.__get__(flow)
        flow.session = mock.Mock()
        flow.session.get.side_effect = [
            _Resp(302, headers={"Location": "/"}),
            _Resp(),
        ]
        flow.get_auth_session.return_value = ("", "at-1")
        with mock.patch("platforms.chatgpt.protocol.two_factor.AuthFlow", return_value=flow), mock.patch(
            "platforms.chatgpt.protocol.two_factor._obtain_otp", return_value="000000"
        ), mock.patch(
            "platforms.chatgpt.protocol.two_factor.enroll_totp", return_value=TwoFactorBindResult(ok=True)
        ) as enroll:
            result = bind_totp_via_login(mock.Mock(), "demo@example.com", "pw", mail_provider=mock.Mock())

        self.assertTrue(result.ok)
        self.assertEqual(
            [call.args[0] for call in flow.session.get.call_args_list],
            [callback_url, "https://chatgpt.com/"],
        )
        flow.follow_redirect_chain.assert_called_once_with(start_url)
        flow.get_auth_session.assert_called_once_with()
        enroll.assert_called_once_with(flow, "at-1", account_id="")

    def test_otp_workspace_is_selected_before_the_callback(self):
        flow = mock.Mock(spec=AuthFlow, _last_sentinel_token="", _ua="test-agent")
        flow.result = mock.Mock(
            access_token="at-workspace",
            refresh_token="",
            session_token="session-workspace",
            id_token="",
            cookie_header="",
            device_id="device-workspace",
        )
        callback_url = "https://chatgpt.com/api/auth/callback/openai?code=test&state=test"
        workspace_step = {
            "page": {"type": "workspace"},
            "continue_url": "https://auth.openai.com/workspace",
            "oai-client-auth-session": {
                "workspaces": [
                    {"id": "organization-id", "kind": "organization"},
                ]
            },
        }
        selected_step = {
            "page": {"type": "external_url"},
            "continue_url": callback_url,
        }
        flow.authorize_continue.return_value = {
            "page": {"type": "email_otp_verification"},
            "continue_url": "https://auth.openai.com/email-verification",
        }
        flow.verify_otp.return_value = workspace_step
        flow._extract_page_type.side_effect = AuthFlow._extract_page_type
        flow._extract_continue_url_from_step.side_effect = (
            AuthFlow._extract_continue_url_from_step
        )
        flow._normalize_continue_url.side_effect = lambda url: url
        flow._select_workspace_if_needed.return_value = selected_step
        flow._is_mfa_challenge_state.return_value = False
        flow.follow_redirect_chain.return_value = (callback_url, "https://chatgpt.com/")
        flow._consume_callback_for_session.return_value = True
        flow.get_auth_session.return_value = ("", "at-workspace")

        with mock.patch(
            "platforms.chatgpt.protocol.two_factor.AuthFlow",
            return_value=flow,
        ), mock.patch(
            "platforms.chatgpt.protocol.two_factor._obtain_otp",
            return_value="000000",
        ), mock.patch(
            "platforms.chatgpt.protocol.two_factor._resolve_team_workspace_id",
            return_value="team-workspace",
        ), mock.patch(
            "platforms.chatgpt.protocol.two_factor.enroll_totp",
            return_value=TwoFactorBindResult(ok=True),
        ) as enroll:
            result = bind_totp_via_login(
                mock.Mock(),
                "demo@example.com",
                "pw",
                mail_provider=mock.Mock(),
            )

        self.assertTrue(result.ok, result.summary())
        flow._select_workspace_if_needed.assert_called_once_with(workspace_step)
        flow.follow_redirect_chain.assert_called_once_with(callback_url)
        enroll.assert_called_once_with(
            flow,
            "at-workspace",
            account_id="team-workspace",
        )
        self.assertEqual(result.workspace_account_id, "team-workspace")

    def test_callback_helper_failure_still_uses_a_valid_auth_session(self):
        flow = mock.Mock(spec=AuthFlow, _last_sentinel_token="")
        flow.result = mock.Mock(
            access_token="at-from-session",
            refresh_token="",
            session_token="",
            id_token="",
            cookie_header="",
            device_id="",
        )
        callback_url = "https://chatgpt.com/api/auth/callback/openai?code=test&state=test"
        flow.authorize_continue.return_value = {"page": {"type": "email_otp_verification"}}
        flow.verify_otp.return_value = {"continue_url": "https://auth.openai.com/continue"}
        flow._extract_page_type.side_effect = AuthFlow._extract_page_type
        flow._extract_continue_url_from_step.side_effect = AuthFlow._extract_continue_url_from_step
        flow._normalize_continue_url.side_effect = lambda url: url
        flow._is_mfa_challenge_state.return_value = False
        flow.follow_redirect_chain.return_value = (callback_url, "https://chatgpt.com/")
        flow._consume_callback_for_session.return_value = False
        flow.get_auth_session.return_value = ("", "at-from-session")

        with mock.patch("platforms.chatgpt.protocol.two_factor.AuthFlow", return_value=flow), mock.patch(
            "platforms.chatgpt.protocol.two_factor._obtain_otp", return_value="000000"
        ), mock.patch(
            "platforms.chatgpt.protocol.two_factor.enroll_totp",
            return_value=TwoFactorBindResult(ok=True),
        ) as enroll:
            result = bind_totp_via_login(
                mock.Mock(),
                "demo@example.com",
                "pw",
                mail_provider=mock.Mock(),
            )

        self.assertTrue(result.ok)
        enroll.assert_called_once_with(
            flow,
            "at-from-session",
            account_id="",
        )

    def test_callback_does_not_follow_a_redirect_to_an_unrelated_host(self):
        flow = mock.Mock(spec=AuthFlow, _ua="test-agent")
        flow.session = mock.Mock()
        flow.session.get.return_value = _Resp(302, headers={"Location": "https://example.com/"})
        flow._is_mfa_challenge_state.side_effect = AuthFlow._is_mfa_challenge_state

        self.assertFalse(AuthFlow._consume_callback_for_session(flow, "https://auth.openai.com/continue"))

        flow.session.get.assert_called_once()

    def test_callback_failure_reports_that_email_otp_was_verified(self):
        flow = mock.Mock(spec=AuthFlow, _last_sentinel_token="")
        callback_url = "https://chatgpt.com/api/auth/callback/openai?code=test&state=test"
        flow.authorize_continue.return_value = {"page": {"type": "email_otp_verification"}}
        flow.verify_otp.return_value = {"continue_url": "https://auth.openai.com/continue"}
        flow._extract_page_type.side_effect = AuthFlow._extract_page_type
        flow._extract_continue_url_from_step.side_effect = AuthFlow._extract_continue_url_from_step
        flow._normalize_continue_url.side_effect = lambda url: url
        flow._is_mfa_challenge_state.return_value = False
        flow.follow_redirect_chain.return_value = (callback_url, "https://chatgpt.com/")
        flow._consume_callback_for_session.return_value = False
        flow.get_auth_session.return_value = ("", "")

        with mock.patch("platforms.chatgpt.protocol.two_factor.AuthFlow", return_value=flow), mock.patch(
            "platforms.chatgpt.protocol.two_factor._obtain_otp", return_value="000000"
        ):
            result = bind_totp_via_login(mock.Mock(), "demo@example.com", "pw", mail_provider=mock.Mock())

        self.assertFalse(result.ok)
        self.assertIn("邮箱验证码已通过，但登录会话仍未返回 access_token", result.summary())
        flow.verify_otp.assert_called_once_with("000000")
        flow.get_auth_session.assert_called_once_with()


class RegistrationEngineTwoFactorTests(unittest.TestCase):
    def setUp(self):
        self.logs: list[str] = []

    def _engine(self, **overrides):
        kwargs = dict(mailbox=mock.Mock(), email="demo@example.com", bind_2fa=True)
        kwargs.update(overrides)
        return ChatGPTRegistrationEngine(log_fn=self.logs.append, **kwargs)

    def test_hook_is_only_attached_when_binding_is_enabled(self):
        with mock.patch(
            "platforms.chatgpt.registration_engine.AuthFlow"
        ) as auth_flow, mock.patch(
            "platforms.chatgpt.registration_engine.resolve_sms_settings", return_value={}
        ):
            self._engine(bind_2fa=False)._build_flow()
            self.assertIsNone(auth_flow.call_args.kwargs["on_session_ready"])

            self._engine(bind_2fa=True)._build_flow()
            self.assertIsNotNone(auth_flow.call_args.kwargs["on_session_ready"])

    def test_session_ready_hook_binds_and_logs_the_secret(self):
        engine = self._engine()
        flow = mock.Mock()

        with mock.patch(
            "platforms.chatgpt.registration_engine.bind_totp_inline",
            return_value=mock.Mock(ok=True, secret=SECRET, already_bound=False),
        ) as bind:
            engine._on_session_ready(flow, "at-1")

        bind.assert_called_once_with(flow, "at-1")
        self.assertTrue(any(SECRET in line for line in self.logs))

    def test_slow_path_runs_only_when_fast_path_left_no_secret(self):
        engine = self._engine()
        flow = mock.Mock()
        flow.result = mock.Mock(totp_secret=SECRET, email="demo@example.com", password="pw")

        with mock.patch("platforms.chatgpt.registration_engine.bind_totp_via_login") as slow:
            engine._ensure_two_factor(flow, None)

        slow.assert_not_called()

    def test_slow_path_binds_and_writes_the_secret_back(self):
        engine = self._engine()
        flow = mock.Mock()
        flow.result = mock.Mock(
            totp_secret="", bound_email="", email="demo@example.com", password="pw"
        )

        with mock.patch(
            "platforms.chatgpt.registration_engine.bind_totp_via_login",
            return_value=mock.Mock(ok=True, secret=SECRET, already_bound=False),
        ) as slow:
            engine._ensure_two_factor(flow, None)

        self.assertEqual(slow.call_args.args[1], "demo@example.com")
        self.assertEqual(slow.call_args.args[2], "pw")
        self.assertEqual(flow.result.totp_secret, SECRET)

    def test_phone_only_account_skips_the_slow_path(self):
        engine = self._engine()
        flow = mock.Mock()
        flow.result = mock.Mock(totp_secret="", bound_email="", email="+66123456789", password="pw")

        with mock.patch("platforms.chatgpt.registration_engine.bind_totp_via_login") as slow:
            engine._ensure_two_factor(flow, None)

        slow.assert_not_called()
        self.assertTrue(any("没有邮箱身份" in line for line in self.logs))

    def test_binding_disabled_does_nothing(self):
        engine = self._engine(bind_2fa=False)
        flow = mock.Mock()
        flow.result = mock.Mock(totp_secret="", bound_email="", email="demo@example.com", password="pw")

        with mock.patch("platforms.chatgpt.registration_engine.bind_totp_via_login") as slow:
            engine._ensure_two_factor(flow, None)

        slow.assert_not_called()


class PluginActionTests(unittest.TestCase):
    def _account(self, extra=None):
        from core.base_platform import Account, AccountStatus

        return Account(
            platform="chatgpt",
            email="demo@example.com",
            password="pw",
            token="at-1",
            status=AccountStatus.REGISTERED,
            extra=dict(extra or {}),
        )

    def test_bind_2fa_action_returns_the_secret_and_a_persistable_patch(self):
        from platforms.chatgpt.plugin import ChatGPTPlatform
        from platforms.chatgpt.protocol.two_factor import TwoFactorBindResult

        with mock.patch.object(
            chatgpt_two_factor,
            "bind_account_two_factor",
            return_value=TwoFactorBindResult(ok=True, secret=SECRET),
        ) as bind:
            result = ChatGPTPlatform().execute_action("bind_2fa", self._account(), {})

        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["totp_secret"], SECRET)
        self.assertEqual(result["account_extra_patch"]["totp_secret"], SECRET)
        self.assertEqual(bind.call_args.kwargs["email"], "demo@example.com")
        self.assertTrue(bind.call_args.kwargs["allow_login"])

    def test_bind_2fa_action_reports_failure_without_touching_the_secret(self):
        from platforms.chatgpt.plugin import ChatGPTPlatform
        from platforms.chatgpt.protocol.two_factor import TwoFactorBindResult

        with mock.patch.object(
            chatgpt_two_factor,
            "bind_account_two_factor",
            return_value=TwoFactorBindResult(error_message="enroll 403"),
        ):
            result = ChatGPTPlatform().execute_action("bind_2fa", self._account(), {})

        self.assertFalse(result["ok"])
        self.assertIn("enroll 403", result["error"])
        self.assertNotIn("totp_secret", result["account_extra_patch"])

    def test_bind_2fa_action_is_offered_on_the_accounts_page(self):
        from platforms.chatgpt.plugin import ChatGPTPlatform

        actions = {item["id"]: item["label"] for item in ChatGPTPlatform().get_platform_actions()}
        self.assertEqual(actions["bind_2fa"], "绑定 2FA")


class AccountBindServiceTests(unittest.TestCase):
    def test_workspace_id_is_read_from_every_persisted_probe_shape(self):
        self.assertEqual(
            chatgpt_two_factor._workspace_account_id(
                {
                    "plus_check": {"workspace_account_id": "plus-workspace"},
                }
            ),
            "plus-workspace",
        )
        self.assertEqual(
            chatgpt_two_factor._workspace_account_id(
                {
                    "chatgpt_local": {
                        "subscription": {"workspace_account_id": "local-workspace"}
                    }
                }
            ),
            "local-workspace",
        )
        self.assertEqual(
            chatgpt_two_factor._workspace_account_id(
                {
                    "chatgpt_team": {
                        "workspace_id": "legacy-workspace",
                        "plan": "team",
                    }
                }
            ),
            "legacy-workspace",
        )

    def test_existing_secret_is_never_overwritten(self):
        result = chatgpt_two_factor.bind_account_two_factor(
            email="demo@example.com", extra={"totp_secret": SECRET}, config={}, log_fn=lambda _: None
        )

        self.assertTrue(result.already_bound)
        self.assertEqual(result.secret, SECRET)

    def test_pending_secret_is_not_reported_as_already_bound(self):
        with mock.patch.object(chatgpt_two_factor, "_bind_via_session") as session_bind:
            result = chatgpt_two_factor.bind_account_two_factor(
                email="demo@example.com",
                extra={"totp_secret": SECRET, "chatgpt_2fa": {"bound": False}, "access_token": "at-1"},
                config={},
                log_fn=lambda _: None,
            )

        self.assertFalse(result.ok)
        self.assertFalse(result.already_bound)
        self.assertIn("启用状态未确认", result.summary())
        session_bind.assert_not_called()

    def test_session_reuse_is_tried_before_re_login(self):
        with mock.patch.object(
            chatgpt_two_factor,
            "_bind_via_session",
            return_value=mock.Mock(ok=True, secret=SECRET, already_bound=False),
        ) as session_bind, mock.patch.object(chatgpt_two_factor, "bind_totp_via_login") as login_bind:
            result = chatgpt_two_factor.bind_account_two_factor(
                email="demo@example.com",
                password="pw",
                extra={"access_token": "at-1"},
                config={},
                log_fn=lambda _: None,
            )

        session_bind.assert_called_once()
        login_bind.assert_not_called()
        self.assertEqual(result.secret, SECRET)

    def test_re_login_takes_over_when_the_session_is_dead(self):
        with mock.patch.object(
            chatgpt_two_factor,
            "_bind_via_session",
            return_value=TwoFactorBindResult(error_message="会话失效"),
        ), mock.patch.object(
            chatgpt_two_factor, "_resolve_mail_provider", return_value=None
        ), mock.patch.object(
            chatgpt_two_factor,
            "bind_totp_via_login",
            return_value=mock.Mock(ok=True, secret=SECRET, already_bound=False),
        ) as login_bind:
            result = chatgpt_two_factor.bind_account_two_factor(
                email="demo@example.com",
                password="pw",
                extra={"access_token": "at-1"},
                config={},
                log_fn=lambda _: None,
            )

        login_bind.assert_called_once()
        self.assertEqual(result.secret, SECRET)

    def test_re_login_is_skipped_without_a_password(self):
        with mock.patch.object(
            chatgpt_two_factor,
            "_bind_via_session",
            return_value=TwoFactorBindResult(error_message="会话失效"),
        ), mock.patch.object(chatgpt_two_factor, "bind_totp_via_login") as login_bind:
            result = chatgpt_two_factor.bind_account_two_factor(
                email="demo@example.com",
                extra={"access_token": "at-1"},
                config={},
                log_fn=lambda _: None,
            )

        login_bind.assert_not_called()
        self.assertIn("没有密码", result.error_message)

    def test_activation_failure_with_an_issued_secret_does_not_reenroll(self):
        pending = TwoFactorBindResult(secret=SECRET, error_message="TOTP 激活后未确认启用")
        with mock.patch.object(chatgpt_two_factor, "_bind_via_session", return_value=pending), mock.patch.object(
            chatgpt_two_factor, "bind_totp_via_login"
        ) as login_bind:
            result = chatgpt_two_factor.bind_account_two_factor(
                email="demo@example.com", password="pw", extra={"access_token": "at-1"}, config={}
            )

        self.assertIs(result, pending)
        login_bind.assert_not_called()
        self.assertEqual(chatgpt_two_factor.build_extra_patch(result)["totp_secret"], SECRET)

    def test_replacement_requires_a_stored_old_secret(self):
        with mock.patch.object(chatgpt_two_factor, "_bind_via_session") as session_bind, mock.patch.object(
            chatgpt_two_factor,
            "bind_totp_via_login",
        ) as login_bind:
            result = chatgpt_two_factor.bind_account_two_factor(
                email="demo@example.com",
                password="pw",
                extra={"access_token": "at-1"},
                config={},
                replace_existing=True,
            )

        self.assertFalse(result.ok)
        self.assertIn("没有旧 TOTP", result.summary())
        session_bind.assert_not_called()
        login_bind.assert_not_called()

    def test_replacement_reuses_session_before_password_login(self):
        with mock.patch.object(
            chatgpt_two_factor,
            "_bind_via_session",
            return_value=TwoFactorBindResult(ok=True, secret=SECRET),
        ) as session_bind, mock.patch.object(
            chatgpt_two_factor,
            "bind_totp_via_login",
        ) as login_bind:
            result = chatgpt_two_factor.bind_account_two_factor(
                email="demo@example.com",
                password="pw",
                extra={
                    "access_token": "at-1",
                    "totp_secret": "OLD-SECRET",
                    "workspace_id": "team-workspace",
                },
                config={},
                replace_existing=True,
            )

        self.assertTrue(result.ok)
        self.assertTrue(session_bind.call_args.kwargs["replace_existing"])
        self.assertEqual(
            session_bind.call_args.kwargs["account_id"],
            "team-workspace",
        )
        login_bind.assert_not_called()

    def test_replacement_password_login_passes_old_secret_without_mailbox(self):
        with mock.patch.object(
            chatgpt_two_factor,
            "_bind_via_session",
            return_value=TwoFactorBindResult(error_message="会话失效"),
        ), mock.patch.object(
            chatgpt_two_factor,
            "_resolve_mail_provider",
        ) as resolve_mailbox, mock.patch.object(
            chatgpt_two_factor,
            "bind_totp_via_login",
            return_value=TwoFactorBindResult(ok=True, secret=SECRET),
        ) as login_bind:
            result = chatgpt_two_factor.bind_account_two_factor(
                email="demo@example.com",
                password="pw",
                extra={
                    "access_token": "at-1",
                    "totp_secret": "OLD-SECRET",
                    "workspace_id": "team-workspace",
                },
                config={},
                replace_existing=True,
            )

        self.assertTrue(result.ok)
        resolve_mailbox.assert_not_called()
        self.assertIsNone(login_bind.call_args.kwargs["mail_provider"])
        self.assertEqual(
            login_bind.call_args.kwargs["totp_secret"],
            "OLD-SECRET",
        )
        self.assertTrue(login_bind.call_args.kwargs["replace_existing"])
        self.assertEqual(
            login_bind.call_args.kwargs["account_id"],
            "team-workspace",
        )

    def test_completed_replacement_overwrites_only_after_success(self):
        from core.db import AccountModel

        model = AccountModel(
            platform="chatgpt",
            email="demo@example.com",
            password="pw",
        )
        model.set_extra({"totp_secret": "OLD-SECRET"})

        patch = chatgpt_two_factor.apply_two_factor_result(
            model,
            TwoFactorBindResult(ok=True, secret=SECRET),
            replace_existing=True,
        )

        extra = model.get_extra()
        self.assertEqual(extra["totp_secret"], SECRET)
        self.assertEqual(extra["two_factor_rotation"]["status"], "completed")
        self.assertTrue(extra["chatgpt_2fa"]["bound"])
        self.assertEqual(patch["totp_secret"], SECRET)

    def test_replacement_persists_credentials_created_by_password_login(self):
        from core.db import AccountModel

        model = AccountModel(
            platform="chatgpt",
            email="demo@example.com",
            password="pw",
            token="old-at",
        )
        model.set_extra({"totp_secret": "OLD-SECRET"})

        patch = chatgpt_two_factor.apply_two_factor_result(
            model,
            TwoFactorBindResult(
                ok=True,
                secret=SECRET,
                access_token="new-at",
                session_token="new-st",
                cookie_header="oai-did=new-device",
                workspace_account_id="team-workspace",
            ),
            replace_existing=True,
        )

        extra = model.get_extra()
        self.assertEqual(model.token, "new-at")
        self.assertEqual(extra["access_token"], "new-at")
        self.assertEqual(extra["session_token"], "new-st")
        self.assertEqual(extra["cookies"], "oai-did=new-device")
        self.assertEqual(extra["workspace_account_id"], "team-workspace")
        self.assertEqual(patch["access_token"], "new-at")

    def test_uncertain_replacement_preserves_old_secret_and_candidate(self):
        from core.db import AccountModel

        model = AccountModel(
            platform="chatgpt",
            email="demo@example.com",
            password="pw",
        )
        model.set_extra({"totp_secret": "OLD-SECRET"})

        chatgpt_two_factor.apply_two_factor_result(
            model,
            TwoFactorBindResult(
                secret=SECRET,
                error_message="TOTP 激活后无法复核",
            ),
            replace_existing=True,
        )

        extra = model.get_extra()
        self.assertEqual(extra["totp_secret"], "OLD-SECRET")
        self.assertEqual(
            extra["two_factor_rotation"]["candidate_secret"],
            SECRET,
        )
        self.assertEqual(
            extra["two_factor_rotation"]["status"],
            "pending_activation",
        )
        self.assertTrue(extra["two_factor_rotation"]["previous_secret_preserved"])
        self.assertTrue(extra["chatgpt_2fa"]["bound"])

    def test_failure_before_activation_preserves_old_secret(self):
        from core.db import AccountModel

        model = AccountModel(
            platform="chatgpt",
            email="demo@example.com",
            password="pw",
        )
        model.set_extra({"totp_secret": "OLD-SECRET"})

        chatgpt_two_factor.apply_two_factor_result(
            model,
            TwoFactorBindResult(error_message="enroll 403"),
            replace_existing=True,
        )

        extra = model.get_extra()
        self.assertEqual(extra["totp_secret"], "OLD-SECRET")
        self.assertEqual(
            extra["two_factor_rotation"]["status"],
            "failed_before_activation",
        )
        self.assertTrue(extra["chatgpt_2fa"]["bound"])

    def test_patch_records_the_attempt_without_clobbering_a_missing_secret(self):
        from platforms.chatgpt.protocol.two_factor import TwoFactorBindResult

        failed = chatgpt_two_factor.build_extra_patch(
            TwoFactorBindResult(error_message="enroll 403")
        )
        self.assertNotIn("totp_secret", failed)
        self.assertFalse(failed["chatgpt_2fa"]["bound"])

        ok = chatgpt_two_factor.build_extra_patch(TwoFactorBindResult(ok=True, secret=SECRET))
        self.assertEqual(ok["totp_secret"], SECRET)
        self.assertTrue(ok["chatgpt_2fa"]["bound"])


if __name__ == "__main__":
    unittest.main()
