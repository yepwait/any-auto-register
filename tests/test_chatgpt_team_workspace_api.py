import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from api.accounts import router
from core.db import AccountModel, get_session


class TeamWorkspaceApiTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(self.engine)

        def override_session():
            with Session(self.engine) as session:
                yield session

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_session] = override_session
        self.client = TestClient(app)

    def _add_account(self, *, extra=None, platform="chatgpt"):
        with Session(self.engine) as session:
            account = AccountModel(
                platform=platform,
                email="member@example.com",
                password="pw",
                status="registered",
            )
            account.set_extra(extra or {})
            session.add(account)
            session.commit()
            session.refresh(account)
            return account.id

    def test_team_workspace_probe_reports_role_and_login_sources(self):
        account_id = self._add_account(
            extra={"access_token": "at", "refresh_token": "rt"}
        )
        workspace = {
            "workspace_id": "workspace-1",
            "workspace_name": "Example Team",
            "plan": "team",
            "plan_type": "Team",
            "role": "standard-user",
            "active": True,
        }

        with (
            mock.patch("core.proxy_pool.proxy_pool.get_next", return_value=None),
            mock.patch(
                "services.chatgpt_team.discover_team_workspace",
                return_value=workspace,
            ),
        ):
            response = self.client.post(
                f"/accounts/{account_id}/team-workspace"
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["can_invite"])
        self.assertEqual(body["role"], "standard-user")
        self.assertEqual(body["login_sources"], ["access_token", "refresh_token"])

    def test_detection_persists_only_explicit_workspace_failure(self):
        from services.chatgpt_team import TeamProtocolError

        for code in ("team_workspace_not_found", "team_workspace_inactive", "team_accounts_check_failed"):
            account_id = self._add_account(extra={
                "access_token": "at", "chatgpt_team": {"workspace_id": "one", "status": "active"},
                "plus_check": {"status": "free"},
            })
            failure = TeamProtocolError("failed", error_code=code)
            with mock.patch("core.proxy_pool.proxy_pool.get_next", return_value=None), mock.patch(
                "services.chatgpt_team.discover_team_workspace", side_effect=failure
            ):
                response = self.client.post(f"/accounts/{account_id}/team-workspace")
            network_error = code == "team_accounts_check_failed"
            self.assertEqual(response.status_code, 502 if network_error else 409)
            with Session(self.engine) as session:
                row = session.get(AccountModel, account_id)
                self.assertEqual(row.status, "registered")
                self.assertEqual(row.get_extra()["chatgpt_team"]["status"], "active" if network_error else "inactive")
                self.assertEqual(row.get_extra()["plus_check"], {"status": "free"})

    def test_account_without_saved_login_is_rejected(self):
        account_id = self._add_account()

        with mock.patch(
            "services.chatgpt_team.discover_team_workspace"
        ) as discover:
            response = self.client.post(
                f"/accounts/{account_id}/team-workspace"
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn("可用的 access_token", response.json()["detail"])
        discover.assert_not_called()


if __name__ == "__main__":
    unittest.main()
