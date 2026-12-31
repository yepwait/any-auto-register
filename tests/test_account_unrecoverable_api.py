"""账号页“标记不可恢复”接口：只处理邮箱授权过期且没有 TOTP 的号。"""

import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, delete, select

from core.db import AccountModel, engine


EXPIRED_MAILBOX_MESSAGE = "微软邮箱 OAuth 授权已过期，请重新授权"


class AccountUnrecoverableApiTests(unittest.TestCase):
    def setUp(self):
        from api.accounts import router

        with Session(engine) as session:
            session.exec(delete(AccountModel))
            session.commit()

        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)

    def tearDown(self):
        with Session(engine) as session:
            session.exec(delete(AccountModel))
            session.commit()

    def _add(self, email, *, extra=None, status="registered"):
        with Session(engine) as session:
            row = AccountModel(
                platform="chatgpt",
                email=email,
                password="pw",
                status=status,
            )
            row.set_extra(dict(extra or {}))
            session.add(row)
            session.commit()
            session.refresh(row)
            return row.id

    def _row(self, account_id):
        with Session(engine) as session:
            return session.get(AccountModel, account_id)

    def _ids(self):
        with Session(engine) as session:
            return [row.id for row in session.exec(select(AccountModel)).all()]

    def _expired_extra(self, at="2026-12-10T05:16:03+00:00"):
        return {
            "chatgpt_login": {
                "ok": False,
                "message": EXPIRED_MAILBOX_MESSAGE,
                "at": at,
            }
        }

    def test_dry_run_only_returns_expired_accounts_without_totp(self):
        expired_id = self._add("expired@example.invalid", extra=self._expired_extra())
        bound_id = self._add(
            "bound@example.invalid",
            extra={
                "totp_secret": "JBSWY3DPEHPK3PXP",
                **self._expired_extra(),
            },
        )
        transient_id = self._add(
            "transient@example.invalid",
            extra={
                "chatgpt_login": {
                    "ok": False,
                    "message": "authorize/continue 失败: HTTP 409 invalid_state",
                    "at": "2026-12-10T05:16:03+00:00",
                }
            },
        )

        response = self.client.post(
            "/accounts/mark-unrecoverable-deleted",
            json={"account_ids": [expired_id, bound_id, transient_id], "dry_run": True},
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["dry_run"])
        self.assertEqual(body["matched"], 1)
        self.assertEqual([item["id"] for item in body["items"]], [expired_id])
        self.assertEqual(
            {row_id: self._row(row_id).status for row_id in self._ids()},
            {
                expired_id: "registered",
                bound_id: "registered",
                transient_id: "registered",
            },
        )

    def test_apply_marks_deleted_and_records_the_reason(self):
        expired_id = self._add("expired@example.invalid", extra=self._expired_extra())
        kept_id = self._add(
            "kept@example.invalid",
            extra={
                "totp_secret": "JBSWY3DPEHPK3PXP",
                **self._expired_extra(),
            },
        )

        response = self.client.post(
            "/accounts/mark-unrecoverable-deleted",
            json={"account_ids": [expired_id, kept_id], "dry_run": False},
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["marked"], 1)

        expired = self._row(expired_id)
        kept = self._row(kept_id)
        self.assertEqual(expired.status, "deleted")
        self.assertEqual(
            expired.get_extra()["chatgpt_unrecoverable"]["reason"],
            "邮箱授权失效，且账号没有 2FA 可用于重新登录",
        )
        self.assertIn("marked_at", expired.get_extra()["chatgpt_unrecoverable"])
        self.assertEqual(kept.status, "registered")
        self.assertNotIn("chatgpt_unrecoverable", kept.get_extra())

    def test_already_deleted_account_is_counted_without_being_rewritten(self):
        account_id = self._add(
            "deleted@example.invalid",
            extra={**self._expired_extra(), "keep": "unchanged"},
            status="deleted",
        )

        response = self.client.post(
            "/accounts/mark-unrecoverable-deleted",
            json={"account_ids": [account_id], "dry_run": False},
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["matched"], 0)
        self.assertEqual(body["already_deleted"], 1)
        self.assertEqual(self._row(account_id).get_extra()["keep"], "unchanged")

    def test_all_filtered_applies_the_same_conditions(self):
        expired_id = self._add("expired@example.invalid", extra=self._expired_extra())
        self._add(
            "bound@example.invalid",
            extra={
                "totp_secret": "JBSWY3DPEHPK3PXP",
                **self._expired_extra(),
            },
        )

        response = self.client.post(
            "/accounts/mark-unrecoverable-deleted",
            json={"all_filtered": True, "status": "registered", "dry_run": False},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["marked"], 1)
        self.assertEqual(self._row(expired_id).status, "deleted")

    def test_explicit_openai_deletion_is_markable_even_with_totp(self):
        account_id = self._add(
            "deactivated@example.invalid",
            extra={
                "totp_secret": "JBSWY3DPEHPK3PXP",
                "chatgpt_login": {
                    "ok": False,
                    "message": "403 You do not have an account because it has been deleted or deactivated.",
                    "at": "2026-12-10T06:35:51+00:00",
                },
            },
        )

        response = self.client.post(
            "/accounts/mark-unrecoverable-deleted",
            json={"account_ids": [account_id], "dry_run": False},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["marked"], 1)
        account = self._row(account_id)
        self.assertEqual(account.status, "deleted")
        self.assertEqual(
            account.get_extra()["chatgpt_unrecoverable"]["reason"],
            "OpenAI 明确返回账号已删除/停用",
        )

    def test_delete_unrecoverable_only_removes_accounts_with_explicit_evidence(self):
        expired_id = self._add("expired@example.invalid", extra=self._expired_extra())
        deactivated_id = self._add(
            "deactivated@example.invalid",
            extra={
                "chatgpt_login": {
                    "ok": False,
                    "message": "403 deleted or deactivated",
                    "at": "2026-12-10T06:35:51+00:00",
                },
            },
        )
        recoverable_id = self._add(
            "recoverable@example.invalid",
            extra={
                "totp_secret": "JBSWY3DPEHPK3PXP",
                **self._expired_extra(),
            },
        )

        preview = self.client.post(
            "/accounts/delete-unrecoverable",
            json={"account_ids": [expired_id, deactivated_id, recoverable_id], "dry_run": True},
        )

        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["matched"], 2)
        self.assertEqual(
            {item["id"] for item in preview.json()["items"]},
            {expired_id, deactivated_id},
        )

        applied = self.client.post(
            "/accounts/delete-unrecoverable",
            json={"account_ids": [expired_id, deactivated_id, recoverable_id], "dry_run": False},
        )

        self.assertEqual(applied.status_code, 200)
        self.assertEqual(applied.json()["deleted"], 2)
        self.assertEqual(self._ids(), [recoverable_id])

    def test_list_exposes_cleanup_advice_and_filter(self):
        expired_id = self._add("expired@example.invalid", extra=self._expired_extra())
        self._add(
            "recoverable@example.invalid",
            extra={
                "totp_secret": "JBSWY3DPEHPK3PXP",
                **self._expired_extra(),
            },
        )

        response = self.client.get(
            "/accounts",
            params={"platform": "chatgpt", "cleanup_status": "deletable"},
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["items"][0]["id"], expired_id)
        self.assertEqual(body["items"][0]["cleanup_status"], "mailbox_locked")
        self.assertTrue(body["items"][0]["cleanup_deletable"])


if __name__ == "__main__":
    unittest.main()
