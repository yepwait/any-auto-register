import json
import unittest
from unittest import mock

from platforms.chatgpt.status_probe import (
    ProbeHTTPResult,
    _normalize_plan_type,
    _perform_get,
    _pick_active_workspace_subscription,
    probe_local_chatgpt_status,
)
from platforms.chatgpt.token_refresh import TokenRefreshManager


class DummyAccount:
    def __init__(self, *, token="", access_token="", refresh_token="", session_token="", extra=None, user_id=""):
        self.email = "demo@example.com"
        self.token = token
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.session_token = session_token
        self.extra = dict(extra or {})
        self.user_id = user_id


class ChatGPTStatusProbeTests(unittest.TestCase):
    def setUp(self):
        check = mock.patch("platforms.chatgpt.status_probe._probe_accounts_check", side_effect=TimeoutError)
        self.accounts_check = check.start()
        self.addCleanup(check.stop)

    def _probe(self, codex, accounts=None, extra=None):
        if accounts is not None:
            self.accounts_check.side_effect = None
            self.accounts_check.return_value = accounts
        account = DummyAccount(token="at", user_id="personal", extra=extra)
        valid = ProbeHTTPResult(200, {}, "", {"plan_type": "free"}, "", "ok")
        with mock.patch("platforms.chatgpt.status_probe._probe_backend_me", return_value=valid), mock.patch(
            "platforms.chatgpt.status_probe._probe_codex_usage", return_value=codex
        ):
            return probe_local_chatgpt_status(account)

    def test_explicit_codex_workspace_error_precedes_payment(self):
        for status in (402, 403):
            for key in ("detail", "error", ""):
                error = {"code": "deactivated_workspace", "message": "Disabled"}
                body = {key: error} if key else error
                response = mock.Mock(status_code=status, headers={}, text=json.dumps(body))
                with mock.patch("platforms.chatgpt.status_probe.cffi_requests.get", return_value=response):
                    codex = _perform_get("https://example.test", {}, None)
                probe = self._probe(codex)
                self.assertEqual(probe["codex"]["state"], "workspace_deactivated")
                self.assertEqual(probe["codex"]["message"], "Disabled")
                self.assertEqual(probe["subscription"]["workspace_status"], "inactive")
                self.assertEqual(probe["subscription"]["workspace_error_code"], "deactivated_workspace")

    def test_timeout_and_other_http_failures_keep_workspace_unknown(self):
        payment = ProbeHTTPResult(403, {}, "", {}, "", "Forbidden")
        for check in (None, payment, ProbeHTTPResult(200, {}, "", {}, "", "")):
            result = self._probe(payment, check)
            self.assertEqual(result["codex"]["state"], "payment_required")
            self.assertEqual(result["subscription"]["workspace_status"], "unknown")

    def test_accounts_check_prefers_matching_active_workspace_and_respects_false(self):
        entries = {
            key: {"account": {"plan_type": "team", "account_id": key},
                  "entitlement": {"has_active_subscription": True, "subscription_plan": "team"}}
            for key in ("other", "ours")
        }
        check = ProbeHTTPResult(200, {}, "", {"accounts": entries}, "", "")
        codex = ProbeHTTPResult(200, {}, "", {"account_id": "personal"}, "", "")
        result = self._probe(codex, check, {"chatgpt_team": {"workspace_id": "ours"}})
        self.assertEqual(result["subscription"]["workspace_account_id"], "ours")
        self.assertEqual(result["subscription"]["workspace_status"], "active")
        for item in entries.values():
            item["entitlement"]["has_active_subscription"] = False
        result = self._probe(codex, check)
        self.assertEqual(result["subscription"]["workspace_status"], "not_found")
        self.assertEqual(result["subscription"]["workspace_error_code"], "team_workspace_not_found")
        self.assertEqual(result["codex"]["state"], "usable")

    def test_codex_timeout_preserves_completed_accounts_check(self):
        self.accounts_check.side_effect = None
        self.accounts_check.return_value = ProbeHTTPResult(200, {}, "", {"accounts": {}}, "", "")
        valid = ProbeHTTPResult(200, {}, "", {"plan_type": "free"}, "", "ok")
        with mock.patch("platforms.chatgpt.status_probe._probe_backend_me", return_value=valid), mock.patch(
            "platforms.chatgpt.status_probe._probe_codex_usage", side_effect=TimeoutError("private")
        ):
            probe = probe_local_chatgpt_status(DummyAccount(token="at", user_id="personal"))
        self.assertEqual(probe["codex"]["state"], "probe_failed")
        self.assertEqual(probe["subscription"]["workspace_status"], "not_found")
        self.assertNotIn("private", json.dumps(probe))

    def test_oauth_error_whitelist_and_missing_access_token(self):
        for payload, status, expected in (
            ({"code": "a.B-c_:9", "error": "other"}, 400, "a.B-c_:9"),
            ({"error": {"code": "refresh_token_invalidated"}}, 401, "refresh_token_invalidated"),
            ({"error": "invalid_grant"}, 403, "invalid_grant"),
            ({"error": "x" * 81}, 401, ""),
            ({"code": "unsafe\n"}, 401, ""),
            ({"error": "Bearer private"}, 401, ""),
            ({}, 200, "missing_access_token"),
        ):
            payload.update(error_description="private", cookie="private", refresh_token="private")
            with mock.patch.object(TokenRefreshManager, "_create_session") as create:
                response = create.return_value.post.return_value
                response.status_code = status
                response.json.return_value = payload
                probe = probe_local_chatgpt_status(DummyAccount(refresh_token="private"))
            self.assertEqual(probe["auth"]["refresh_attempts"], [
                {"strategy": "oauth", "ok": False, "http_status": status, "error_code": expected},
            ])
            self.assertNotIn("private", json.dumps(probe))

    def test_refresh_exception_has_no_details(self):
        with mock.patch.object(TokenRefreshManager, "refresh_by_oauth_token", side_effect=RuntimeError("private")):
            probe = probe_local_chatgpt_status(DummyAccount(refresh_token="private"))
        self.assertEqual(probe["auth"]["refresh_attempts"], [
            {"strategy": "oauth", "ok": False, "http_status": 0, "error_code": ""},
        ])

    def test_probe_marks_missing_access_token(self):
        account = DummyAccount()

        result = probe_local_chatgpt_status(account)

        self.assertEqual(result["auth"]["state"], "missing_access_token")
        self.assertEqual(result["codex"]["state"], "skipped_auth_invalid")

    def test_probe_marks_invalidated_token(self):
        account = DummyAccount(token="access-token")

        with mock.patch(
            "platforms.chatgpt.status_probe._probe_backend_me",
            return_value=ProbeHTTPResult(
                status_code=401,
                headers={},
                body_text='{"error":{"code":"token_invalidated"}}',
                body_json={"error": {"code": "token_invalidated", "message": "invalidated"}},
                error_code="token_invalidated",
                message="invalidated",
            ),
        ):
            result = probe_local_chatgpt_status(account)

        self.assertEqual(result["auth"]["state"], "access_token_invalidated")
        self.assertEqual(result["codex"]["state"], "skipped_auth_invalid")

    def test_probe_reads_duck_typed_access_token_attributes(self):
        account = DummyAccount(access_token="access-token", session_token="session-token")

        with mock.patch(
            "platforms.chatgpt.status_probe._probe_backend_me",
            return_value=ProbeHTTPResult(
                status_code=401,
                headers={},
                body_text='{"error":{"code":"token_invalidated"}}',
                body_json={"error": {"code": "token_invalidated", "message": "invalidated"}},
                error_code="token_invalidated",
                message="invalidated",
            ),
        ), mock.patch(
            "platforms.chatgpt.token_refresh.TokenRefreshManager.refresh_by_session_token",
            return_value=type("Refresh", (), {"success": False})(),
        ):
            result = probe_local_chatgpt_status(account)

        self.assertEqual(result["auth"]["state"], "access_token_invalidated")
        self.assertTrue(result["auth"]["refresh_available"])

    def test_probe_marks_account_deactivated(self):
        account = DummyAccount(token="access-token")

        with mock.patch(
            "platforms.chatgpt.status_probe._probe_backend_me",
            return_value=ProbeHTTPResult(
                status_code=403,
                headers={},
                body_text='{"error":{"code":"account_deactivated","message":"You do not have an account because it has been deleted or deactivated."}}',
                body_json={"error": {"code": "account_deactivated", "message": "You do not have an account because it has been deleted or deactivated."}},
                error_code="account_deactivated",
                message="You do not have an account because it has been deleted or deactivated.",
            ),
        ):
            result = probe_local_chatgpt_status(account)

        self.assertEqual(result["auth"]["state"], "account_deactivated")
        self.assertEqual(result["codex"]["state"], "skipped_auth_invalid")

    def test_probe_extracts_plan_and_quota_state(self):
        account = DummyAccount(token="access-token", user_id="acct-123")

        with mock.patch(
            "platforms.chatgpt.status_probe._probe_backend_me",
            return_value=ProbeHTTPResult(
                status_code=200,
                headers={},
                body_text='{"plan_type":"chatgptplusplan"}',
                body_json={"plan_type": "chatgptplusplan"},
                error_code="",
                message="ok",
            ),
        ):
            with mock.patch(
                "platforms.chatgpt.status_probe._probe_codex_usage",
                return_value=ProbeHTTPResult(
                    status_code=429,
                    headers={},
                    body_text='{"error":{"type":"usage_limit_reached"}}',
                    body_json={"error": {"type": "usage_limit_reached"}},
                    error_code="",
                    message="usage_limit_reached",
                ),
            ):
                result = probe_local_chatgpt_status(account)

        self.assertEqual(result["auth"]["state"], "access_token_valid")
        self.assertEqual(result["subscription"]["plan"], "plus")
        self.assertEqual(result["codex"]["state"], "quota_exhausted")

    def test_probe_recognizes_business_workspace_after_personal_workspace(self):
        account = DummyAccount(token="access-token", user_id="acct-123")
        response = ProbeHTTPResult(200, {}, "", {
            "plan_type": "free",
            "orgs": {"data": [
                {"settings": {"workspace_plan_type": "free"}},
                {"settings": {"workspace_plan_type": "business"}},
            ]},
        }, "", "ok")

        with mock.patch("platforms.chatgpt.status_probe._probe_backend_me", return_value=response), mock.patch(
            "platforms.chatgpt.status_probe._probe_codex_usage", return_value=ProbeHTTPResult(200, {}, "", {}, "", "ok")
        ):
            result = probe_local_chatgpt_status(account)

        self.assertEqual(result["subscription"]["workspace_plan_type"], "business")
        self.assertEqual(result["subscription"]["plan"], "team")

    def test_session_failure_falls_back_to_rt_with_account_client_id(self):
        from platforms.chatgpt.token_refresh import TokenRefreshResult

        account = DummyAccount(token="old", refresh_token="rt", session_token="session", user_id="acct")
        account.client_id = "account-client"
        rejected = ProbeHTTPResult(401, {}, "", {}, "", "unauthorized")
        valid = ProbeHTTPResult(200, {}, "{}", {"plan_type": "free"}, "", "ok")
        with mock.patch("platforms.chatgpt.status_probe._probe_backend_me", side_effect=[rejected, valid]), mock.patch(
            "platforms.chatgpt.status_probe._probe_codex_usage", return_value=valid
        ), mock.patch(
            "platforms.chatgpt.token_refresh.TokenRefreshManager.refresh_by_session_token",
            return_value=TokenRefreshResult(success=False),
        ), mock.patch(
            "platforms.chatgpt.token_refresh.TokenRefreshManager.refresh_by_oauth_token",
            return_value=TokenRefreshResult(success=True, access_token="new", refresh_token="new-rt"),
        ) as oauth:
            result = probe_local_chatgpt_status(account)
        oauth.assert_called_once_with("rt", client_id="account-client")
        self.assertEqual(result["auth"]["state"], "access_token_valid")
        self.assertEqual(account.token, "new")
        self.assertEqual(account.extra["refresh_token"], "new-rt")
        self.assertEqual(len(result["auth"]["refresh_attempts"]), 2)

    def test_missing_at_can_be_recovered_by_rt(self):
        from platforms.chatgpt.token_refresh import TokenRefreshResult

        account = DummyAccount(refresh_token="rt", user_id="acct")
        valid = ProbeHTTPResult(200, {}, "{}", {"plan_type": "free"}, "", "ok")
        with mock.patch("platforms.chatgpt.status_probe._probe_backend_me", return_value=valid), mock.patch(
            "platforms.chatgpt.status_probe._probe_codex_usage", return_value=valid
        ), mock.patch(
            "platforms.chatgpt.token_refresh.TokenRefreshManager.refresh_by_oauth_token",
            return_value=TokenRefreshResult(success=True, access_token="new"),
        ):
            result = probe_local_chatgpt_status(account)
        self.assertEqual(result["auth"]["state"], "access_token_valid")
        self.assertEqual(account.token, "new")


class PlanTypeRecognitionTests(unittest.TestCase):
    def test_normalize_plan_type_prioritizes_business_plans(self):
        cases = [
            ("self_serve_business_prolite", "", "team"),
            ("", "self_serve_business_prolite", "team"),
            (" SELF_SERVE_BUSINESS_PROLITE ", "", "team"),
            ("self_serve_business_xxx", "", "team"),
            ("business", "", "team"),
            ("team", "", "team"),
            ("chatgptbusinessplan", "", "team"),
            ("pro", "", "pro"),
            ("chatgptproplan", "", "pro"),
            ("prolite", "", "pro"),
            ("plus", "", "plus"),
            ("free", "", "free"),
            ("pro", "self_serve_business_prolite", "team"),
            ("chatgptproplan", "self_serve_business_prolite", "team"),
            ("", "", "unknown"),
        ]
        for plan_type, workspace_plan_type, expected in cases:
            with self.subTest(plan_type=plan_type, workspace_plan_type=workspace_plan_type):
                self.assertEqual(
                    _normalize_plan_type(plan_type, workspace_plan_type),
                    expected,
                )

    def test_normalize_plan_type_handles_none_inputs(self):
        cases = [
            (None, None, "unknown"),
            (None, "team", "team"),
            ("plus", None, "plus"),
        ]
        for plan_type, workspace_plan_type, expected in cases:
            with self.subTest(plan_type=plan_type, workspace_plan_type=workspace_plan_type):
                self.assertEqual(
                    _normalize_plan_type(plan_type, workspace_plan_type),
                    expected,
                )

    def test_pick_active_workspace_subscription_recognizes_business_workspace(self):
        payload = {
            "account_ordering": ["personal", "business"],
            "accounts": {
                "personal": {
                    "account": {"plan_type": "pro", "account_id": "personal", "plan_display_name": "Pro"},
                    "entitlement": {"has_active_subscription": True, "subscription_plan": "pro"},
                },
                "business": {
                    "account": {
                        "plan_type": "self_serve_business_prolite",
                        "account_id": "business",
                        "plan_display_name": "Business Premium",
                    },
                    "entitlement": {
                        "has_active_subscription": True,
                        "subscription_plan": "self_serve_business_prolite",
                    },
                },
            },
        }

        workspace = _pick_active_workspace_subscription(payload)

        self.assertEqual(workspace["account_id"], "business")
        self.assertEqual(workspace["plan"], "team")
        self.assertEqual(workspace["plan_display"], "Business Premium")

    def test_probe_prefers_business_workspace_from_backend_me_orgs(self):
        account = DummyAccount(token="access-token", user_id="personal")
        response = ProbeHTTPResult(
            200,
            {},
            "",
            {
                "plan_type": "free",
                "orgs": {
                    "data": [
                        {"settings": {"workspace_plan_type": "free"}},
                        {"settings": {"workspace_plan_type": "self_serve_business_prolite"}},
                    ]
                },
            },
            "",
            "ok",
        )

        with mock.patch(
            "platforms.chatgpt.status_probe._probe_accounts_check",
            side_effect=TimeoutError,
        ), mock.patch(
            "platforms.chatgpt.status_probe._probe_backend_me",
            return_value=response,
        ), mock.patch(
            "platforms.chatgpt.status_probe._probe_codex_usage",
            return_value=ProbeHTTPResult(200, {}, "", {}, "", "ok"),
        ):
            result = probe_local_chatgpt_status(account)

        self.assertEqual(result["subscription"]["plan"], "team")
        self.assertEqual(
            result["subscription"]["workspace_plan_type"],
            "self_serve_business_prolite",
        )

    def test_wham_usage_plan_is_normalized_for_business_prolite(self):
        account = DummyAccount(token="access-token", user_id="acct")
        backend_me = ProbeHTTPResult(200, {}, "", {"plan_type": "free"}, "", "ok")
        codex = ProbeHTTPResult(
            200,
            {},
            "",
            {"plan_type": "self_serve_business_prolite", "account_id": "acct"},
            "",
            "ok",
        )

        with mock.patch(
            "platforms.chatgpt.status_probe._probe_accounts_check",
            side_effect=TimeoutError,
        ), mock.patch(
            "platforms.chatgpt.status_probe._probe_backend_me",
            return_value=backend_me,
        ), mock.patch(
            "platforms.chatgpt.status_probe._probe_codex_usage",
            return_value=codex,
        ):
            result = probe_local_chatgpt_status(account)

        self.assertEqual(result["codex"]["state"], "usable")
        self.assertEqual(result["subscription"]["plan"], "team")
        self.assertEqual(result["subscription"]["source"], "wham_usage")
        self.assertEqual(
            result["subscription"]["workspace_plan_type"],
            "self_serve_business_prolite",
        )


if __name__ == "__main__":
    unittest.main()
