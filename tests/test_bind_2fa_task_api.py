"""批量绑 2FA 任务：选号规则、任务接口，以及密钥落库/上日志这条链。"""

import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, delete, select

from core.db import AccountModel, engine
from core.task_runtime import RegisterTaskStore
from platforms.chatgpt.protocol.two_factor import TwoFactorBindResult
from services.chatgpt_two_factor import select_two_factor_targets


def _account(email, *, extra=None, status="registered", platform="chatgpt"):
    model = AccountModel(platform=platform, email=email, password="pw", status=status)
    model.set_extra(extra or {})
    return model


class TwoFactorTargetSelectionTests(unittest.TestCase):
    def setUp(self):
        with Session(engine) as session:
            session.exec(delete(AccountModel))
            session.add_all(
                [
                    _account("no-2fa-1@example.com"),
                    _account("no-2fa-2@example.com", status="trial"),
                    _account("has-2fa@example.com", extra={"totp_secret": "SECRET"}),
                    _account("other-platform@example.com", platform="cursor"),
                ]
            )
            session.commit()

    def test_all_filtered_keeps_only_accounts_without_a_secret(self):
        with Session(engine) as session:
            accounts, missing = select_two_factor_targets(session, all_filtered=True)

        self.assertEqual(
            sorted(row.email for row in accounts),
            ["no-2fa-1@example.com", "no-2fa-2@example.com"],
        )
        self.assertEqual(missing, [])

    def test_status_and_email_filters_are_applied(self):
        with Session(engine) as session:
            accounts, _ = select_two_factor_targets(session, all_filtered=True, status="trial")
            self.assertEqual([row.email for row in accounts], ["no-2fa-2@example.com"])

            accounts, _ = select_two_factor_targets(session, all_filtered=True, email="no-2fa-1")
            self.assertEqual([row.email for row in accounts], ["no-2fa-1@example.com"])

    def test_only_missing_2fa_off_includes_accounts_that_already_have_one(self):
        with Session(engine) as session:
            accounts, _ = select_two_factor_targets(
                session, all_filtered=True, only_missing_2fa=False
            )

        self.assertIn("has-2fa@example.com", [row.email for row in accounts])

    def test_explicit_ids_report_missing_rows(self):
        with Session(engine) as session:
            existing = session.exec(
                select(AccountModel).where(AccountModel.email == "no-2fa-1@example.com")
            ).first()
            accounts, missing = select_two_factor_targets(
                session, account_ids=[existing.id, 999999]
            )

        self.assertEqual([row.email for row in accounts], ["no-2fa-1@example.com"])
        self.assertEqual(missing, [999999])

    def test_no_scope_is_rejected(self):
        with Session(engine) as session:
            with self.assertRaises(ValueError):
                select_two_factor_targets(session)

    def test_replacement_requires_explicit_ids_without_scope_filters(self):
        with Session(engine) as session:
            has_secret = session.exec(
                select(AccountModel).where(
                    AccountModel.email == "has-2fa@example.com"
                )
            ).first()

            with self.assertRaisesRegex(ValueError, "显式选择"):
                select_two_factor_targets(
                    session,
                    replace_existing=True,
                )
            with self.assertRaisesRegex(ValueError, "不能混用"):
                select_two_factor_targets(
                    session,
                    account_ids=[has_secret.id],
                    all_filtered=True,
                    replace_existing=True,
                )
            with self.assertRaisesRegex(ValueError, "不能混用"):
                select_two_factor_targets(
                    session,
                    account_ids=[has_secret.id],
                    email="has-2fa",
                    replace_existing=True,
                )

    def test_replacement_rejects_accounts_without_an_old_secret(self):
        with Session(engine) as session:
            without_secret = session.exec(
                select(AccountModel).where(
                    AccountModel.email == "no-2fa-1@example.com"
                )
            ).first()

            with self.assertRaisesRegex(ValueError, "没有旧 TOTP"):
                select_two_factor_targets(
                    session,
                    account_ids=[without_secret.id],
                    replace_existing=True,
                )

    def test_replacement_accepts_explicit_accounts_with_old_secrets(self):
        with Session(engine) as session:
            has_secret = session.exec(
                select(AccountModel).where(
                    AccountModel.email == "has-2fa@example.com"
                )
            ).first()

            accounts, missing = select_two_factor_targets(
                session,
                account_ids=[has_secret.id],
                replace_existing=True,
            )

        self.assertEqual([row.id for row in accounts], [has_secret.id])
        self.assertEqual(missing, [])


class Bind2faTaskEndpointTests(unittest.TestCase):
    def setUp(self):
        from api.tasks import router

        self.enterContext(mock.patch("api.tasks._task_store", RegisterTaskStore()))
        with Session(engine) as session:
            session.exec(delete(AccountModel))
            session.add_all(
                [
                    _account("no-2fa-1@example.com"),
                    _account("has-2fa@example.com", extra={"totp_secret": "SECRET"}),
                ]
            )
            session.commit()

        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)

    def _account_row(self, email="no-2fa-1@example.com"):
        with Session(engine) as session:
            return session.exec(
                select(AccountModel).where(AccountModel.email == email)
            ).first()

    def test_creates_task_for_accounts_without_a_secret(self):
        with mock.patch("api.tasks._run_bind_2fa") as runner:
            response = self.client.post("/tasks/bind-2fa", json={"all_filtered": True})

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total"], 1)
        self.assertTrue(body["task_id"].startswith("bind_2fa_"))
        runner.assert_called_once()
        _task_id, account_ids, req = runner.call_args.args
        self.assertEqual(len(account_ids), 1)
        self.assertTrue(req.only_missing_2fa)

    def test_rejects_when_every_account_already_has_a_secret(self):
        with mock.patch("api.tasks._run_bind_2fa") as runner:
            response = self.client.post(
                "/tasks/bind-2fa", json={"all_filtered": True, "email": "has-2fa"}
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("已经有 2FA 密钥", response.json()["detail"])
        runner.assert_not_called()

    def test_missing_account_ids_say_so_instead_of_blaming_the_secret(self):
        response = self.client.post("/tasks/bind-2fa", json={"account_ids": [999999]})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "所选账号不存在")

    def test_rejects_request_without_scope(self):
        response = self.client.post("/tasks/bind-2fa", json={})

        self.assertEqual(response.status_code, 400)
        self.assertIn("all_filtered", response.json()["detail"])

    def test_replacement_endpoint_rejects_empty_scope_and_list_filters(self):
        has_secret_id = self._account_row("has-2fa@example.com").id
        cases = [
            {"replace_existing": True},
            {
                "replace_existing": True,
                "account_ids": [has_secret_id],
                "all_filtered": True,
            },
            {
                "replace_existing": True,
                "account_ids": [has_secret_id],
                "status": "registered",
            },
        ]

        with mock.patch("api.tasks._run_bind_2fa") as runner:
            for body in cases:
                with self.subTest(body=body):
                    response = self.client.post(
                        "/tasks/bind-2fa",
                        json=body,
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("换绑 2FA", response.json()["detail"])

        runner.assert_not_called()

    def test_replacement_endpoint_rejects_accounts_without_old_secret(self):
        account_id = self._account_row().id

        response = self.client.post(
            "/tasks/bind-2fa",
            json={
                "replace_existing": True,
                "account_ids": [account_id],
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("没有旧 TOTP", response.json()["detail"])

    def test_replacement_endpoint_accepts_explicit_existing_account(self):
        account_id = self._account_row("has-2fa@example.com").id

        with mock.patch("api.tasks._run_bind_2fa") as runner:
            response = self.client.post(
                "/tasks/bind-2fa",
                json={
                    "replace_existing": True,
                    "account_ids": [account_id],
                },
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total"], 1)
        self.assertTrue(body["task_id"].startswith("rotate_2fa_"))
        _task_id, account_ids, req = runner.call_args.args
        self.assertEqual(account_ids, [account_id])
        self.assertTrue(req.replace_existing)

    def test_runner_persists_the_secret_without_exposing_it_in_task_logs(self):
        """TestClient 会在响应后同步跑后台任务，正好把整条链路串起来。"""
        result = TwoFactorBindResult(ok=True, secret="JBSWY3DPEHPK3PXP", factor_id="f1")

        with mock.patch(
            "services.chatgpt_two_factor.bind_account_two_factor", return_value=result
        ) as engine_call:
            response = self.client.post(
                "/tasks/bind-2fa", json={"all_filtered": True, "delay_seconds": 0}
            )
            task_id = response.json()["task_id"]
            snapshot = self.client.get(f"/tasks/{task_id}").json()

        engine_call.assert_called_once()
        self.assertEqual(engine_call.call_args.kwargs["email"], "no-2fa-1@example.com")
        self.assertEqual(snapshot["status"], "done")
        self.assertEqual(snapshot["success"], 1)
        self.assertFalse(any(result.secret in line for line in snapshot["logs"]))
        self.assertTrue(any("可在账号详情查看" in line for line in snapshot["logs"]))

        extra = self._account_row().get_extra()
        self.assertEqual(extra["totp_secret"], result.secret)
        self.assertTrue(extra["chatgpt_2fa"]["bound"])

    def test_runner_hands_its_stop_switch_to_the_engine(self):
        """会话失效时要重登收验证码，那几分钟归邮箱管，拿不到 control 就停不下来。"""
        result = TwoFactorBindResult(error_message="x")

        with mock.patch(
            "services.chatgpt_two_factor.bind_account_two_factor", return_value=result
        ) as engine_call:
            self.client.post("/tasks/bind-2fa", json={"all_filtered": True, "delay_seconds": 0})

        kwargs = engine_call.call_args.kwargs
        self.assertIsNotNone(kwargs["task_control"])
        self.assertTrue(hasattr(kwargs["task_control"], "checkpoint"))
        self.assertIsNotNone(kwargs["attempt_id"])

    def test_replacement_runner_uses_rotation_mode_and_marks_task_as_rotation(self):
        account_id = self._account_row("has-2fa@example.com").id
        result = TwoFactorBindResult(ok=True, secret="JBSWY3DPEHPK3PXP")

        with mock.patch(
            "services.chatgpt_two_factor.bind_account_two_factor",
            return_value=result,
        ) as engine_call, mock.patch("api.tasks._save_task_log") as save_task_log:
            response = self.client.post(
                "/tasks/bind-2fa",
                json={
                    "replace_existing": True,
                    "account_ids": [account_id],
                    "delay_seconds": 0,
                },
            )
            snapshot = self.client.get(
                f"/tasks/{response.json()['task_id']}"
            ).json()

        self.assertEqual(snapshot["status"], "done")
        self.assertEqual(snapshot["success"], 1)
        self.assertTrue(snapshot["meta"]["replace_existing"])
        self.assertTrue(any("待换绑 2FA" in line for line in snapshot["logs"]))
        self.assertTrue(any("2FA 换绑成功" in line for line in snapshot["logs"]))
        self.assertFalse(any(result.secret in line for line in snapshot["logs"]))
        self.assertTrue(engine_call.call_args.kwargs["replace_existing"])
        self.assertEqual(
            save_task_log.call_args.kwargs["detail"],
            {"action": "rotate_2fa"},
        )

        extra = self._account_row("has-2fa@example.com").get_extra()
        self.assertEqual(extra["totp_secret"], result.secret)
        self.assertEqual(
            extra["two_factor_rotation"]["status"],
            "completed",
        )

    def test_already_bound_counts_as_skipped_rather_than_failed(self):
        result = TwoFactorBindResult(already_bound=True, secret="OLD-SECRET")

        with mock.patch(
            "services.chatgpt_two_factor.bind_account_two_factor", return_value=result
        ):
            response = self.client.post(
                "/tasks/bind-2fa",
                json={"account_ids": [self._account_row().id], "only_missing_2fa": False},
            )
            snapshot = self.client.get(f"/tasks/{response.json()['task_id']}").json()

        self.assertEqual(snapshot["status"], "done")
        self.assertEqual(snapshot["success"], 0)
        self.assertEqual(snapshot["errors"], [])
        self.assertTrue(any("[SKIP]" in line for line in snapshot["logs"]))

    def test_failure_records_the_attempt_without_writing_an_empty_secret(self):
        result = TwoFactorBindResult(error_message="2FA 绑定失败（enroll 被拒）")

        with mock.patch(
            "services.chatgpt_two_factor.bind_account_two_factor", return_value=result
        ):
            response = self.client.post(
                "/tasks/bind-2fa", json={"all_filtered": True, "delay_seconds": 0}
            )
            snapshot = self.client.get(f"/tasks/{response.json()['task_id']}").json()

        self.assertEqual(snapshot["status"], "done")
        self.assertEqual(snapshot["success"], 0)
        self.assertEqual(len(snapshot["errors"]), 1)

        extra = self._account_row().get_extra()
        self.assertNotIn("totp_secret", extra)
        self.assertFalse(extra["chatgpt_2fa"]["bound"])


if __name__ == "__main__":
    unittest.main()
