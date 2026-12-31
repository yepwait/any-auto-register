import unittest
from unittest import mock

from services import ccfingerprint_check as ccfp


class DummyAccount:
    def __init__(self, extra=None, token=""):
        self.extra = dict(extra or {})
        self.token = token
        self.updated_at = None

    def get_extra(self):
        return dict(self.extra)

    def set_extra(self, value):
        self.extra = dict(value)


def _result(**overrides):
    data = {
        "account_id": 1,
        "email": "demo@example.com",
        "verdict": "untrustworthy",
        "label": "降智",
        "score": 20.0,
        "answered": 12,
        "tasks": 12,
        "level": "quick",
        "model": "gpt-5.5",
        "seed": 42,
        "suggested_mark": "degraded",
        "mark_note": "ccfingerprint 判定降智",
        "checked_at": "2026-12-10T00:00:00+00:00",
    }
    data.update(overrides)
    return ccfp.CcfpCheckResult(**data)


class CcfpMarkPolicyTests(unittest.TestCase):
    def test_degraded_keeps_rate_limited_as_both(self):
        account = DummyAccount(
            {
                "chatgpt_quality_mark": {
                    "status": "rate_limited",
                    "source": "manual",
                }
            }
        )

        status = ccfp.apply_result_to_account(account, _result())

        self.assertEqual(status, "both")
        self.assertEqual(account.extra["chatgpt_quality_mark"]["status"], "both")
        self.assertEqual(account.extra["chatgpt_quality_mark"]["source"], "ccfingerprint")
        self.assertEqual(account.extra["ccfingerprint"]["score"], 20.0)

    def test_normal_does_not_overwrite_manual_degraded(self):
        account = DummyAccount(
            {
                "chatgpt_quality_mark": {
                    "status": "degraded",
                    "source": "manual",
                }
            }
        )

        status = ccfp.apply_result_to_account(
            account,
            _result(verdict="trustworthy", score=100.0, suggested_mark="normal", mark_note="正常"),
        )

        self.assertEqual(status, "")
        self.assertEqual(account.extra["chatgpt_quality_mark"]["status"], "degraded")
        self.assertEqual(account.extra["ccfingerprint"]["verdict"], "trustworthy")

    def test_error_result_does_not_touch_existing_mark(self):
        account = DummyAccount(
            {
                "chatgpt_quality_mark": {
                    "status": "degraded",
                    "source": "manual",
                }
            }
        )

        status = ccfp.apply_result_to_account(
            account,
            _result(status="error", error="缺少凭据", suggested_mark="", mark_note=""),
        )

        self.assertEqual(status, "")
        self.assertEqual(account.extra["chatgpt_quality_mark"]["status"], "degraded")
        self.assertEqual(account.extra["ccfingerprint"]["error"], "缺少凭据")

    def test_rate_limited_result_writes_rate_limited_mark(self):
        account = DummyAccount()

        status = ccfp.apply_result_to_account(
            account,
            _result(
                status="rate_limited",
                verdict="",
                score=None,
                answered=0,
                suggested_mark="rate_limited",
                mark_note="ccfingerprint 检测遇到 Codex 限流",
            ),
        )

        self.assertEqual(status, "rate_limited")
        self.assertEqual(account.extra["chatgpt_quality_mark"]["status"], "rate_limited")
        self.assertEqual(account.extra["ccfingerprint"]["status"], "rate_limited")

    def test_rate_limited_merges_existing_degraded_as_both(self):
        account = DummyAccount(
            {
                "chatgpt_quality_mark": {
                    "status": "degraded",
                    "source": "manual",
                }
            }
        )

        status = ccfp.apply_result_to_account(
            account,
            _result(
                status="rate_limited",
                verdict="",
                score=None,
                answered=0,
                suggested_mark="rate_limited",
                mark_note="ccfingerprint 检测遇到 Codex 限流",
            ),
        )

        self.assertEqual(status, "both")
        self.assertEqual(account.extra["chatgpt_quality_mark"]["status"], "both")


class CcfpRateLimitDetectionTests(unittest.TestCase):
    def test_http_429_is_rate_limited(self):
        response = mock.Mock(status_code=429, text="slow down")

        with mock.patch.object(ccfp.cffi_requests, "post", return_value=response):
            with self.assertRaises(ccfp.CcfpRateLimitError):
                ccfp.call_codex_sheet(
                    prompt="sheet",
                    access_token="access-token",
                    account_id="acct_123",
                    model="gpt-5.5",
                    proxy=None,
                )

    def test_overloaded_http_503_is_rate_limited(self):
        response = mock.Mock(
            status_code=503,
            text="Our servers are currently overloaded. Please try again later.",
        )

        with mock.patch.object(ccfp.cffi_requests, "post", return_value=response):
            with self.assertRaises(ccfp.CcfpRateLimitError):
                ccfp.call_codex_sheet(
                    prompt="sheet",
                    access_token="access-token",
                    account_id="acct_123",
                    model="gpt-5.5",
                    proxy=None,
                )

    def test_plain_http_500_is_not_rate_limited(self):
        response = mock.Mock(status_code=500, text="internal error")

        with mock.patch.object(ccfp.cffi_requests, "post", return_value=response):
            with self.assertRaises(ccfp.CcfpError) as caught:
                ccfp.call_codex_sheet(
                    prompt="sheet",
                    access_token="access-token",
                    account_id="acct_123",
                    model="gpt-5.5",
                    proxy=None,
                )

        self.assertNotIsInstance(caught.exception, ccfp.CcfpRateLimitError)


class CcfpCheckTests(unittest.TestCase):
    def _check(self, verdict, answered=12):
        with mock.patch.object(
            ccfp,
            "call_codex_sheet",
            return_value={"text": "reply", "usage": {"output_tokens": 100}},
        ), mock.patch.object(
            ccfp,
            "grade_reply",
            return_value={
                "verdict": verdict,
                "label": verdict,
                "score": 100 if verdict == "trustworthy" else 20,
                "answered": answered,
                "tasks": 12,
                "flags": [],
            },
        ):
            return ccfp.check_account(
                account_id=1,
                email="demo@example.com",
                user_id="acct_123",
                token="access-token",
                extra={"access_token": "access-token"},
                proxy=None,
                model="gpt-5.5",
                level="quick",
                seed=42,
                sheet_text="sheet",
                task_count=12,
            )

    def test_confirmed_downgrade_marks_degraded(self):
        result = self._check("untrustworthy")

        self.assertEqual(result.status, "checked")
        self.assertEqual(result.suggested_mark, "degraded")
        self.assertEqual(result.answered, 12)

    def test_trustworthy_marks_normal(self):
        result = self._check("trustworthy")

        self.assertEqual(result.status, "checked")
        self.assertEqual(result.suggested_mark, "normal")

    def test_incomplete_reply_is_not_marked(self):
        result = self._check("untrustworthy", answered=1)

        self.assertEqual(result.status, "error")
        self.assertIn("回复不完整", result.error)
        self.assertEqual(result.suggested_mark, "")

    def test_missing_credentials_returns_error(self):
        result = ccfp.check_account(
            account_id=1,
            email="demo@example.com",
            user_id="",
            token="",
            extra={},
            proxy=None,
            model="gpt-5.5",
            level="quick",
            seed=42,
            sheet_text="sheet",
            task_count=12,
        )

        self.assertEqual(result.status, "error")
        self.assertIn("缺少 access_token", result.error)

    def test_rate_limited_call_returns_rate_limited_result(self):
        with mock.patch.object(
            ccfp,
            "call_codex_sheet",
            side_effect=ccfp.CcfpRateLimitError(
                "Codex 限流 HTTP 503: Our servers are currently overloaded"
            ),
        ):
            result = ccfp.check_account(
                account_id=1,
                email="demo@example.com",
                user_id="acct_123",
                token="access-token",
                extra={"access_token": "access-token"},
                proxy=None,
                model="gpt-5.5",
                level="quick",
                seed=42,
                sheet_text="sheet",
                task_count=12,
            )

        self.assertEqual(result.status, "rate_limited")
        self.assertEqual(result.suggested_mark, "rate_limited")
        self.assertIn("overloaded", result.error)


if __name__ == "__main__":
    unittest.main()
