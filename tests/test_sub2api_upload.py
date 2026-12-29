import base64
import json
import unittest
from unittest import mock

from platforms.chatgpt.sub2api_upload import (
    _build_sub2api_account_payload,
    _list_active_sub2api_proxy_ids,
    upload_to_sub2api,
)

EMAIL = "demo@example.com"


def _jwt(claims: dict) -> str:
    def encode(value: dict) -> str:
        raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    return f"{encode({'alg': 'none'})}.{encode(claims)}.signature"


class _Account:
    email = EMAIL
    access_token = _jwt({
        "exp": 1900000000,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "acct-1",
            "chatgpt_user_id": "user-1",
            "chatgpt_plan_type": "free",
        },
    })
    refresh_token = "rt-1"
    id_token = _jwt({
        "https://api.openai.com/auth": {
            "chatgpt_plan_type": "free",
            "chatgpt_account_id": "acct-1",
            "chatgpt_user_id": "user-1",
            "organization_id": "org-1",
        },
    })
    client_id = "client-1"
    extra = {
        "plan_type": "team",
        "plus_check": {"plan": "team", "workspace_plan_type": "Business"},
    }


def _response(status: int, payload: dict | None = None) -> mock.Mock:
    response = mock.Mock()
    response.status_code = status
    response.json.return_value = payload or {"code": 0, "message": "ok", "data": {}}
    response.text = ""
    return response


class Sub2ApiPayloadTests(unittest.TestCase):
    def test_payload_uses_local_team_plan_instead_of_id_token_free(self):
        payload = _build_sub2api_account_payload(_Account(), group_ids=[2])

        self.assertEqual(payload["credentials"]["plan_type"], "team")
        self.assertEqual(payload["credentials"]["email"], EMAIL)
        self.assertEqual(payload["group_ids"], [2])

    def test_payload_falls_back_to_display_name_mapping(self):
        account = _Account()
        account.extra = {"plan_type": "Business"}

        payload = _build_sub2api_account_payload(account, group_ids=[2])

        self.assertEqual(payload["credentials"]["plan_type"], "team")


class _PlanAccount:
    email = EMAIL
    refresh_token = "rt-1"
    client_id = "client-1"

    def __init__(self, *, id_plan="", access_plan="", extra=None):
        auth = {
            "chatgpt_account_id": "acct-1",
            "chatgpt_user_id": "user-1",
        }
        self.access_token = _jwt(
            {
                "exp": 1900000000,
                "https://api.openai.com/auth": {
                    **auth,
                    "chatgpt_plan_type": access_plan,
                },
            }
        )
        self.id_token = _jwt(
            {
                "https://api.openai.com/auth": {
                    **auth,
                    "chatgpt_plan_type": id_plan,
                }
            }
        )
        self.extra = dict(extra or {})


class Sub2ApiPlanTypeTests(unittest.TestCase):
    def test_payload_preserves_business_prolite_from_jwt_only(self):
        accounts = [
            _PlanAccount(id_plan="self_serve_business_prolite"),
            _PlanAccount(access_plan="self_serve_business_prolite"),
        ]
        for index, account in enumerate(accounts):
            with self.subTest(index=index):
                payload = _build_sub2api_account_payload(account, group_ids=[2])
                self.assertEqual(
                    payload["credentials"]["plan_type"],
                    "self_serve_business_prolite",
                )

    def test_payload_preserves_business_prolite_over_generic_team(self):
        sources = [
            {
                "plan_type": "team",
                "plus_check": {
                    "plan": "team",
                    "workspace_plan_type": "self_serve_business_prolite",
                },
            },
            {
                "plan_type": "team",
                "chatgpt_team": {"plan": "team", "plan_type": "team"},
                "chatgpt_local": {
                    "subscription": {
                        "plan": "team",
                        "workspace_plan_type": "self_serve_business_prolite",
                    }
                },
            },
            {"plan_type": "team", "workspace_plan_type": "self_serve_business_prolite"},
        ]
        for extra in sources:
            with self.subTest(extra=extra):
                payload = _build_sub2api_account_payload(
                    _PlanAccount(id_plan="free", access_plan="free", extra=extra),
                    group_ids=[2],
                )
                self.assertEqual(
                    payload["credentials"]["plan_type"],
                    "self_serve_business_prolite",
                )

    def test_payload_preserves_business_prolite_when_local_plan_is_team(self):
        account = _PlanAccount(
            id_plan="free",
            extra={
                "chatgpt_local": {
                    "subscription": {
                        "plan": "team",
                        "workspace_plan_type": "self_serve_business_prolite",
                    }
                }
            },
        )

        payload = _build_sub2api_account_payload(account, group_ids=[2])

        self.assertEqual(
            payload["credentials"]["plan_type"],
            "self_serve_business_prolite",
        )

    def test_payload_prefers_team_over_historical_free(self):
        accounts = [
            _PlanAccount(
                id_plan="free",
                extra={
                    "plus_check": {"plan": "free"},
                    "chatgpt_team": {"plan_type": "team"},
                },
            ),
            _PlanAccount(
                id_plan="free",
                extra={
                    "plus_check": {"plan": "free"},
                    "chatgpt_local": {"subscription": {"plan": "team"}},
                },
            ),
            _PlanAccount(
                id_plan="team",
                extra={"plus_check": {"plan": "free"}},
            ),
        ]
        for index, account in enumerate(accounts):
            with self.subTest(index=index):
                payload = _build_sub2api_account_payload(account, group_ids=[2])
                self.assertEqual(payload["credentials"]["plan_type"], "team")

    def test_payload_preserves_business_prolite_with_historical_free_and_team(self):
        account = _PlanAccount(
            id_plan="self_serve_business_prolite",
            extra={
                "plus_check": {"plan": "free"},
                "chatgpt_local": {"subscription": {"plan": "team"}},
            },
        )

        payload = _build_sub2api_account_payload(account, group_ids=[2])

        self.assertEqual(
            payload["credentials"]["plan_type"],
            "self_serve_business_prolite",
        )

    def test_payload_normalizes_other_plan_types(self):
        cases = [
            ("team", "team"),
            ("business", "team"),
            ("chatgptbusinessplan", "team"),
            ("self_serve_business_xxx", "team"),
            ("  SELF_SERVE_BUSINESS_PROLITE  ", "self_serve_business_prolite"),
            ("plus", "plus"),
            ("chatgptplusplan", "plus"),
            ("pro", "pro"),
            ("chatgptproplan", "pro"),
            ("free", "free"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                payload = _build_sub2api_account_payload(
                    _PlanAccount(id_plan="free", extra={"plan_type": raw}),
                    group_ids=[2],
                )
                self.assertEqual(payload["credentials"]["plan_type"], expected)

    def test_payload_falls_back_to_free_for_unknown_plan(self):
        payload = _build_sub2api_account_payload(
            _PlanAccount(id_plan="free", extra={}),
            group_ids=[2],
        )

        self.assertEqual(payload["credentials"]["plan_type"], "free")


class Sub2ApiUploadTests(unittest.TestCase):
    def test_existing_account_update_preserves_business_prolite(self):
        with (
            mock.patch(
                "platforms.chatgpt.sub2api_upload._find_existing_sub2api_accounts",
                return_value=[{"id": 848, "name": EMAIL, "proxy_id": 7}],
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.put",
                return_value=_response(200),
            ) as put_mock,
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.post",
                return_value=_response(200),
            ),
        ):
            ok, _message = upload_to_sub2api(
                _PlanAccount(id_plan="self_serve_business_prolite"),
                api_url="http://sub2api.local",
                api_key="test-key",
                group_ids=[2],
            )

        self.assertTrue(ok)
        put_mock.assert_called_once()
        self.assertTrue(
            put_mock.call_args.args[0].endswith("/api/v1/admin/accounts/848")
        )
        body = put_mock.call_args.kwargs["json"]
        self.assertEqual(
            body["credentials"]["plan_type"],
            "self_serve_business_prolite",
        )

    def test_active_proxy_ids_come_from_sub2api_proxy_list(self):
        with mock.patch(
            "platforms.chatgpt.sub2api_upload.cffi_requests.get",
            return_value=_response(
                200,
                {
                    "code": 0,
                    "message": "success",
                    "data": {
                        "items": [
                            {"id": 6, "name": "webshare", "status": "active"},
                            {"id": 7, "name": "webshare2", "status": "active"},
                            {"id": 8, "name": "default", "status": "inactive"},
                        ]
                    },
                },
            ),
        ) as get_mock:
            proxy_ids = _list_active_sub2api_proxy_ids(
                "http://sub2api.local", "key"
            )

        self.assertEqual(proxy_ids, [6, 7])
        self.assertIn("/api/v1/admin/proxies", get_mock.call_args.args[0])

    def test_existing_account_is_updated_instead_of_created(self):
        with (
            mock.patch(
                "platforms.chatgpt.sub2api_upload._find_existing_sub2api_accounts",
                return_value=[{"id": 848, "name": EMAIL}],
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload._pick_random_sub2api_proxy_id",
                return_value=None,
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.put",
                return_value=_response(200),
            ) as put_mock,
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.post",
                return_value=_response(200),
            ) as post_mock,
        ):
            ok, message = upload_to_sub2api(
                _Account(),
                api_url="http://sub2api.local",
                api_key="test-key",
                group_ids=[2],
            )

        self.assertTrue(ok)
        self.assertIn("更新成功", message)
        post_mock.assert_called_once()
        self.assertIn("/schedulable", post_mock.call_args.args[0])
        self.assertEqual(post_mock.call_args.kwargs["json"], {"schedulable": True})
        put_mock.assert_called_once()
        body = put_mock.call_args.kwargs["json"]
        self.assertEqual(body["credentials"]["plan_type"], "team")
        self.assertNotIn("group_ids", body)
        self.assertNotIn("priority", body)
        self.assertNotIn("concurrency", body)

    def test_missing_account_is_created(self):
        with (
            mock.patch(
                "platforms.chatgpt.sub2api_upload._find_existing_sub2api_accounts",
                return_value=[],
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload._pick_random_sub2api_proxy_id",
                return_value=None,
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.put",
            ) as put_mock,
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.post",
                return_value=_response(201),
            ) as post_mock,
        ):
            ok, message = upload_to_sub2api(
                _Account(),
                api_url="http://sub2api.local",
                api_key="test-key",
                group_ids=[2],
            )

        self.assertTrue(ok)
        self.assertEqual(message, "上传成功")
        put_mock.assert_not_called()
        post_mock.assert_called_once()
        body = post_mock.call_args.kwargs["json"]
        self.assertEqual(body["group_ids"], [2])
        self.assertEqual(body["priority"], 1)
        self.assertEqual(body["concurrency"], 10)

    def test_existing_error_account_is_reset_after_credential_update(self):
        with (
            mock.patch(
                "platforms.chatgpt.sub2api_upload._find_existing_sub2api_accounts",
                return_value=[
                    {
                        "id": 848,
                        "name": EMAIL,
                        "status": "error",
                        "error_message": "Token revoked (401)",
                    }
                ],
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload._pick_random_sub2api_proxy_id",
                return_value=None,
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.put",
                return_value=_response(200),
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.post",
                side_effect=[_response(200), _response(200)],
            ) as post_mock,
        ):
            ok, message = upload_to_sub2api(
                _Account(),
                api_url="http://sub2api.local",
                api_key="test-key",
                group_ids=[2],
            )

        self.assertTrue(ok)
        self.assertIn("已重置错误状态", message)
        self.assertEqual(post_mock.call_count, 2)
        self.assertIn("/recover-state", post_mock.call_args_list[0].args[0])
        self.assertEqual(
            post_mock.call_args_list[1].kwargs["json"], {"schedulable": True}
        )

    def test_new_account_gets_random_active_proxy(self):
        with (
            mock.patch(
                "platforms.chatgpt.sub2api_upload._find_existing_sub2api_accounts",
                return_value=[],
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload._pick_random_sub2api_proxy_id",
                return_value=7,
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.post",
                return_value=_response(201),
            ) as post_mock,
        ):
            ok, message = upload_to_sub2api(
                _Account(),
                api_url="http://sub2api.local",
                api_key="test-key",
                group_ids=[2],
            )

        self.assertTrue(ok)
        self.assertEqual(message, "上传成功")
        body = post_mock.call_args.kwargs["json"]
        self.assertEqual(body["proxy_id"], 7)

    def test_existing_account_without_proxy_gets_random_proxy(self):
        with (
            mock.patch(
                "platforms.chatgpt.sub2api_upload._find_existing_sub2api_accounts",
                return_value=[{"id": 848, "name": EMAIL, "proxy_id": None}],
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload._pick_random_sub2api_proxy_id",
                return_value=6,
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.put",
                return_value=_response(200),
            ) as put_mock,
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.post",
                return_value=_response(200),
            ),
        ):
            ok, _message = upload_to_sub2api(
                _Account(),
                api_url="http://sub2api.local",
                api_key="test-key",
                group_ids=[2],
            )

        self.assertTrue(ok)
        self.assertEqual(put_mock.call_args.kwargs["json"]["proxy_id"], 6)

    def test_existing_account_keeps_assigned_proxy(self):
        with (
            mock.patch(
                "platforms.chatgpt.sub2api_upload._find_existing_sub2api_accounts",
                return_value=[{"id": 848, "name": EMAIL, "proxy_id": 7}],
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload._pick_random_sub2api_proxy_id",
            ) as pick_mock,
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.put",
                return_value=_response(200),
            ) as put_mock,
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.post",
                return_value=_response(200),
            ),
        ):
            ok, _message = upload_to_sub2api(
                _Account(),
                api_url="http://sub2api.local",
                api_key="test-key",
                group_ids=[2],
            )

        self.assertTrue(ok)
        pick_mock.assert_not_called()
        self.assertNotIn("proxy_id", put_mock.call_args.kwargs["json"])

    def test_proxy_lookup_failure_does_not_block_upload(self):
        with (
            mock.patch(
                "platforms.chatgpt.sub2api_upload._find_existing_sub2api_accounts",
                return_value=[],
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload._pick_random_sub2api_proxy_id",
                return_value=None,
            ),
            mock.patch(
                "platforms.chatgpt.sub2api_upload.cffi_requests.post",
                return_value=_response(201),
            ) as post_mock,
        ):
            ok, message = upload_to_sub2api(
                _Account(),
                api_url="http://sub2api.local",
                api_key="test-key",
                group_ids=[2],
            )

        self.assertTrue(ok)
        self.assertEqual(message, "上传成功")
        self.assertNotIn("proxy_id", post_mock.call_args.kwargs["json"])


if __name__ == "__main__":
    unittest.main()
