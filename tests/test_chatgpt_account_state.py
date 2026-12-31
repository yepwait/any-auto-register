import unittest

from services.chatgpt_account_state import (
    CLEANUP_STATUS_MAILBOX_LOCKED,
    CLEANUP_STATUS_OPENAI_DELETED,
    CLEANUP_STATUS_RECOVERABLE,
    CLEANUP_STATUS_REVIEW,
    account_cleanup_recommendation,
    account_explicit_deletion_reason,
    account_login_unrecoverable_reason,
    account_plus_status,
    apply_chatgpt_status_policy,
    classify_local_probe_state,
    classify_remote_sync_state,
    is_account_deactivated_message,
    is_workspace_deactivated_message,
)


class DummyAccount:
    def __init__(self, status="registered", *, platform="chatgpt", extra=None):
        self.status = status
        self.platform = platform
        self.extra = dict(extra or {})

    def get_extra(self):
        return dict(self.extra)


EXPIRED_MAILBOX_MESSAGE = "微软邮箱 OAuth 授权已过期，请重新授权"


class ChatGPTAccountStateTests(unittest.TestCase):
    def test_active_team_workspace_wins_over_legacy_team_inactive_check(self):
        account = DummyAccount(extra={
            "chatgpt_team": {"workspace_id": "workspace-1", "status": "active"},
            "plus_check": {"status": "team_inactive", "inactive_workspace_id": "workspace-1"},
        })
        self.assertEqual(account_plus_status(account), "team_active")

    def test_inactive_role_audit_field_does_not_reactivate_workspace(self):
        for role in ("account-owner", "account-admin"):
            account = DummyAccount(extra={
                "plus_check": {
                    "status": "team_inactive",
                    "inactive_workspace_id": "workspace-1",
                    "inactive_role": role,
                },
            })
            self.assertEqual(account_plus_status(account), "team_inactive")

    def test_explicit_deletion_beats_401_and_relogin_in_current_and_historical_probes(self):
        for evidence in ({"state": "account_deactivated"}, {"message": "Deleted or deactivated"}, {"error_code": "account_deleted"}):
            for section in ("auth", "codex"):
                probe = {section: {"http_status": 401, "state": "unauthorized", **evidence}}
                self.assertEqual(classify_local_probe_state(probe), f"{section}_deactivated")
                account = DummyAccount(extra={"chatgpt_local": probe})
                self.assertTrue(account_explicit_deletion_reason(account))
                apply_chatgpt_status_policy(account, local_probe=probe)
                self.assertEqual(account.status, "deleted")
        for status in (401, 403):
            sync = {"remote_state": "relogin_required", "last_probe_status_code": status,
                    "last_probe_message": "account has been deleted or deactivated"}
            self.assertEqual(classify_remote_sync_state(sync), "remote_deactivated")

    def test_latest_success_does_not_hide_a_later_explicit_deletion(self):
        account = DummyAccount(extra={
            "chatgpt_rt_backfill": {"ok": True, "at": "2026-01-02T00:00:00Z"},
            "chatgpt_local": {"checked_at": "2026-01-01T00:00:00Z", "auth": {"error_code": "account_deleted"}},
        })
        self.assertFalse(account_explicit_deletion_reason(account))
        account.extra["chatgpt_local"]["checked_at"] = "2026-01-03T00:00:00Z"
        self.assertTrue(account_explicit_deletion_reason(account))

    def test_workspace_errors_are_never_account_deletions(self):
        for code in ("deactivated_workspace", "team_workspace_inactive", "team_workspace_not_found"):
            self.assertTrue(is_workspace_deactivated_message(code))
            self.assertTrue(is_workspace_deactivated_message("", f"403: {code}"))
            self.assertFalse(is_account_deactivated_message(code, "workspace deleted or deactivated"))
            probe = {"codex": {"state": "workspace_deactivated", "http_status": 403, "error_code": code}}
            account = DummyAccount(extra={"chatgpt_local": probe})
            self.assertFalse(account_explicit_deletion_reason(account))
            self.assertEqual(apply_chatgpt_status_policy(account, local_probe=probe), "")
            self.assertEqual(account.status, "registered")

    def test_plus_status_uses_local_subscription_plan(self):
        self.assertEqual(
            account_plus_status(
                DummyAccount(
                    extra={"chatgpt_local": {"subscription": {"plan": "plus"}}}
                )
            ),
            "plus_active",
        )
        self.assertEqual(
            account_plus_status(
                DummyAccount(
                    extra={
                        "chatgpt_team": {
                            "workspace_id": "w1",
                            "status": "active",
                            "plan": "team",
                        },
                        "chatgpt_local": {"subscription": {"plan": "plus"}},
                    }
                )
            ),
            "team_active",
        )
        self.assertEqual(
            account_plus_status(
                DummyAccount(
                    extra={"chatgpt_local": {"subscription": {"plan": "free"}}}
                )
            ),
            "free",
        )

    def test_newer_local_subscription_beats_stale_plus_check(self):
        account = DummyAccount(
            extra={
                "plus_check": {
                    "status": "free",
                    "checked_at": "2026-12-01T00:00:00+00:00",
                },
                "chatgpt_local": {
                    "subscription": {
                        "plan": "plus",
                        "checked_at": "2026-12-10T00:00:00+00:00",
                    }
                },
            }
        )

        self.assertEqual(account_plus_status(account), "plus_active")

    def test_plus_check_status_participates_in_time_comparison(self):
        stale_check = DummyAccount(
            extra={
                "plus_check": {
                    "status": "plus_active",
                    "checked_at": "2026-12-01T00:00:00+00:00",
                },
                "chatgpt_local": {
                    "subscription": {
                        "plan": "free",
                        "checked_at": "2026-12-10T00:00:00+00:00",
                    }
                },
            }
        )
        self.assertEqual(account_plus_status(stale_check), "free")

        newer_team_check = DummyAccount(
            extra={
                "plus_check": {
                    "status": "team_active",
                    "checked_at": "2026-12-10T00:00:00+00:00",
                },
                "chatgpt_local": {
                    "subscription": {
                        "plan": "plus",
                        "checked_at": "2026-12-01T00:00:00+00:00",
                    }
                },
            }
        )
        self.assertEqual(account_plus_status(newer_team_check), "team_active")

    def test_invalid_check_result_wins_over_local_subscription(self):
        account = DummyAccount(
            extra={
                "plus_check": {
                    "status": "token_invalid",
                    "checked_at": "2026-12-01T00:00:00+00:00",
                },
                "chatgpt_local": {
                    "subscription": {
                        "plan": "plus",
                        "checked_at": "2026-12-10T00:00:00+00:00",
                    }
                },
            }
        )

        self.assertEqual(account_plus_status(account), "token_invalid")

    def test_local_401_marks_invalid(self):
        account = DummyAccount()
        reason = apply_chatgpt_status_policy(
            account,
            local_probe={
                "auth": {
                    "state": "access_token_invalidated",
                    "http_status": 401,
                    "error_code": "token_invalidated",
                    "message": "invalidated",
                }
            },
        )
        self.assertEqual(reason, "auth_401")
        self.assertEqual(account.status, "invalid")

    def test_remote_401_marks_invalid(self):
        self.assertEqual(
            classify_remote_sync_state(
                {
                    "remote_state": "access_token_invalidated",
                    "last_probe_status_code": 401,
                    "last_probe_error_code": "token_invalidated",
                    "last_probe_message": "invalidated",
                }
            ),
            "remote_401",
        )

    def test_remote_relogin_marks_account_invalid_even_when_probe_is_200(self):
        account = DummyAccount(status="registered")

        reason = apply_chatgpt_status_policy(
            account,
            remote_sync={
                "remote_state": "relogin_required",
                "last_probe_status_code": 200,
            },
        )

        self.assertEqual(reason, "remote_relogin_required")
        self.assertEqual(account.status, "invalid")

    def test_payment_and_quota_do_not_mark_invalid(self):
        self.assertEqual(
            classify_local_probe_state(
                {
                    "auth": {"state": "access_token_valid", "http_status": 200},
                    "codex": {"state": "payment_required", "http_status": 403, "message": "payment required"},
                }
            ),
            "",
        )
        self.assertEqual(
            classify_remote_sync_state(
                {
                    "remote_state": "quota_exhausted",
                    "last_probe_status_code": 429,
                    "last_probe_error_code": "",
                    "last_probe_message": "usage limit reached",
                }
            ),
            "",
        )

    def test_local_200_restores_historical_invalid_status(self):
        account = DummyAccount(status="invalid")

        reason = apply_chatgpt_status_policy(
            account,
            local_probe={
                "auth": {"state": "access_token_valid", "http_status": 200},
                "codex": {"state": "usable", "http_status": 200},
            },
        )

        self.assertEqual(reason, "local_valid")
        self.assertEqual(account.status, "registered")

    def test_remote_usable_200_restores_historical_invalid_status(self):
        account = DummyAccount(status="invalid")

        reason = apply_chatgpt_status_policy(
            account,
            remote_sync={"remote_state": "usable", "last_probe_status_code": 200},
        )

        self.assertEqual(reason, "remote_valid")
        self.assertEqual(account.status, "registered")

    def test_inconclusive_probe_keeps_historical_invalid_status(self):
        account = DummyAccount(status="invalid")

        reason = apply_chatgpt_status_policy(
            account,
            local_probe={"auth": {"state": "probe_failed", "http_status": 0}},
        )

        self.assertEqual(reason, "")
        self.assertEqual(account.status, "invalid")

    def test_deactivated_message_marks_invalid(self):
        self.assertEqual(
            classify_local_probe_state(
                {
                    "auth": {
                        "state": "banned_like",
                        "http_status": 403,
                        "error_code": "account_deactivated",
                        "message": "You do not have an account because it has been deleted or deactivated.",
                    }
                }
            ),
            "auth_deactivated",
        )

    def test_is_account_deactivated_message_matches_openai_wording(self):
        self.assertTrue(
            is_account_deactivated_message(
                "",
                "403 - You do not have an account because it has been deleted or deactivated."
                " If you believe this was an error, please contact us through our help center.",
            )
        )
        self.assertTrue(is_account_deactivated_message("account_deleted", ""))
        self.assertFalse(is_account_deactivated_message("token_invalidated", "invalidated"))
        self.assertFalse(is_account_deactivated_message("", "密码错误"))
        self.assertFalse(is_account_deactivated_message("", "403 Forbidden"))

    def test_local_deactivated_message_marks_deleted(self):
        account = DummyAccount(status="registered")

        reason = apply_chatgpt_status_policy(
            account,
            local_probe={
                "auth": {
                    "state": "banned_like",
                    "http_status": 403,
                    "error_code": "account_deactivated",
                    "message": (
                        "403 - You do not have an account because it has been deleted or "
                        "deactivated. If you believe this was an error, please contact us "
                        "through our help center."
                    ),
                }
            },
        )

        self.assertEqual(reason, "auth_deactivated")
        self.assertEqual(account.status, "deleted")

    def test_remote_deactivated_message_marks_deleted(self):
        account = DummyAccount(status="registered")

        reason = apply_chatgpt_status_policy(
            account,
            remote_sync={
                "remote_state": "account_deactivated",
                "last_probe_status_code": 403,
                "last_probe_error_code": "",
                "last_probe_message": (
                    "You do not have an account because it has been deleted or deactivated."
                ),
            },
        )

        self.assertEqual(reason, "remote_deactivated")
        self.assertEqual(account.status, "deleted")

    def test_plain_403_stays_invalid_not_deleted(self):
        account = DummyAccount(status="registered")

        reason = apply_chatgpt_status_policy(
            account,
            local_probe={
                "auth": {
                    "state": "banned_like",
                    "http_status": 403,
                    "error_code": "",
                    "message": "Forbidden",
                }
            },
        )

        self.assertEqual(reason, "auth_403")
        self.assertEqual(account.status, "invalid")

    def test_local_200_restores_historical_deleted_status(self):
        account = DummyAccount(status="deleted")

        reason = apply_chatgpt_status_policy(
            account,
            local_probe={
                "auth": {"state": "access_token_valid", "http_status": 200},
                "codex": {"state": "usable", "http_status": 200},
            },
        )

        self.assertEqual(reason, "local_valid")
        self.assertEqual(account.status, "registered")

    def test_expired_mailbox_without_totp_is_unrecoverable(self):
        account = DummyAccount(
            extra={
                "chatgpt_login": {
                    "ok": False,
                    "message": EXPIRED_MAILBOX_MESSAGE,
                    "at": "2026-12-10T05:16:03+00:00",
                }
            }
        )

        self.assertEqual(
            account_login_unrecoverable_reason(account),
            "邮箱授权失效，且账号没有 2FA 可用于重新登录",
        )

    def test_expired_mailbox_with_totp_stays_recoverable(self):
        account = DummyAccount(
            extra={
                "totp_secret": "JBSWY3DPEHPK3PXP",
                "chatgpt_login": {
                    "ok": False,
                    "message": EXPIRED_MAILBOX_MESSAGE,
                    "at": "2026-12-10T05:16:03+00:00",
                },
            }
        )

        self.assertEqual(account_login_unrecoverable_reason(account), "")

    def test_transient_errors_are_not_marked_unrecoverable(self):
        for message in (
            "登录失败: 401 invalid_username_or_password",
            "authorize/continue 失败(screen_hint=signup): HTTP 409 invalid_state",
            "warmup 失败：4 次重试均未拿到 oai-did cookie",
            "获取当前邮件 ID 失败: IMAP timeout",
            "收件通道不可用: connection reset",
        ):
            with self.subTest(message=message):
                account = DummyAccount(
                    extra={
                        "chatgpt_login": {
                            "ok": False,
                            "message": message,
                            "at": "2026-12-10T05:16:03+00:00",
                        }
                    }
                )
                self.assertEqual(account_login_unrecoverable_reason(account), "")

    def test_expired_mailbox_attempt_from_backfill_is_unrecoverable(self):
        account = DummyAccount(
            extra={
                "chatgpt_rt_backfill": {
                    "ok": False,
                    "message": "补 RT 失败（协议重登：微软邮箱 OAuth 授权已过期，请重新授权）",
                    "attempts": [
                        {"strategy": "session", "ok": False, "message": "未拿到 refresh_token"},
                        {
                            "strategy": "login",
                            "ok": False,
                            "message": EXPIRED_MAILBOX_MESSAGE,
                        },
                    ],
                    "at": "2026-12-10T05:16:03+00:00",
                }
            }
        )

        self.assertTrue(account_login_unrecoverable_reason(account))

    def test_older_failure_is_ignored_after_a_newer_success(self):
        account = DummyAccount(
            extra={
                "chatgpt_login": {
                    "ok": False,
                    "message": EXPIRED_MAILBOX_MESSAGE,
                    "at": "2026-12-10T05:00:00+00:00",
                },
                "chatgpt_rt_backfill": {
                    "ok": True,
                    "message": "补 RT 成功（复用会话）",
                    "at": "2026-12-10T06:00:00+00:00",
                },
            }
        )

        self.assertEqual(account_login_unrecoverable_reason(account), "")

    def test_newer_failure_wins_over_older_success(self):
        account = DummyAccount(
            extra={
                "chatgpt_rt_backfill": {
                    "ok": True,
                    "message": "补 RT 成功（复用会话）",
                    "at": "2026-12-10T05:00:00+00:00",
                },
                "chatgpt_login": {
                    "ok": False,
                    "message": EXPIRED_MAILBOX_MESSAGE,
                    "at": "2026-12-10T06:00:00+00:00",
                },
            }
        )

        self.assertTrue(account_login_unrecoverable_reason(account))

    def test_explicit_deleted_login_evidence_beats_generic_401_probe(self):
        account = DummyAccount(
            extra={
                "chatgpt_login": {
                    "ok": False,
                    "message": (
                        "账号已被删除或停用（OTP 验证失败: 403 - "
                        "You do not have an account because it has been deleted or deactivated.）"
                    ),
                    "at": "2026-12-10T06:35:51+00:00",
                }
            }
        )

        reason = apply_chatgpt_status_policy(
            account,
            local_probe={
                "auth": {
                    "state": "unauthorized",
                    "http_status": 401,
                    "error_code": "token_revoked",
                }
            },
        )

        self.assertEqual(reason, "login_deactivated")
        self.assertEqual(account.status, "deleted")

    def test_cleanup_recommendation_requires_explicit_delete_evidence(self):
        cases = (
            (
                {
                    "chatgpt_login": {
                        "ok": False,
                        "message": EXPIRED_MAILBOX_MESSAGE,
                        "at": "2026-12-10T05:16:03+00:00",
                    }
                },
                CLEANUP_STATUS_MAILBOX_LOCKED,
            ),
            (
                {
                    "totp_secret": "JBSWY3DPEHPK3PXP",
                    "chatgpt_login": {
                        "ok": False,
                        "message": EXPIRED_MAILBOX_MESSAGE,
                        "at": "2026-12-10T05:16:03+00:00",
                    },
                },
                CLEANUP_STATUS_RECOVERABLE,
            ),
            (
                {
                    "chatgpt_login": {
                        "ok": False,
                        "message": "登录失败: 401 invalid_username_or_password",
                        "at": "2026-12-10T05:16:03+00:00",
                    }
                },
                CLEANUP_STATUS_REVIEW,
            ),
            (
                {
                    "totp_secret": "JBSWY3DPEHPK3PXP",
                    "chatgpt_login": {
                        "ok": False,
                        "message": "403 deleted or deactivated",
                        "at": "2026-12-10T05:16:03+00:00",
                    },
                },
                CLEANUP_STATUS_OPENAI_DELETED,
            ),
        )

        for extra, expected in cases:
            with self.subTest(expected=expected, extra=extra):
                self.assertEqual(account_cleanup_recommendation(DummyAccount(extra=extra))[0], expected)

    def test_marked_deleted_is_not_downgraded_by_a_later_generic_401(self):
        account = DummyAccount(
            status="deleted",
            extra={
                "chatgpt_unrecoverable": {
                    "reason": EXPIRED_MAILBOX_MESSAGE,
                    "marked_at": "2026-12-10T05:16:03+00:00",
                }
            },
        )

        reason = apply_chatgpt_status_policy(
            account,
            local_probe={
                "auth": {
                    "state": "access_token_invalidated",
                    "http_status": 401,
                }
            },
        )

        self.assertEqual(reason, "auth_401")
        self.assertEqual(account.status, "deleted")


if __name__ == "__main__":
    unittest.main()
