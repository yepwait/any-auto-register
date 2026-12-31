import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from api.team import router
from core.db import AccountModel, get_session
from services.chatgpt_team import TeamProtocolError


class TeamApiTests(unittest.TestCase):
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
        app.include_router(router, prefix="/api")
        app.dependency_overrides[get_session] = override_session
        self.client = TestClient(app)

    def _add_account(self, email, extra):
        with Session(self.engine) as session:
            account = AccountModel(
                platform="chatgpt",
                email=email,
                password="pw",
                status="registered",
            )
            account.set_extra(extra)
            session.add(account)
            session.commit()
            session.refresh(account)
            return account.id

    def test_sync_failure_updates_matching_overview_and_cached_detail(self):
        workspace = {"workspace_id": "one", "plan": "enterprise", "role": "owner"}
        owner_id = self._add_account("owner@example.com", {
            "access_token": "at", "chatgpt_team": {**workspace, "status": "active"},
            "team_workspace_cache": {"workspace": workspace}, "plus_check": {"status": "team_active"},
        })
        failure = TeamProtocolError("inactive", error_code="team_workspace_inactive", status_code=200)
        for target in ("other", "one"):
            with mock.patch("core.proxy_pool.proxy_pool.get_next", return_value=None), mock.patch(
                "api.team.resolve_team_workspace", side_effect=failure
            ):
                response = self.client.post(f"/api/team/workspaces/{owner_id}/sync?workspace_id={target}")
            self.assertEqual(response.status_code, 409)
            overview = self.client.get("/api/team/workspaces").json()
            item = overview["workspaces"][0]
            self.assertEqual(item["status"], "inactive" if target == "one" else "active")
        self.assertEqual(item["reason"], "team_workspace_inactive")
        self.assertEqual(overview["candidates"][0]["plan"], "Enterprise 已停用")
        detail = self.client.get(f"/api/team/workspaces/{owner_id}").json()
        self.assertEqual(detail["workspace"]["status"], "inactive")
        self.assertEqual(detail["owner"]["status"], "registered")

    def test_recent_inactive_mark_wins_over_another_owners_older_snapshot(self):
        workspace = {"workspace_id": "one", "plan": "team", "role": "owner"}
        self._add_account("old@example.com", {
            "team_workspace_cache": {"workspace": workspace, "checked_at": "2026-01-01T00:00:00Z"},
        })
        self._add_account("new@example.com", {
            "chatgpt_team": {**workspace, "status": "inactive", "reason": "deactivated_workspace",
                             "checked_at": "2026-01-02T00:00:00Z"},
        })
        item = self.client.get("/api/team/workspaces").json()["workspaces"][0]
        self.assertEqual(item["status"], "inactive")
        self.assertEqual(item["reason"], "deactivated_workspace")

    def test_overview_groups_saved_owner_workspace(self):
        owner_id = self._add_account(
            "owner@example.com",
            {
                "access_token": "at",
                "chatgpt_team": {
                    "workspace_id": "workspace-1",
                    "workspace_name": "Example Team",
                    "role": "owner",
                    "plan": "team",
                },
            },
        )

        response = self.client.get("/api/team/workspaces")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["workspace_count"], 1)
        self.assertEqual(body["workspaces"][0]["owner_account_id"], owner_id)
        self.assertEqual(body["workspaces"][0]["workspace_id"], "workspace-1")
        self.assertEqual(body["candidates"][0]["account_id"], owner_id)
        self.assertTrue(body["candidates"][0]["owner_hint"])

    def test_admin_candidates_exclude_team_members(self):
        owner_id = self._add_account(
            "owner@example.com",
            {
                "chatgpt_team": {
                    "workspace_id": "workspace-1",
                    "workspace_name": "Example Team",
                    "role": "owner",
                    "plan": "team",
                },
            },
        )
        admin_id = self._add_account(
            "admin@example.com",
            {
                "plus_check": {
                    "workspace_account_id": "workspace-1",
                    "workspace_name": "Example Team",
                    "workspace_plan_type": "Team",
                    "workspace_role": "workspace-admin",
                },
            },
        )
        self._add_account(
            "member@example.com",
            {
                "chatgpt_team": {
                    "workspace_id": "workspace-1",
                    "workspace_name": "Example Team",
                    "role": "standard-user",
                    "plan": "team",
                },
            },
        )
        self._add_account("unknown@example.com", {})

        response = self.client.get("/api/team/admins")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["total"], 2)
        self.assertEqual(
            {item["account_id"] for item in body["items"]},
            {owner_id, admin_id},
        )
        self.assertTrue(all(item["role"] for item in body["items"]))

    def test_account_admin_workspace_is_listed_as_owner_candidate(self):
        admin_id = self._add_account(
            "account-admin@example.com",
            {
                "plus_check": {
                    "status": "team_active",
                    "workspace_account_id": "workspace-admin",
                    "workspace_name": "Admin Team",
                    "workspace_plan_type": "Team",
                    "role": "account-admin",
                },
            },
        )

        response = self.client.get("/api/team/workspaces")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["workspace_count"], 1)
        workspace = body["workspaces"][0]
        self.assertEqual(workspace["workspace_id"], "workspace-admin")
        self.assertEqual(workspace["status"], "active")
        self.assertEqual(workspace["role"], "account-admin")
        candidate = next(
            item for item in body["candidates"] if item["account_id"] == admin_id
        )
        self.assertTrue(candidate["owner_hint"])

    def test_inactive_plus_check_only_workspaces_remain_visible(self):
        from services.chatgpt_team import mark_workspace_inactive

        workspace_ids = {}
        for role in ("account-owner", "account-admin"):
            workspace_id = f"workspace-{role}"
            workspace_ids[role] = workspace_id
            account_id = self._add_account(
                f"{role}@example.com",
                {
                    "plus_check": {
                        "status": "team_active",
                        "workspace_account_id": workspace_id,
                        "workspace_name": f"{role} Team",
                        "workspace_plan_type": "Team",
                        "role": role,
                    }
                },
            )
            with Session(self.engine) as session:
                account = session.get(AccountModel, account_id)
                mark_workspace_inactive(
                    account,
                    "team_workspace_inactive",
                    workspace_id,
                )
                session.add(account)
                session.commit()

        response = self.client.get("/api/team/workspaces")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        workspaces = {
            item["workspace_id"]: item for item in body["workspaces"]
        }
        candidates = {
            item["email"]: item for item in body["candidates"]
        }
        for role, workspace_id in workspace_ids.items():
            self.assertIn(workspace_id, workspaces)
            self.assertEqual(workspaces[workspace_id]["status"], "inactive")
            self.assertEqual(workspaces[workspace_id]["role"], role)
            candidate = candidates[f"{role}@example.com"]
            self.assertEqual(candidate["workspace_id"], workspace_id)
            self.assertEqual(candidate["role"], role)
            self.assertTrue(candidate["owner_hint"])

    def test_overview_exposes_cached_workspace_member_emails(self):
        self._add_account(
            "owner@example.com",
            {
                "team_workspace_cache": {
                    "workspace": {
                        "workspace_id": "workspace-1",
                        "workspace_name": "Example Team",
                        "role": "owner",
                        "plan": "team",
                    },
                    "members": [
                        {"email": "Member@Example.com", "role": "standard-user"},
                    ],
                    "invites": [],
                    "checked_at": "2026-12-11T00:00:00+00:00",
                },
            },
        )

        response = self.client.get("/api/team/workspaces")

        self.assertEqual(response.status_code, 200)
        workspace = response.json()["workspaces"][0]
        self.assertIn("member@example.com", workspace["member_emails"])

    def test_legacy_team_workspace_beats_newer_free_probe(self):
        owner_id = self._add_account(
            "legacy-owner@example.com",
            {
                "access_token": "at",
                "chatgpt_team": {
                    "workspace_id": "workspace-legacy",
                    "workspace_name": "Legacy Team",
                    "role": "owner",
                    "plan": "team",
                },
                "plus_check": {
                    "status": "free",
                    "checked_at": "2026-12-09T12:00:00+00:00",
                },
            },
        )

        response = self.client.get("/api/team/workspaces")

        self.assertEqual(response.status_code, 200)
        candidate = next(
            item
            for item in response.json()["candidates"]
            if item["account_id"] == owner_id
        )
        self.assertEqual(candidate["plan"], "Team")

    def test_password_only_team_owner_is_a_login_candidate(self):
        owner_id = self._add_account(
            "password-only-owner@example.com",
            {
                "plus_check": {
                    "status": "free",
                    "workspace_account_id": "workspace-password-only",
                    "workspace_plan_type": "Team",
                    "checked_at": "2026-12-09T12:00:00+00:00",
                },
            },
        )

        response = self.client.get("/api/team/workspaces")

        self.assertEqual(response.status_code, 200)
        candidate = next(
            item
            for item in response.json()["candidates"]
            if item["account_id"] == owner_id
        )
        self.assertEqual(candidate["plan"], "Team")
        self.assertEqual(candidate["login_sources"], [])
        self.assertTrue(candidate["can_password_login"])

    def test_sync_persists_remote_members_without_duplicate_accounts(self):
        owner_id = self._add_account(
            "owner@example.com",
            {
                "access_token": "owner-at",
                "chatgpt_team": {
                    "workspace_id": "workspace-1",
                    "workspace_name": "Example Team",
                    "role": "owner",
                    "plan": "team",
                },
            },
        )
        member_id = self._add_account(
            "member@example.com",
            {"access_token": "member-at"},
        )
        workspace = {
            "workspace_id": "workspace-1",
            "workspace_name": "Example Team",
            "plan": "team",
            "plan_type": "Team",
            "role": "owner",
            "active": True,
        }
        members = [
            {
                "user_id": "owner-user",
                "email": "owner@example.com",
                "role": "account-owner",
                "status": "active",
            },
            {
                "user_id": "member-user",
                "email": "member@example.com",
                "role": "standard-user",
                "status": "active",
            },
        ]
        invites = [
            {
                "invite_id": "invite-1",
                "email": "pending@example.com",
                "role": "standard-user",
                "status": "pending",
                "seat_type": "default",
            }
        ]
        capacity = {
            "status": "known",
            "total_seats": 5,
            "used_seats": 2,
            "available_seats": 3,
            "is_full": False,
            "checked_at": "2026-12-15T00:00:00+00:00",
        }

        with (
            mock.patch("core.proxy_pool.proxy_pool.get_next", return_value=None),
            mock.patch(
                "api.team.discover_team_workspace",
                return_value=workspace,
            ),
            mock.patch(
                "api.team.list_team_workspace_members",
                return_value=members,
            ),
            mock.patch(
                "api.team.list_team_workspace_invites",
                return_value=invites,
            ),
            mock.patch(
                "api.team.get_team_workspace_capacity",
                return_value=capacity,
            ),
        ):
            response = self.client.post(
                f"/api/team/workspaces/{owner_id}/sync"
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["counts"]["members"], 2)
        self.assertEqual(body["counts"]["pool_members"], 2)
        self.assertEqual(body["counts"]["pending_invites"], 1)
        self.assertEqual(body["capacity"]["total_seats"], 5)
        self.assertEqual(body["capacity"]["used_seats"], 2)
        self.assertEqual(body["capacity"]["available_seats"], 3)
        self.assertEqual(body["capacity"]["pending_seat_reservations"], 1)
        self.assertEqual(body["capacity"]["invitable_seats"], 2)
        self.assertFalse(body["capacity"]["is_full"])

        with Session(self.engine) as session:
            accounts = session.exec(
                select(AccountModel).order_by(AccountModel.id)
            ).all()
            self.assertEqual(len(accounts), 2)
            member = session.get(AccountModel, member_id)
            self.assertEqual(
                member.get_extra()["plus_check"]["status"],
                "team_active",
            )
            self.assertEqual(
                member.get_extra()["chatgpt_team"]["role"],
                "standard-user",
            )

    def test_remove_member_deletes_remote_and_clears_local_membership(self):
        now = datetime.now(timezone.utc)
        owner_id = self._add_cached_owner(
            checked_at=now.isoformat(),
            members=[
                {
                    "user_id": "owner-user",
                    "email": "owner@example.com",
                    "role": "account-owner",
                    "status": "active",
                },
                {
                    "user_id": "member-user",
                    "email": "member@example.com",
                    "role": "standard-user",
                    "status": "active",
                },
            ],
        )
        member_id = self._add_account(
            "member@example.com",
            {
                "access_token": "member-at",
                "workspace_account_id": "workspace-1",
                "workspace_name": "Example Team",
                "chatgpt_team": {
                    "workspace_id": "workspace-1",
                    "workspace_name": "Example Team",
                    "role": "standard-user",
                    "status": "active",
                },
                "plus_check": {
                    "status": "team_active",
                    "workspace_account_id": "workspace-1",
                },
                "chatgpt_local": {
                    "subscription": {
                        "plan": "team",
                        "workspace_account_id": "workspace-1",
                    }
                },
            },
        )

        with (
            mock.patch("core.proxy_pool.proxy_pool.get_next", return_value=None),
            mock.patch(
                "api.team.remove_team_workspace_member",
                return_value={"removed": True},
            ) as remove,
            mock.patch(
                "services.chatgpt_team.list_team_workspace_members",
                return_value=[
                    {
                        "user_id": "owner-user",
                        "email": "owner@example.com",
                        "role": "account-owner",
                        "status": "active",
                    }
                ],
            ),
            mock.patch(
                "services.chatgpt_team.list_team_workspace_invites",
                return_value=[],
            ),
        ):
            response = self.client.delete(
                f"/api/team/workspaces/{owner_id}/members/member-user"
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["counts"]["members"], 1)
        self.assertEqual(body["members"][0]["email"], "owner@example.com")
        remove.assert_called_once()
        self.assertEqual(remove.call_args.args[1], "workspace-1")
        self.assertEqual(remove.call_args.args[2], "member-user")

        with Session(self.engine) as session:
            member = session.get(AccountModel, member_id)
            extra = member.get_extra()
            self.assertNotIn("chatgpt_team", extra)
            self.assertNotIn("plus_check", extra)
            self.assertNotIn("workspace_account_id", extra)
            self.assertNotIn(
                "workspace_account_id",
                extra["chatgpt_local"]["subscription"],
            )
            self.assertEqual(
                extra["chatgpt_local"]["subscription"]["plan"],
                "unknown",
            )

    def test_remove_member_blocks_the_workspace_owner(self):
        now = datetime.now(timezone.utc)
        owner_id = self._add_cached_owner(
            checked_at=now.isoformat(),
            members=[
                {
                    "user_id": "owner-user",
                    "email": "owner@example.com",
                    "role": "account-owner",
                    "status": "active",
                }
            ],
        )

        with mock.patch("api.team.remove_team_workspace_member") as remove:
            response = self.client.delete(
                f"/api/team/workspaces/{owner_id}/members/owner-user"
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("不能移除 Team", response.json()["detail"])
        remove.assert_not_called()

    def test_remove_member_maps_remote_permission_error(self):
        now = datetime.now(timezone.utc)
        owner_id = self._add_cached_owner(
            checked_at=now.isoformat(),
            members=[
                {
                    "user_id": "member-user",
                    "email": "member@example.com",
                    "role": "standard-user",
                    "status": "active",
                }
            ],
        )

        with (
            mock.patch("core.proxy_pool.proxy_pool.get_next", return_value=None),
            mock.patch(
                "api.team.remove_team_workspace_member",
                side_effect=TeamProtocolError(
                    "not allowed",
                    status_code=403,
                    error_code="team_member_remove_permission_denied",
                ),
            ),
        ):
            response = self.client.delete(
                f"/api/team/workspaces/{owner_id}/members/member-user"
            )

        self.assertEqual(response.status_code, 403)
        self.assertIn("not allowed", response.json()["detail"])

    def test_remove_member_keeps_snapshot_consistent_when_refresh_fails(self):
        now = datetime.now(timezone.utc)
        owner_id = self._add_cached_owner(
            checked_at=now.isoformat(),
            members=[
                {
                    "user_id": "owner-user",
                    "email": "owner@example.com",
                    "role": "account-owner",
                    "status": "active",
                },
                {
                    "user_id": "member-user",
                    "email": "member@example.com",
                    "role": "standard-user",
                    "status": "active",
                },
            ],
        )

        with (
            mock.patch("core.proxy_pool.proxy_pool.get_next", return_value=None),
            mock.patch(
                "api.team.remove_team_workspace_member",
                return_value={"removed": True},
            ),
            mock.patch(
                "api.team.refresh_team_workspace_snapshot",
                side_effect=TeamProtocolError(
                    "refresh failed",
                    error_code="team_users_failed",
                ),
            ),
        ):
            response = self.client.delete(
                f"/api/team/workspaces/{owner_id}/members/member-user"
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["counts"]["members"], 1)
        self.assertEqual(body["members"][0]["email"], "owner@example.com")
        self.assertTrue(
            any("刷新列表失败" in warning for warning in body["warnings"])
        )

    def test_remove_member_rejects_a_stale_snapshot(self):
        now = datetime.now(timezone.utc)
        owner_id = self._add_cached_owner(
            checked_at=now.isoformat(),
            members=[],
        )

        with mock.patch("api.team.remove_team_workspace_member") as remove:
            response = self.client.delete(
                f"/api/team/workspaces/{owner_id}/members/missing-user"
            )

        self.assertEqual(response.status_code, 404)
        self.assertIn("不存在或快照已过期", response.json()["detail"])
        remove.assert_not_called()

    def test_set_owner_updates_remote_and_local_role(self):
        now = datetime.now(timezone.utc)
        owner_id = self._add_cached_owner(
            checked_at=now.isoformat(),
            members=[
                {
                    "user_id": "owner-user",
                    "email": "owner@example.com",
                    "role": "account-owner",
                    "status": "active",
                },
                {
                    "user_id": "member-user",
                    "email": "member@example.com",
                    "role": "standard-user",
                    "status": "active",
                },
            ],
        )
        member_id = self._add_account(
            "member@example.com",
            {
                "chatgpt_team": {
                    "workspace_id": "workspace-1",
                    "workspace_name": "Example Team",
                    "role": "standard-user",
                    "status": "active",
                },
            },
        )

        with (
            mock.patch("core.proxy_pool.proxy_pool.get_next", return_value=None),
            mock.patch(
                "api.team.update_team_workspace_member_role",
                return_value={"updated": True},
            ) as update,
            mock.patch(
                "services.chatgpt_team.list_team_workspace_members",
                return_value=[
                    {
                        "user_id": "owner-user",
                        "email": "owner@example.com",
                        "role": "account-owner",
                        "status": "active",
                    },
                    {
                        "user_id": "member-user",
                        "email": "member@example.com",
                        "role": "account-owner",
                        "status": "active",
                    },
                ],
            ),
            mock.patch(
                "services.chatgpt_team.list_team_workspace_invites",
                return_value=[],
            ),
        ):
            response = self.client.patch(
                f"/api/team/workspaces/{owner_id}/members/member-user/role",
                json={"role": "owner"},
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        member = next(
            item for item in body["members"]
            if item["email"] == "member@example.com"
        )
        self.assertEqual(member["role"], "account-owner")
        update.assert_called_once()
        self.assertEqual(update.call_args.args[1], "workspace-1")
        self.assertEqual(update.call_args.args[2], "member-user")
        self.assertEqual(update.call_args.args[3], "owner")

        with Session(self.engine) as session:
            local = session.get(AccountModel, member_id)
            self.assertEqual(
                local.get_extra()["chatgpt_team"]["role"],
                "account-owner",
            )

    def test_demote_owner_to_member_updates_remote_and_local_role(self):
        now = datetime.now(timezone.utc)
        owner_id = self._add_cached_owner(
            checked_at=now.isoformat(),
            members=[
                {
                    "user_id": "owner-user",
                    "email": "owner@example.com",
                    "role": "account-owner",
                    "status": "active",
                },
                {
                    "user_id": "member-user",
                    "email": "member@example.com",
                    "role": "account-owner",
                    "status": "active",
                },
            ],
        )
        member_id = self._add_account(
            "member@example.com",
            {
                "chatgpt_team": {
                    "workspace_id": "workspace-1",
                    "workspace_name": "Example Team",
                    "role": "account-owner",
                    "status": "active",
                },
            },
        )

        with (
            mock.patch("core.proxy_pool.proxy_pool.get_next", return_value=None),
            mock.patch(
                "api.team.update_team_workspace_member_role",
                return_value={"updated": True},
            ) as update,
            mock.patch(
                "services.chatgpt_team.list_team_workspace_members",
                return_value=[
                    {
                        "user_id": "owner-user",
                        "email": "owner@example.com",
                        "role": "account-owner",
                        "status": "active",
                    },
                    {
                        "user_id": "member-user",
                        "email": "member@example.com",
                        "role": "standard-user",
                        "status": "active",
                    },
                ],
            ),
            mock.patch(
                "services.chatgpt_team.list_team_workspace_invites",
                return_value=[],
            ),
        ):
            response = self.client.patch(
                f"/api/team/workspaces/{owner_id}/members/member-user/role",
                json={"role": "member"},
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        member = next(
            item for item in body["members"]
            if item["email"] == "member@example.com"
        )
        self.assertEqual(member["role"], "standard-user")
        update.assert_called_once()
        self.assertEqual(update.call_args.args[3], "member")

        with Session(self.engine) as session:
            local = session.get(AccountModel, member_id)
            self.assertEqual(
                local.get_extra()["chatgpt_team"]["role"],
                "standard-user",
            )

    def test_cannot_demote_the_current_owner(self):
        now = datetime.now(timezone.utc)
        owner_id = self._add_cached_owner(
            checked_at=now.isoformat(),
            members=[
                {
                    "user_id": "owner-user",
                    "email": "owner@example.com",
                    "role": "account-owner",
                    "status": "active",
                }
            ],
        )

        with mock.patch("api.team.update_team_workspace_member_role") as update:
            response = self.client.patch(
                f"/api/team/workspaces/{owner_id}/members/owner-user/role",
                json={"role": "member"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("不能修改当前操作主号自己", response.json()["detail"])
        update.assert_not_called()

    def test_demoted_owner_can_then_be_removed(self):
        now = datetime.now(timezone.utc)
        owner_id = self._add_cached_owner(
            checked_at=now.isoformat(),
            members=[
                {
                    "user_id": "owner-user",
                    "email": "owner@example.com",
                    "role": "account-owner",
                    "status": "active",
                },
                {
                    "user_id": "member-user",
                    "email": "member@example.com",
                    "role": "account-owner",
                    "status": "active",
                },
            ],
        )
        owner_member = {
            "user_id": "owner-user",
            "email": "owner@example.com",
            "role": "account-owner",
            "status": "active",
        }
        demoted_member = {
            "user_id": "member-user",
            "email": "member@example.com",
            "role": "standard-user",
            "status": "active",
        }

        with (
            mock.patch("core.proxy_pool.proxy_pool.get_next", return_value=None),
            mock.patch(
                "api.team.update_team_workspace_member_role",
                return_value={"updated": True},
            ),
            mock.patch(
                "api.team.remove_team_workspace_member",
                return_value={"removed": True},
            ) as remove,
            mock.patch(
                "services.chatgpt_team.list_team_workspace_members",
                side_effect=[
                    [owner_member, demoted_member],
                    [owner_member],
                ],
            ),
            mock.patch(
                "services.chatgpt_team.list_team_workspace_invites",
                return_value=[],
            ),
        ):
            demote_response = self.client.patch(
                f"/api/team/workspaces/{owner_id}/members/member-user/role",
                json={"role": "member"},
            )
            remove_response = self.client.delete(
                f"/api/team/workspaces/{owner_id}/members/member-user"
            )

        self.assertEqual(demote_response.status_code, 200)
        self.assertEqual(remove_response.status_code, 200)
        remove.assert_called_once()
        self.assertEqual(remove.call_args.args[1], "workspace-1")
        self.assertEqual(remove.call_args.args[2], "member-user")

    def test_set_owner_requires_the_current_owner(self):
        now = datetime.now(timezone.utc)
        owner_id = self._add_cached_owner(
            checked_at=now.isoformat(),
            members=[
                {
                    "user_id": "member-user",
                    "email": "member@example.com",
                    "role": "standard-user",
                    "status": "active",
                }
            ],
        )
        with Session(self.engine) as session:
            account = session.get(AccountModel, owner_id)
            extra = account.get_extra()
            extra["chatgpt_team"]["role"] = "admin"
            extra["team_workspace_cache"]["workspace"]["role"] = "admin"
            account.set_extra(extra)
            session.add(account)
            session.commit()

        with mock.patch("api.team.update_team_workspace_member_role") as update:
            response = self.client.patch(
                f"/api/team/workspaces/{owner_id}/members/member-user/role",
                json={"role": "owner"},
            )

        self.assertEqual(response.status_code, 403)
        self.assertIn("只有 Team 所有者", response.json()["detail"])
        update.assert_not_called()

    def _add_cached_owner(
        self,
        *,
        checked_at,
        members,
    ):
        workspace = {
            "workspace_id": "workspace-1",
            "workspace_name": "Example Team",
            "plan": "team",
            "plan_type": "Team",
            "role": "owner",
        }
        return self._add_account(
            "owner@example.com",
            {
                "access_token": "owner-at",
                "chatgpt_team": {
                    **workspace,
                    "checked_at": checked_at,
                },
                "team_workspace_cache": {
                    "checked_at": checked_at,
                    "workspace": workspace,
                    "members": members,
                    "invites": [],
                    "warnings": [],
                },
            },
        )

    def test_view_marks_cache_stale_when_local_member_is_newer(self):
        now = datetime.now(timezone.utc)
        owner_id = self._add_cached_owner(
            checked_at=now.isoformat(),
            members=[
                {
                    "user_id": "owner-user",
                    "email": "owner@example.com",
                    "role": "account-owner",
                    "status": "active",
                }
            ],
        )
        self._add_account(
            "late-member@example.com",
            {
                "chatgpt_team": {
                    "workspace_id": "workspace-1",
                    "role": "standard-user",
                    "checked_at": (
                        now + timedelta(minutes=1)
                    ).isoformat(),
                },
                "plus_check": {
                    "status": "team_active",
                    "workspace_account_id": "workspace-1",
                    "checked_at": (
                        now + timedelta(minutes=1)
                    ).isoformat(),
                },
            },
        )

        response = self.client.get(f"/api/team/workspaces/{owner_id}")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["cache_stale"])
        self.assertEqual(body["counts"]["local_only_members"], 1)
        self.assertEqual(
            body["local_only_members"][0]["email"],
            "late-member@example.com",
        )

    def test_view_is_fresh_when_snapshot_covers_local_member(self):
        now = datetime.now(timezone.utc)
        owner_id = self._add_cached_owner(
            checked_at=(now + timedelta(minutes=2)).isoformat(),
            members=[
                {
                    "user_id": "owner-user",
                    "email": "owner@example.com",
                    "role": "account-owner",
                    "status": "active",
                },
                {
                    "user_id": "member-user",
                    "email": "member@example.com",
                    "role": "standard-user",
                    "status": "active",
                },
            ],
        )
        self._add_account(
            "member@example.com",
            {
                "chatgpt_team": {
                    "workspace_id": "workspace-1",
                    "role": "standard-user",
                    "checked_at": (
                        now + timedelta(minutes=1)
                    ).isoformat(),
                },
                "chatgpt_quality_mark": {
                    "status": "degraded",
                    "note": "manual mark",
                    "marked_at": now.isoformat(),
                },
                "chatgpt_unrecoverable": {
                    "reason": "manual cleanup mark",
                    "marked_at": now.isoformat(),
                },
            },
        )

        response = self.client.get(f"/api/team/workspaces/{owner_id}")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["cache_stale"])
        self.assertEqual(body["counts"]["local_only_members"], 0)
        member = next(
            item
            for item in body["members"]
            if item["email"] == "member@example.com"
        )
        self.assertEqual(
            member["local_account"]["quality_status"],
            "degraded",
        )
        self.assertEqual(
            member["local_account"]["cleanup_status"],
            "marked",
        )
        self.assertTrue(member["local_account"]["cleanup_deletable"])


class TeamPlanClassificationTests(unittest.TestCase):
    def test_chatgpt_team_normalize_plan_handles_business_plans(self):
        from services.chatgpt_team import _normalize_plan

        cases = [
            ("self_serve_business_prolite", "team"),
            ("self_serve_business_xxx", "team"),
            ("chatgptbusinessplan", "team"),
            ("business", "team"),
            ("team", "team"),
            ("pro", "pro"),
            ("chatgptproplan", "pro"),
            ("prolite", "pro"),
            ("plus", "plus"),
            ("free", "free"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(_normalize_plan(raw), expected)

    def test_plan_label_displays_team_for_business_prolite_subscription(self):
        from api.team import _plan_label
        from core.db import AccountModel

        account = AccountModel(
            platform="chatgpt",
            email="business@example.com",
            status="registered",
        )
        account.set_extra(
            {
                "chatgpt_local": {
                    "subscription": {
                        "plan": "team",
                        "workspace_plan_type": "self_serve_business_prolite",
                        "checked_at": "2026-12-29T00:00:00+00:00",
                    }
                }
            }
        )

        self.assertEqual(_plan_label(account), "Team")


if __name__ == "__main__":
    unittest.main()
