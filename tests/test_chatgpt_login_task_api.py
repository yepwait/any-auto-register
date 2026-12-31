"""批量登录任务：选号规则、任务接口和落库链路。"""

import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, delete, select

from core.db import AccountModel, engine
from core.task_runtime import RegisterTaskStore, StopTaskRequested
from services.chatgpt_login import ChatGPTLoginResult


def _account(email, *, extra=None, status="registered", platform="chatgpt"):
    model = AccountModel(
        platform=platform,
        email=email,
        password="pw",
        status=status,
    )
    model.set_extra(extra or {})
    return model


class ChatGPTLoginTaskEndpointTests(unittest.TestCase):
    def setUp(self):
        from api.tasks import router

        self.enterContext(mock.patch("api.tasks._task_store", RegisterTaskStore()))
        with Session(engine) as session:
            session.exec(delete(AccountModel))
            session.add_all(
                [
                    _account("no-login@example.invalid"),
                    _account("access-only@example.invalid", extra={"access_token": "at"}),
                    _account("session-only@example.invalid", extra={"session_token": "st"}),
                    _account(
                        "complete@example.invalid",
                        extra={"access_token": "at", "session_token": "st"},
                    ),
                    _account("other-platform@example.invalid", platform="cursor"),
                ]
            )
            session.commit()

        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)

    def tearDown(self):
        with Session(engine) as session:
            session.exec(delete(AccountModel))
            session.commit()

    def _account_row(self, email="no-login@example.invalid"):
        with Session(engine) as session:
            return session.exec(
                select(AccountModel).where(AccountModel.email == email)
            ).first()

    def test_creates_task_for_accounts_without_complete_web_credentials(self):
        with mock.patch("api.tasks._run_chatgpt_login") as runner:
            response = self.client.post(
                "/tasks/chatgpt-login", json={"all_filtered": True}
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total"], 3)
        self.assertTrue(body["task_id"].startswith("chatgpt_login_"))
        runner.assert_called_once()
        _task_id, account_ids, req = runner.call_args.args
        self.assertEqual(len(account_ids), 3)
        self.assertTrue(req.only_missing_login)

    def test_only_missing_login_off_includes_complete_accounts(self):
        with mock.patch("api.tasks._run_chatgpt_login") as runner:
            response = self.client.post(
                "/tasks/chatgpt-login",
                json={"all_filtered": True, "only_missing_login": False},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 4)
        runner.assert_called_once()

    def test_rejects_when_every_selected_account_is_already_complete(self):
        with mock.patch("api.tasks._run_chatgpt_login") as runner:
            response = self.client.post(
                "/tasks/chatgpt-login",
                json={"all_filtered": True, "email": "complete"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("已经有登录凭证", response.json()["detail"])
        runner.assert_not_called()

    def test_missing_account_ids_say_so(self):
        response = self.client.post(
            "/tasks/chatgpt-login", json={"account_ids": [999999]}
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "所选账号不存在")

    def test_rejects_request_without_scope(self):
        response = self.client.post("/tasks/chatgpt-login", json={})

        self.assertEqual(response.status_code, 400)
        self.assertIn("all_filtered", response.json()["detail"])

    def test_runner_persists_credentials_and_finishes_task(self):
        result = ChatGPTLoginResult(
            success=True,
            email="no-login@example.invalid",
            access_token="at-runner",
            refresh_token="rt-runner",
            session_token="session-runner",
            id_token="id-runner",
            cookie_header="cookie=runner",
        )

        with mock.patch(
            "services.chatgpt_login.login_account", return_value=result
        ) as login_call:
            response = self.client.post(
                "/tasks/chatgpt-login",
                json={
                    "all_filtered": True,
                    "email": "no-login",
                    "delay_seconds": 0,
                },
            )
            task_id = response.json()["task_id"]
            snapshot = self.client.get(f"/tasks/{task_id}").json()

        login_call.assert_called_once()
        self.assertEqual(login_call.call_args.kwargs["email"], "no-login@example.invalid")
        self.assertEqual(snapshot["status"], "done")
        self.assertEqual(snapshot["success"], 1)

        row = self._account_row()
        extra = row.get_extra()
        self.assertEqual(row.token, "at-runner")
        self.assertEqual(extra["access_token"], "at-runner")
        self.assertEqual(extra["refresh_token"], "rt-runner")
        self.assertEqual(extra["session_token"], "session-runner")
        self.assertEqual(extra["id_token"], "id-runner")
        self.assertEqual(extra["cookies"], "cookie=runner")
        self.assertTrue(extra["chatgpt_login"]["ok"])

    def test_runner_hands_its_task_control_to_the_login_flow(self):
        result = ChatGPTLoginResult(success=False, error_message="x")

        with mock.patch(
            "services.chatgpt_login.login_account", return_value=result
        ) as login_call:
            self.client.post(
                "/tasks/chatgpt-login",
                json={
                    "all_filtered": True,
                    "email": "no-login",
                    "delay_seconds": 0,
                },
            )

        kwargs = login_call.call_args.kwargs
        self.assertIsNotNone(kwargs["task_control"])
        self.assertTrue(hasattr(kwargs["task_control"], "checkpoint"))
        self.assertIsNotNone(kwargs["attempt_id"])

    def test_stop_request_is_not_counted_as_a_normal_login_failure(self):
        with mock.patch(
            "services.chatgpt_login.login_account",
            side_effect=StopTaskRequested("stop"),
        ):
            response = self.client.post(
                "/tasks/chatgpt-login",
                json={
                    "all_filtered": True,
                    "email": "no-login",
                    "delay_seconds": 0,
                },
            )
            snapshot = self.client.get(
                f"/tasks/{response.json()['task_id']}"
            ).json()

        self.assertEqual(snapshot["status"], "stopped")
        self.assertEqual(snapshot["errors"], [])
        self.assertTrue(any("[STOP]" in line for line in snapshot["logs"]))


if __name__ == "__main__":
    unittest.main()
