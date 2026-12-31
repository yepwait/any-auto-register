import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, delete

from core.db import AccountModel, engine


class TeamInviteTaskApiTests(unittest.TestCase):
    def setUp(self):
        from api.tasks import router

        SQLModel.metadata.create_all(engine)
        with Session(engine) as session:
            session.exec(delete(AccountModel))
            admin = AccountModel(
                platform="chatgpt",
                email="owner@example.com",
                password="pw",
                status="registered",
            )
            admin.set_extra(
                {
                    "access_token": "owner-at",
                    "chatgpt_team": {
                        "workspace_id": "team-workspace",
                        "workspace_name": "Example Team",
                        "role": "owner",
                        "plan": "team",
                    },
                }
            )
            session.add(admin)
            session.commit()
            session.refresh(admin)
            self.admin_id = int(admin.id)

        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)

    def _post(self, body):
        with (
            mock.patch("api.tasks.ensure_no_sms_stock_task"),
            mock.patch("api.tasks.ensure_task_capacity"),
            mock.patch("api.tasks._task_store.create"),
            mock.patch("api.tasks._persist_task_snapshot"),
            mock.patch("api.tasks._log"),
            mock.patch("api.tasks._run_team_invite") as runner,
        ):
            response = self.client.post("/tasks/team-invite", json=body)
        return response, runner

    def test_external_email_only_creates_a_task(self):
        response, runner = self._post(
            {
                "admin_account_id": self.admin_id,
                "workspace_id": "team-workspace",
                "emails": [
                    " Outsider@Example.com ",
                    "another@example.com",
                ],
            }
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 2)
        runner.assert_called_once()
        request_model = runner.call_args.args[1]
        self.assertEqual(request_model.workspace_id, "team-workspace")
        self.assertEqual(
            request_model.emails,
            ["Outsider@Example.com", "another@example.com"],
        )
        self.assertEqual(request_model.account_ids, [])

    def test_invalid_or_empty_external_email_scope_is_rejected(self):
        cases = [
            {
                "admin_account_id": self.admin_id,
                "workspace_id": "team-workspace",
            },
            {
                "admin_account_id": self.admin_id,
                "workspace_id": "team-workspace",
                "emails": ["not-an-email"],
            },
            {
                "admin_account_id": self.admin_id,
                "workspace_id": "team-workspace",
                "emails": ["outsider@example.com"],
                "accept_only": True,
            },
        ]

        for body in cases:
            with self.subTest(body=body):
                response, runner = self._post(body)
                self.assertEqual(response.status_code, 400)
                runner.assert_not_called()

    def test_workspace_id_is_required(self):
        response, runner = self._post(
            {
                "admin_account_id": self.admin_id,
                "emails": ["outsider@example.com"],
            }
        )

        self.assertEqual(response.status_code, 422)
        runner.assert_not_called()

    def test_external_email_must_not_exist_in_the_account_pool(self):
        with Session(engine) as session:
            session.add(
                AccountModel(
                    platform="chatgpt",
                    email="pooled@example.com",
                    password="pw",
                    status="registered",
                )
            )
            session.commit()

        response, runner = self._post(
            {
                "admin_account_id": self.admin_id,
                "workspace_id": "team-workspace",
                "emails": ["Pooled@Example.com"],
            }
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("pooled@example.com", response.text)
        runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
