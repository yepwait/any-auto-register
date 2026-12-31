import json
import base64
import time
import unittest
from unittest import mock

from services import chatgpt_team


class DummyAccount:
    def __init__(self, *, account_id, email, access_token, extra=None):
        self.id = account_id
        self.email = email
        self.token = access_token
        self.user_id = ""
        self.updated_at = None
        self._extra = dict(extra or {})
        self._extra.setdefault("access_token", access_token)

    def get_extra(self):
        return dict(self._extra)

    def set_extra(self, value):
        self._extra = dict(value)


def _response(payload, status_code=200):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return chatgpt_team.TeamHTTPResult(
        status_code=status_code,
        body_text=text,
        body_json=payload if isinstance(payload, dict) else {},
    )


def _accounts_payload(*, include_team=False, team_role="owner"):
    accounts = {
        "default": {
            "account": {
                "account_id": "free-account",
                "plan_type": "free",
                "structure": "personal",
            },
            "entitlement": {"has_active_subscription": False},
        }
    }
    ordering = ["default"]
    if include_team:
        accounts["team-workspace"] = {
            "account": {
                "account_id": "team-workspace",
                "organization_id": "org-team",
                "name": "Studio Team",
                "plan_type": "team",
                "plan_display_name": "Business",
                "structure": "workspace",
                "account_user_role": team_role,
            },
            "entitlement": {
                "has_active_subscription": True,
                "subscription_plan": "team",
                "renews_at": "2027-01-01T00:00:00Z",
            },
        }
        ordering.append("team-workspace")
    return {
        "accounts": accounts,
        "account_ordering": ordering,
    }


def _jwt(payload):
    def encode(value):
        raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"{encode({'alg': 'none'})}.{encode(payload)}.signature"


class ProbePatchTests(unittest.TestCase):
    def setUp(self):
        self.team = {"status": "active", "active": True, "workspace_id": "one", "workspace_name": "Example",
                     "role": "owner", "plan": "enterprise", "plan_type": "Enterprise"}
        self.check = {"status": "team_active", "workspace_account_id": "one", "workspace_plan_type": "Enterprise",
                      "workspace_plan": "team", "workspace_kind": "team", "role": "owner", "subscription_active_until": "old"}
        self.extra = {"chatgpt_team": self.team, "plus_check": self.check}

    def test_matching_workspace_is_disabled_then_restored_without_stale_fields(self):
        for code in ("deactivated_workspace", "team_workspace_not_found", "team_workspace_inactive"):
            probe = {"checked_at": "now", "subscription": {"workspace_error_code": code, "workspace_id": "one"}}
            patch = chatgpt_team.build_probe_workspace_patch(self.extra, probe)
            self.assertEqual(patch["chatgpt_team"], {**self.team, "status": "inactive", "active": False,
                                                   "reason": code, "error_code": code, "checked_at": "now"})
            check = patch["plus_check"]
            self.assertEqual(check["status"], "team_inactive")
            self.assertEqual(check["label"], "Team inactive")
            self.assertEqual(check["error_code"], code)
            self.assertFalse(set(check).intersection(chatgpt_team._TEAM_MEMBER_FIELDS))
            active = {"subscription": {"workspace_status": "active", "workspace_id": "one"}}
            restored = chatgpt_team.build_probe_workspace_patch(patch, active)
            self.assertTrue(restored["chatgpt_team"]["active"])
            self.assertEqual(restored["plus_check"]["status"], "team_active")
            for record in restored.values():
                self.assertNotIn("reason", record)
                self.assertNotIn("error_code", record)
            self.assertTrue(self.team["active"])

    def test_unknown_mismatch_and_free_do_not_disable_a_workspace(self):
        build = chatgpt_team.build_probe_workspace_patch
        missing = {"subscription": {"workspace_status": "not_found", "workspace_error_code": "team_workspace_not_found"}}
        self.assertEqual(build(self.extra, {"subscription": {"workspace_status": "unknown"}}), {})
        self.assertEqual(build(self.extra, {"codex": {"error_code": "deactivated_workspace", "chatgpt_account_id": "two"}}), {})
        for check in ({"status": "free"}, {"status": "plus_active"}, {**self.check, "workspace_account_id": "two"}):
            patch = build({"chatgpt_team": self.team, "plus_check": check}, missing)
            self.assertEqual(set(patch), {"chatgpt_team"})
        self.assertEqual(build({"plus_check": {"status": "free"}}, missing), {})
        legacy = {"plus_check": {**self.check, "status": "free"}}
        patch = build(legacy, missing)
        self.assertNotIn("chatgpt_team", patch)
        self.assertEqual(patch["plus_check"]["status"], "team_inactive")

    def test_action_replaces_old_probe_and_workspace_records(self):
        from api.actions import _apply_action_result, _to_platform_account
        from core.db import AccountModel
        from platforms.chatgpt.plugin import ChatGPTPlatform

        model = AccountModel(platform="chatgpt", status="registered", email="owner@example.com")
        model.set_extra({**self.extra, "chatgpt_local": {"auth": {"refresh_attempts": [{}]}}})
        probe = {"auth": {}, "subscription": {"workspace_status": "not_found"}}
        with mock.patch("platforms.chatgpt.status_probe.probe_local_chatgpt_status", return_value=probe):
            result = ChatGPTPlatform().execute_action("probe_local_status", _to_platform_account(model), {})
        _apply_action_result("chatgpt", "probe_local_status", model, result, mock.Mock())
        self.assertEqual(model.get_extra()["chatgpt_local"], probe)
        self.assertNotIn("workspace_account_id", model.get_extra()["plus_check"])
        self.assertEqual(model.get_extra()["chatgpt_team"]["status"], "inactive")

    def test_reactivation_keeps_unrelated_plus_verdict(self):
        account = DummyAccount(account_id=1, email="owner@example.com", access_token="at", extra={
            "chatgpt_team": {**self.team, "status": "inactive", "reason": "old", "error_code": "old"},
            "plus_check": {"status": "plus_active"},
        })
        chatgpt_team.apply_team_workspace_to_account(account, self.team)
        extra = account.get_extra()
        self.assertEqual(extra["plus_check"], {"status": "plus_active"})
        self.assertEqual(extra["chatgpt_team"]["status"], "active")
        self.assertNotIn("reason", extra["chatgpt_team"])
        self.assertNotIn("error_code", extra["chatgpt_team"])


class DiscoverWorkspaceTests(unittest.TestCase):
    def test_discovers_team_even_when_default_is_free(self):
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token="owner-at",
            extra={"cookies": "oai-did=owner-device"},
        )
        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            return_value=_response(_accounts_payload(include_team=True)),
        ):
            workspace = chatgpt_team.discover_team_workspace(account)

        self.assertEqual(workspace["workspace_id"], "team-workspace")
        self.assertEqual(workspace["workspace_name"], "Studio Team")
        self.assertEqual(workspace["plan"], "team")
        self.assertTrue(workspace["active"])

    def test_missing_team_is_a_clear_protocol_error(self):
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token="owner-at",
        )
        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            return_value=_response(_accounts_payload()),
        ):
            with self.assertRaises(chatgpt_team.TeamProtocolError) as caught:
                chatgpt_team.discover_team_workspace(account)

        self.assertEqual(caught.exception.error_code, "team_workspace_not_found")

    def test_resolves_the_exact_requested_workspace(self):
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token="owner-at",
        )
        payload = _accounts_payload(include_team=True)
        payload["accounts"]["second-team"] = {
            "account": {
                "account_id": "second-team",
                "name": "Second Team",
                "plan_type": "team",
                "structure": "workspace",
                "account_user_role": "admin",
            },
            "entitlement": {
                "has_active_subscription": True,
                "subscription_plan": "team",
            },
        }
        payload["account_ordering"].insert(1, "second-team")
        account.set_extra({"chatgpt_team": {"workspace_id": "team-workspace"}})

        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            return_value=_response(payload),
        ):
            workspace = chatgpt_team.resolve_team_workspace(
                account,
                "second-team",
            )
            self.assertEqual(chatgpt_team.discover_team_workspace(account)["workspace_id"], "team-workspace")

        self.assertEqual(workspace["workspace_id"], "second-team")
        self.assertEqual(workspace["workspace_name"], "Second Team")
        self.assertEqual(workspace["role"], "admin")

    def test_only_owner_or_admin_roles_can_invite(self):
        self.assertTrue(chatgpt_team.team_role_can_invite("owner"))
        self.assertTrue(chatgpt_team.team_role_can_invite("admin"))
        self.assertTrue(chatgpt_team.team_role_can_invite("account-owner"))
        self.assertTrue(chatgpt_team.team_role_can_invite("account-admin"))
        self.assertTrue(chatgpt_team.team_role_can_invite("workspace-admin"))
        self.assertFalse(chatgpt_team.team_role_can_invite("standard-user"))

    def test_plus_check_only_workspace_keeps_role_after_inactive_mark(self):
        from services.chatgpt_account_state import account_plus_status

        for role in ("account-owner", "account-admin"):
            account = DummyAccount(
                account_id=7,
                email=f"{role}@example.com",
                access_token="at",
                extra={
                    "plus_check": {
                        "status": "team_active",
                        "workspace_account_id": "workspace-1",
                        "workspace_name": "Example Team",
                        "workspace_plan_type": "Team",
                        "role": role,
                    }
                },
            )

            chatgpt_team.mark_workspace_inactive(
                account,
                "team_workspace_inactive",
                "workspace-1",
            )

            check = account.get_extra()["plus_check"]
            self.assertEqual(check["status"], "team_inactive")
            self.assertEqual(check["inactive_role"], role)
            self.assertEqual(check["inactive_workspace_id"], "workspace-1")
            self.assertNotIn("role", check)
            self.assertNotIn("workspace_account_id", check)
            self.assertEqual(account_plus_status(account), "team_inactive")

            restored = chatgpt_team.build_probe_workspace_patch(
                account.get_extra(),
                {"subscription": {"workspace_status": "active", "workspace_id": "workspace-1"}},
            )
            restored_check = restored["plus_check"]
            self.assertEqual(restored_check["status"], "team_active")
            self.assertEqual(restored_check["role"], role)
            self.assertNotIn("inactive_role", restored_check)

    def test_expired_access_token_is_not_a_login_source(self):
        account = DummyAccount(
            account_id=1,
            email="member@example.com",
            access_token=_jwt({"exp": int(time.time()) - 60}),
            extra={"refresh_token": "rt"},
        )

        self.assertEqual(chatgpt_team.team_login_sources(account), ["refresh_token"])

    def test_expired_access_token_is_refreshed_before_the_request(self):
        account = DummyAccount(
            account_id=1,
            email="member@example.com",
            access_token=_jwt({"exp": int(time.time()) - 60}),
        )
        with (
            mock.patch.object(
                chatgpt_team,
                "_refresh_access_token",
                return_value="fresh-at",
            ) as refresh,
            mock.patch.object(
                chatgpt_team,
                "_request_json",
                return_value=_response({}),
            ) as request,
        ):
            chatgpt_team._authorized_request(
                account,
                method="GET",
                url="https://chatgpt.com/backend-api/accounts/check",
                proxy=None,
            )

        refresh.assert_called_once()
        self.assertEqual(
            request.call_args.kwargs["headers"]["Authorization"],
            "Bearer fresh-at",
        )

    def test_accept_only_skips_the_invitation_post(self):
        admin = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token="owner-at",
        )
        member = DummyAccount(
            account_id=2,
            email="member@example.com",
            access_token="member-at",
        )
        workspace = {
            "workspace_id": "team-workspace",
            "workspace_name": "Studio Team",
            "plan": "team",
            "role": "owner",
            "active": True,
        }

        with (
            mock.patch.object(
                chatgpt_team,
                "discover_team_workspace",
                return_value=workspace,
            ),
            mock.patch.object(
                chatgpt_team,
                "_accounts_check",
                side_effect=[
                    _accounts_payload(),
                    _accounts_payload(include_team=True),
                ],
            ),
            mock.patch.object(
                chatgpt_team,
                "_accept_invite",
                return_value=_response({}),
            ),
            mock.patch.object(chatgpt_team, "_send_invites") as send_invites,
        ):
            result = chatgpt_team.invite_team_members(
                admin,
                [member],
                accept_only=True,
                accept_attempts=1,
            )

        send_invites.assert_not_called()
        self.assertFalse(result["members"][0]["invited"])
        self.assertTrue(result["members"][0]["accepted"])


class AccessTokenRefreshTests(unittest.TestCase):
    def _valid_at(self, marker="valid"):
        return _jwt({"exp": int(time.time()) + 3600, "marker": marker})

    def _expired_at(self, marker="expired"):
        return _jwt({"exp": int(time.time()) - 3600, "marker": marker})

    def _refresh_result(self, access_token, *, success=True, refresh_token=""):
        from platforms.chatgpt.token_refresh import TokenRefreshResult

        return TokenRefreshResult(
            success=success,
            access_token=access_token,
            refresh_token=refresh_token,
        )

    def _auth_result(self, access_token):
        return mock.Mock(
            access_token=access_token,
            refresh_token="",
            session_token="",
            cookie_header="",
        )

    def test_session_cookie_is_not_sent_with_bearer_requests(self):
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token=self._valid_at(),
            extra={
                "cookies": (
                    "__Secure-next-auth.session-token=session-value; "
                    "__cf_bm=cf-value; oai-did=device-1"
                ),
            },
        )

        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            return_value=_response(_accounts_payload(include_team=True)),
        ) as request:
            chatgpt_team.discover_team_workspace(account)

        cookies = request.call_args.kwargs.get("cookies") or {}
        self.assertNotIn("__Secure-next-auth.session-token", cookies)
        self.assertNotIn("session-value", cookies.values())
        self.assertEqual(cookies.get("__cf_bm"), "cf-value")
        self.assertEqual(cookies.get("oai-did"), "device-1")
        self.assertEqual(
            request.call_args.kwargs["headers"]["Authorization"],
            f"Bearer {account.token}",
        )

    def test_accounts_check_does_not_send_personal_account_header(self):
        access_token = _jwt(
            {
                "exp": int(time.time()) + 3600,
                "https://api.openai.com/auth": {
                    "chatgpt_account_id": "personal-account",
                },
            }
        )
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token=access_token,
        )
        account.user_id = "user-1"

        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            return_value=_response(_accounts_payload(include_team=True)),
        ) as request:
            workspace = chatgpt_team.discover_team_workspace(account)

        self.assertEqual(workspace["workspace_id"], "team-workspace")
        self.assertNotIn(
            "ChatGPT-Account-Id",
            request.call_args.kwargs["headers"],
        )

    def test_refresh_prefers_oauth_refresh_token_over_expired_session_token(self):
        original_at = self._valid_at("original")
        oauth_at = self._valid_at("oauth")
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token=original_at,
            extra={
                "refresh_token": "rt",
                "session_token": "session-token",
            },
        )

        with (
            mock.patch.object(chatgpt_team, "TokenRefreshManager") as manager_cls,
            mock.patch.object(chatgpt_team, "AuthFlow") as flow_cls,
            mock.patch.object(
                chatgpt_team,
                "_request_json",
                side_effect=[
                    _response({}, status_code=401),
                    _response(_accounts_payload(include_team=True)),
                ],
            ) as request,
        ):
            manager = manager_cls.return_value
            manager.refresh_by_oauth_token.return_value = self._refresh_result(
                oauth_at,
                refresh_token="new-rt",
            )
            manager.refresh_by_session_token.return_value = self._refresh_result(
                self._expired_at()
            )

            workspace = chatgpt_team.discover_team_workspace(account)

        self.assertEqual(workspace["workspace_id"], "team-workspace")
        manager.refresh_by_oauth_token.assert_called_once()
        manager.refresh_by_session_token.assert_not_called()
        flow_cls.return_value.from_existing_credentials.assert_not_called()
        self.assertEqual(account.get_extra()["access_token"], oauth_at)
        self.assertEqual(account.get_extra()["refresh_token"], "new-rt")
        self.assertEqual(account.token, oauth_at)
        self.assertEqual(
            request.call_args.kwargs["headers"]["Authorization"],
            f"Bearer {oauth_at}",
        )

    def test_expired_session_refresh_token_is_rejected_without_overwriting(self):
        original_at = self._valid_at("original")
        expired_at = self._expired_at()
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token=original_at,
            extra={"session_token": "session-token"},
        )

        with (
            mock.patch.object(chatgpt_team, "TokenRefreshManager") as manager_cls,
            mock.patch.object(chatgpt_team, "AuthFlow") as flow_cls,
            mock.patch.object(
                chatgpt_team,
                "_request_json",
                return_value=_response({}, status_code=401),
            ) as request,
        ):
            manager_cls.return_value.refresh_by_session_token.return_value = (
                self._refresh_result(expired_at)
            )
            flow_cls.return_value.from_existing_credentials.return_value = (
                self._auth_result(original_at)
            )

            with self.assertRaises(chatgpt_team.TeamProtocolError) as caught:
                chatgpt_team._authorized_request(
                    account,
                    method="GET",
                    url=chatgpt_team.ACCOUNTS_CHECK_URL,
                    proxy=None,
                )

        self.assertEqual(caught.exception.error_code, "team_access_token_unavailable")
        self.assertEqual(request.call_count, 1)
        self.assertEqual(account.token, original_at)
        self.assertEqual(account.get_extra()["access_token"], original_at)

    def test_falls_back_to_session_token_when_oauth_refresh_fails(self):
        original_at = self._valid_at("original")
        session_at = self._valid_at("session")
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token=original_at,
            extra={
                "refresh_token": "rt",
                "session_token": "session-token",
            },
        )

        with (
            mock.patch.object(chatgpt_team, "TokenRefreshManager") as manager_cls,
            mock.patch.object(
                chatgpt_team,
                "_request_json",
                side_effect=[
                    _response({}, status_code=401),
                    _response(_accounts_payload(include_team=True)),
                ],
            ) as request,
        ):
            manager = manager_cls.return_value
            manager.refresh_by_oauth_token.return_value = self._refresh_result(
                "",
                success=False,
            )
            manager.refresh_by_session_token.return_value = self._refresh_result(
                session_at
            )

            workspace = chatgpt_team.discover_team_workspace(account)

        self.assertEqual(workspace["workspace_id"], "team-workspace")
        manager.refresh_by_oauth_token.assert_called_once()
        manager.refresh_by_session_token.assert_called_once()
        self.assertEqual(account.token, session_at)
        self.assertEqual(
            request.call_args.kwargs["headers"]["Authorization"],
            f"Bearer {session_at}",
        )

    def test_falls_back_to_session_token_when_oauth_refresh_returns_expired_token(self):
        original_at = self._valid_at("original")
        session_at = self._valid_at("session")
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token=original_at,
            extra={
                "refresh_token": "rt",
                "session_token": "session-token",
            },
        )

        with (
            mock.patch.object(chatgpt_team, "TokenRefreshManager") as manager_cls,
            mock.patch.object(
                chatgpt_team,
                "_request_json",
                side_effect=[
                    _response({}, status_code=401),
                    _response(_accounts_payload(include_team=True)),
                ],
            ) as request,
        ):
            manager = manager_cls.return_value
            manager.refresh_by_oauth_token.return_value = self._refresh_result(
                self._expired_at("oauth")
            )
            manager.refresh_by_session_token.return_value = self._refresh_result(
                session_at
            )

            workspace = chatgpt_team.discover_team_workspace(account)

        self.assertEqual(workspace["workspace_id"], "team-workspace")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(account.token, session_at)
        self.assertEqual(
            request.call_args.kwargs["headers"]["Authorization"],
            f"Bearer {session_at}",
        )

    def test_falls_back_to_session_token_when_oauth_retry_is_still_401(self):
        original_at = self._valid_at("original")
        oauth_at = self._valid_at("oauth")
        session_at = self._valid_at("session")
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token=original_at,
            extra={
                "refresh_token": "rt",
                "session_token": "session-token",
            },
        )

        with (
            mock.patch.object(chatgpt_team, "TokenRefreshManager") as manager_cls,
            mock.patch.object(
                chatgpt_team,
                "_request_json",
                side_effect=[
                    _response({}, status_code=401),
                    _response({}, status_code=401),
                    _response(_accounts_payload(include_team=True)),
                ],
            ) as request,
        ):
            manager = manager_cls.return_value
            manager.refresh_by_oauth_token.return_value = self._refresh_result(oauth_at)
            manager.refresh_by_session_token.return_value = self._refresh_result(
                session_at
            )

            workspace = chatgpt_team.discover_team_workspace(account)

        self.assertEqual(workspace["workspace_id"], "team-workspace")
        auth_headers = [
            call.kwargs["headers"]["Authorization"]
            for call in request.call_args_list
        ]
        self.assertEqual(
            auth_headers,
            [
                f"Bearer {original_at}",
                f"Bearer {oauth_at}",
                f"Bearer {session_at}",
            ],
        )
        self.assertEqual(account.token, session_at)

    def test_auth_flow_returning_the_failed_token_is_rejected(self):
        original_at = self._valid_at("original")
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token=original_at,
            extra={"session_token": "session-token"},
        )

        with (
            mock.patch.object(chatgpt_team, "TokenRefreshManager") as manager_cls,
            mock.patch.object(chatgpt_team, "AuthFlow") as flow_cls,
            mock.patch.object(
                chatgpt_team,
                "_request_json",
                return_value=_response({}, status_code=401),
            ) as request,
        ):
            manager_cls.return_value.refresh_by_session_token.return_value = (
                self._refresh_result("", success=False)
            )
            flow_cls.return_value.from_existing_credentials.return_value = (
                self._auth_result(original_at)
            )

            with self.assertRaises(chatgpt_team.TeamProtocolError) as caught:
                chatgpt_team._authorized_request(
                    account,
                    method="GET",
                    url=chatgpt_team.ACCOUNTS_CHECK_URL,
                    proxy=None,
                )

        self.assertEqual(caught.exception.error_code, "team_access_token_unavailable")
        self.assertEqual(request.call_count, 1)
        self.assertEqual(account.token, original_at)
        self.assertEqual(account.get_extra()["access_token"], original_at)


class TeamCollectionTests(unittest.TestCase):
    def test_subscription_seat_capacity_is_normalized(self):
        payload = {
            "plan_type": "team",
            "is_active": True,
            "seats_in_use": 4,
            "seats_entitled": 5,
            "seat_capacity": [
                {
                    "type": "default",
                    "paid": 5,
                    "held": 0,
                    "available": 1,
                    "renewal_requested": 5,
                }
            ],
            "assigned": {"default": 4},
        }

        capacity = chatgpt_team.normalize_team_workspace_capacity(payload)

        self.assertEqual(capacity["status"], "known")
        self.assertEqual(capacity["total_seats"], 5)
        self.assertEqual(capacity["used_seats"], 4)
        self.assertEqual(capacity["available_seats"], 1)
        self.assertFalse(capacity["is_full"])
        self.assertEqual(capacity["assigned"], {"default": 4})

    def test_nested_user_shape_is_normalized(self):
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token="owner-at",
        )
        payload = {
            "items": [
                {
                    "user": {
                        "id": "user-1",
                        "email": "member@example.com",
                        "name": "Member",
                        "account_role": "standard-user",
                    },
                    "seat_type": "default",
                    "created_time": 1765000000,
                }
            ],
            "total": 1,
            "limit": 100,
            "offset": 0,
        }
        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            return_value=_response(payload),
        ):
            members = chatgpt_team.list_team_workspace_members(
                account,
                "team-workspace",
            )

        self.assertEqual(len(members), 1)
        self.assertEqual(members[0]["user_id"], "user-1")
        self.assertEqual(members[0]["email"], "member@example.com")
        self.assertEqual(members[0]["role"], "standard-user")
        self.assertEqual(members[0]["seat_type"], "default")
        self.assertEqual(members[0]["joined_at"], "1765000000")

    def test_users_collection_follows_pagination(self):
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token="owner-at",
        )
        first_page = {
            "items": [
                {
                    "id": f"user-{index}",
                    "email": f"user{index}@example.com",
                    "role": "standard-user",
                }
                for index in range(100)
            ],
            "total": 101,
            "limit": 100,
            "offset": 0,
        }
        second_page = {
            "items": [
                {
                    "id": "user-100",
                    "email": "user100@example.com",
                    "role": "standard-user",
                }
            ],
            "total": 101,
            "limit": 100,
            "offset": 100,
        }
        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            side_effect=[_response(first_page), _response(second_page)],
        ) as request:
            members = chatgpt_team.list_team_workspace_members(
                account,
                "team-workspace",
            )

        self.assertEqual(len(members), 101)
        self.assertEqual(request.call_count, 2)

    def test_invite_created_time_is_normalized(self):
        account = DummyAccount(
            account_id=1,
            email="owner@example.com",
            access_token="owner-at",
        )
        payload = {
            "items": [
                {
                    "id": "invite-1",
                    "email_address": "pending@example.com",
                    "role": "standard-user",
                    "status": 2,
                    "seat_type": "default",
                    "created_time": "2026-12-09T09:25:42.770813Z",
                }
            ],
            "total": 1,
        }
        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            return_value=_response(payload),
        ):
            invites = chatgpt_team.list_team_workspace_invites(
                account,
                "team-workspace",
            )

        self.assertEqual(len(invites), 1)
        self.assertEqual(invites[0]["email"], "pending@example.com")
        self.assertEqual(
            invites[0]["invited_at"],
            "2026-12-09T09:25:42.770813Z",
        )


class InviteMembersTests(unittest.TestCase):
    def test_standard_member_is_rejected_before_invitation(self):
        admin = DummyAccount(
            account_id=9,
            email="member@example.com",
            access_token="member-at",
        )
        member = DummyAccount(
            account_id=10,
            email="invitee@example.com",
            access_token="invitee-at",
        )

        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            return_value=_response(
                _accounts_payload(include_team=True, team_role="standard-user")
            ),
        ) as request:
            with self.assertRaises(chatgpt_team.TeamProtocolError) as caught:
                chatgpt_team.invite_team_members(
                    admin,
                    [member],
                    accept_attempts=1,
                    accept_delay_seconds=0,
                )

        self.assertEqual(
            caught.exception.error_code,
            "team_invite_permission_denied",
        )
        self.assertEqual(len(request.call_args_list), 1)

    def test_invite_uses_admin_identity_and_accept_uses_member_identity(self):
        admin = DummyAccount(
            account_id=10,
            email="owner@example.com",
            access_token="owner-at",
        )
        member = DummyAccount(
            account_id=11,
            email="member@example.com",
            access_token="member-at",
        )
        responses = [
            _response(_accounts_payload(include_team=True)),
            _response(_accounts_payload()),
            _response({"invites": [{"email_address": member.email}]}),
            _response({"accepted": True}),
            _response(_accounts_payload(include_team=True)),
        ]

        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            side_effect=responses,
        ) as request:
            result = chatgpt_team.invite_team_members(
                admin,
                [member],
                accept_attempts=1,
                accept_delay_seconds=0,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["success"], 1)
        self.assertEqual(result["members"][0]["email"], member.email)
        self.assertEqual(
            member.get_extra()["plus_check"]["status"],
            "team_active",
        )

        invite_call = request.call_args_list[2]
        accept_call = request.call_args_list[3]
        self.assertEqual(
            invite_call.kwargs["headers"]["Authorization"],
            "Bearer owner-at",
        )
        self.assertEqual(
            invite_call.kwargs["headers"]["ChatGPT-Account-Id"],
            "team-workspace",
        )
        self.assertEqual(
            invite_call.kwargs["json_body"]["email_addresses"],
            ["member@example.com"],
        )
        self.assertEqual(
            accept_call.kwargs["headers"]["Authorization"],
            "Bearer member-at",
        )
        self.assertNotIn(
            "ChatGPT-Account-Id",
            accept_call.kwargs["headers"],
        )
        self.assertIs(
            accept_call.kwargs["json_body"],
            chatgpt_team.NO_JSON_BODY,
        )

    def test_errored_email_is_not_reported_as_accepted(self):
        admin = DummyAccount(
            account_id=20,
            email="owner@example.com",
            access_token="owner-at",
        )
        member = DummyAccount(
            account_id=21,
            email="blocked@example.com",
            access_token="member-at",
        )
        responses = [
            _response(_accounts_payload(include_team=True)),
            _response(_accounts_payload()),
            _response(
                {
                    "invites": [],
                    "errored_emails": [
                        {
                            "email_address": member.email,
                            "message": "workspace invite rejected",
                        }
                    ],
                }
            ),
        ]

        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            side_effect=responses,
        ):
            result = chatgpt_team.invite_team_members(
                admin,
                [member],
                accept_attempts=1,
                accept_delay_seconds=0,
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["failed"], 1)
        self.assertFalse(result["members"][0]["accepted"])
        self.assertIn("workspace invite rejected", result["members"][0]["error"])
        self.assertNotIn("plus_check", member.get_extra())

    def test_already_joined_member_needs_no_invite_or_accept(self):
        admin = DummyAccount(
            account_id=30,
            email="owner@example.com",
            access_token="owner-at",
        )
        member = DummyAccount(
            account_id=31,
            email="already@example.com",
            access_token="member-at",
        )

        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            side_effect=[
                _response(_accounts_payload(include_team=True)),
                _response(_accounts_payload(include_team=True)),
            ],
        ) as request:
            result = chatgpt_team.invite_team_members(
                admin,
                [member],
                accept_attempts=1,
                accept_delay_seconds=0,
            )

        self.assertTrue(result["ok"])
        self.assertTrue(result["members"][0]["already_member"])
        self.assertFalse(result["members"][0]["invited"])
        self.assertFalse(
            any(
                "/invites/accept" in call.args[1]
                for call in request.call_args_list
            )
        )

    def test_accept_is_verified_by_member_accounts_check(self):
        admin = DummyAccount(
            account_id=40,
            email="owner@example.com",
            access_token="owner-at",
        )
        member = DummyAccount(
            account_id=41,
            email="member@example.com",
            access_token="member-at",
        )

        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            side_effect=[
                _response(_accounts_payload(include_team=True)),
                _response(_accounts_payload()),
                _response({"invites": []}),
                _response({"accepted": True}),
                _response(_accounts_payload()),
            ],
        ):
            result = chatgpt_team.invite_team_members(
                admin,
                [member],
                accept_attempts=1,
                accept_delay_seconds=0,
            )

        self.assertFalse(result["members"][0]["accepted"])
        self.assertIn(
            "Workspace was not visible",
            result["members"][0]["error"],
        )

    def test_external_email_invite_stays_pending_without_member_login(self):
        admin = DummyAccount(
            account_id=50,
            email="owner@example.com",
            access_token="owner-at",
        )
        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            side_effect=[
                _response(_accounts_payload(include_team=True)),
                _response(
                    {
                        "invites": [
                            {"email_address": "outsider@example.com"},
                        ]
                    }
                ),
            ],
        ) as request:
            result = chatgpt_team.invite_external_team_members(
                admin,
                ["outsider@example.com"],
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["success"], 1)
        self.assertEqual(result["members"][0]["email"], "outsider@example.com")
        self.assertTrue(result["members"][0]["external"])
        self.assertTrue(result["members"][0]["pending"])
        self.assertFalse(result["members"][0]["accepted"])
        invite_call = request.call_args_list[1]
        self.assertEqual(
            invite_call.kwargs["headers"]["Authorization"],
            "Bearer owner-at",
        )
        self.assertEqual(
            invite_call.kwargs["headers"]["ChatGPT-Account-Id"],
            "team-workspace",
        )
        self.assertEqual(
            invite_call.kwargs["json_body"]["email_addresses"],
            ["outsider@example.com"],
        )

    def test_external_invite_requires_a_matching_response_record(self):
        admin = DummyAccount(
            account_id=51,
            email="owner@example.com",
            access_token="owner-at",
        )
        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            side_effect=[
                _response(_accounts_payload(include_team=True)),
                _response({"invites": []}),
            ],
        ):
            result = chatgpt_team.invite_external_team_members(
                admin,
                ["outsider@example.com"],
            )

        self.assertFalse(result["ok"])
        self.assertFalse(result["members"][0]["pending"])
        self.assertIn("邀请记录", result["members"][0]["error"])


class RemoveMemberTests(unittest.TestCase):
    def test_delete_uses_workspace_header_and_encoded_user_id(self):
        account = DummyAccount(
            account_id=50,
            email="owner@example.com",
            access_token="owner-at",
        )

        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            return_value=_response({}, status_code=204),
        ) as request:
            result = chatgpt_team.remove_team_workspace_member(
                account,
                "team-workspace",
                "user/id",
            )

        self.assertTrue(result["removed"])
        self.assertEqual(result["status_code"], 204)
        self.assertEqual(request.call_args.args[0], "DELETE")
        self.assertEqual(
            request.call_args.args[1],
            "https://chatgpt.com/backend-api/accounts/"
            "team-workspace/users/user%2Fid",
        )
        self.assertEqual(
            request.call_args.kwargs["headers"]["ChatGPT-Account-Id"],
            "team-workspace",
        )
        self.assertEqual(
            request.call_args.kwargs["headers"]["Authorization"],
            "Bearer owner-at",
        )

    def test_403_is_reported_as_a_permission_error(self):
        account = DummyAccount(
            account_id=51,
            email="owner@example.com",
            access_token="owner-at",
        )

        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            return_value=_response(
                {"error": {"message": "not allowed"}},
                status_code=403,
            ),
        ):
            with self.assertRaises(chatgpt_team.TeamProtocolError) as caught:
                chatgpt_team.remove_team_workspace_member(
                    account,
                    "team-workspace",
                    "user-51",
                )

        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(
            caught.exception.error_code,
            "team_member_remove_permission_denied",
        )

    def test_clear_membership_removes_only_the_matching_workspace(self):
        account = DummyAccount(
            account_id=52,
            email="member@example.com",
            access_token="member-at",
            extra={
                "workspace_id": "team-workspace",
                "workspace_account_id": "team-workspace",
                "workspace_name": "Studio Team",
                "chatgpt_team": {
                    "workspace_id": "team-workspace",
                    "role": "standard-user",
                    "status": "active",
                },
                "team_workspace_cache": {
                    "workspace": {"workspace_id": "team-workspace"},
                    "members": [],
                },
                "plus_check": {
                    "status": "team_active",
                    "workspace_account_id": "team-workspace",
                },
                "chatgpt_local": {
                    "subscription": {
                        "plan": "team",
                        "workspace_account_id": "team-workspace",
                        "workspace_name": "Studio Team",
                        "chatgpt_account_id": "team-workspace",
                    }
                },
            },
        )

        result = chatgpt_team.clear_team_membership_from_account(
            account,
            "team-workspace",
        )

        self.assertTrue(result["cleared"])
        extra = account.get_extra()
        self.assertNotIn("chatgpt_team", extra)
        self.assertNotIn("team_workspace_cache", extra)
        self.assertNotIn("plus_check", extra)
        self.assertNotIn("workspace_id", extra)
        self.assertNotIn("workspace_account_id", extra)
        subscription = extra["chatgpt_local"]["subscription"]
        self.assertEqual(subscription["plan"], "unknown")
        self.assertNotIn("workspace_account_id", subscription)
        self.assertNotIn("chatgpt_account_id", subscription)

    def test_clear_membership_leaves_other_workspaces_untouched(self):
        extra = {
            "workspace_id": "team-other",
            "chatgpt_team": {
                "workspace_id": "team-other",
                "role": "owner",
                "status": "active",
            },
            "plus_check": {
                "status": "team_active",
                "workspace_account_id": "team-other",
            },
        }
        account = DummyAccount(
            account_id=53,
            email="owner@example.com",
            access_token="owner-at",
            extra=extra,
        )

        result = chatgpt_team.clear_team_membership_from_account(
            account,
            "team-workspace",
        )

        self.assertFalse(result["cleared"])
        self.assertEqual(account.get_extra()["chatgpt_team"], extra["chatgpt_team"])
        self.assertEqual(account.get_extra()["plus_check"], extra["plus_check"])


class UpdateMemberRoleTests(unittest.TestCase):
    def test_owner_role_is_sent_as_account_owner(self):
        account = DummyAccount(
            account_id=61,
            email="owner@example.com",
            access_token="owner-at",
        )
        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            return_value=_response({"ok": True}),
        ) as request:
            result = chatgpt_team.update_team_workspace_member_role(
                account,
                "team-workspace",
                "member-user",
                "owner",
            )

        self.assertTrue(result["updated"])
        self.assertEqual(result["role"], "account-owner")
        self.assertEqual(request.call_args.args[0], "PATCH")
        self.assertIn(
            "/accounts/team-workspace/users/member-user",
            request.call_args.args[1],
        )
        self.assertEqual(
            request.call_args.kwargs["json_body"],
            {"role": "account-owner"},
        )

    def test_permission_error_is_mapped(self):
        account = DummyAccount(
            account_id=62,
            email="owner@example.com",
            access_token="owner-at",
        )
        with mock.patch.object(
            chatgpt_team,
            "_request_json",
            return_value=_response(
                {"error": {"message": "not allowed"}},
                status_code=403,
            ),
        ):
            with self.assertRaises(chatgpt_team.TeamProtocolError) as caught:
                chatgpt_team.update_team_workspace_member_role(
                    account,
                    "team-workspace",
                    "member-user",
                    "owner",
                )

        self.assertEqual(
            caught.exception.error_code,
            "team_member_role_permission_denied",
        )
        self.assertEqual(caught.exception.status_code, 403)

    def test_unknown_role_is_rejected_before_request(self):
        account = DummyAccount(
            account_id=63,
            email="owner@example.com",
            access_token="owner-at",
        )
        with mock.patch.object(chatgpt_team, "_request_json") as request:
            with self.assertRaises(chatgpt_team.TeamProtocolError) as caught:
                chatgpt_team.update_team_workspace_member_role(
                    account,
                    "team-workspace",
                    "member-user",
                    "super-user",
                )

        self.assertEqual(caught.exception.error_code, "team_member_role_invalid")
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
