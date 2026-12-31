import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from api.accounts import router
from core.db import AccountModel, get_session


class AccountSmsVerificationApiTests(unittest.TestCase):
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

    def _add_account(self, email, *, platform="chatgpt", extra=None):
        with Session(self.engine) as session:
            account = AccountModel(
                platform=platform,
                email=email,
                password="pw",
                status="registered",
            )
            account.set_extra(extra or {})
            session.add(account)
            session.commit()
            session.refresh(account)
            return account.id

    def _extra(self, account_id):
        with Session(self.engine) as session:
            account = session.get(AccountModel, account_id)
            return account.get_extra()

    def _list_ids(self, sms_verified):
        response = self.client.get(
            "/api/accounts",
            params={
                "platform": "chatgpt",
                "sms_verified": sms_verified,
                "page_size": 100,
            },
        )
        self.assertEqual(response.status_code, 200)
        return {item["id"] for item in response.json()["items"]}

    def test_patch_sets_and_clears_manual_sms_verification(self):
        account_id = self._add_account("manual@example.com")
        self.assertEqual(self._list_ids("false"), {account_id})

        response = self.client.patch(
            f"/api/accounts/{account_id}",
            json={"sms_verified": True},
        )
        self.assertEqual(response.status_code, 200)
        record = self._extra(account_id)["sms_verification"]
        self.assertTrue(record["verified"])
        self.assertTrue(record["manual"])
        self.assertEqual(record["source"], "manual")
        self.assertTrue(record["at"])
        self.assertEqual(self._list_ids("true"), {account_id})
        self.assertEqual(self._list_ids("false"), set())

        response = self.client.patch(
            f"/api/accounts/{account_id}",
            json={"sms_verified": False},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("sms_verification", self._extra(account_id))
        self.assertEqual(self._list_ids("false"), {account_id})

    def test_patch_rejects_non_chatgpt_sms_update(self):
        account_id = self._add_account("other@example.com", platform="other")
        response = self.client.patch(
            f"/api/accounts/{account_id}",
            json={"sms_verified": True},
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("sms_verification", self._extra(account_id))

    def test_batch_mark_and_clear_selected_accounts(self):
        first_id = self._add_account("first@example.com")
        second_id = self._add_account("second@example.com")
        other_id = self._add_account("other@example.com", platform="other")

        response = self.client.post(
            "/api/accounts/sms-verification-mark",
            json={"account_ids": [first_id, second_id], "verified": True},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["matched"], 2)
        self.assertEqual(body["updated"], 2)
        self.assertEqual(self._list_ids("true"), {first_id, second_id})

        response = self.client.post(
            "/api/accounts/sms-verification-mark",
            json={"account_ids": [first_id, second_id, other_id], "verified": False},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["updated"], 2)
        self.assertEqual(body["not_found"], [other_id])
        self.assertEqual(self._list_ids("false"), {first_id, second_id})

    def test_batch_all_filtered_respects_sms_filter(self):
        unverified_id = self._add_account("unverified@example.com")
        real_at = "2026-01-01T00:00:00+00:00"
        real_id = self._add_account(
            "real@example.com",
            extra={
                "sms_verification": {
                    "used": True,
                    "verified": True,
                    "country": "52",
                    "at": real_at,
                }
            },
        )

        response = self.client.post(
            "/api/accounts/sms-verification-mark",
            json={
                "all_filtered": True,
                "sms_verified": "false",
                "verified": True,
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["matched"], 1)
        self.assertEqual(body["updated"], 1)
        self.assertEqual(self._list_ids("true"), {unverified_id, real_id})
        self.assertTrue(self._extra(unverified_id)["sms_verification"]["manual"])
        self.assertNotIn("manual", self._extra(real_id)["sms_verification"])
        self.assertEqual(self._extra(real_id)["sms_verification"]["at"], real_at)

    def test_marking_already_verified_keeps_real_record(self):
        real_at = "2026-01-01T00:00:00+00:00"
        account_id = self._add_account(
            "keep@example.com",
            extra={
                "sms_verification": {
                    "used": True,
                    "verified": True,
                    "country": "1",
                    "at": real_at,
                }
            },
        )

        response = self.client.post(
            "/api/accounts/sms-verification-mark",
            json={"account_ids": [account_id], "verified": True},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["updated"], 0)
        self.assertEqual(body["unchanged"], 1)
        record = self._extra(account_id)["sms_verification"]
        self.assertNotIn("manual", record)
        self.assertEqual(record["at"], real_at)
        self.assertEqual(record["country"], "1")

    def test_rejects_missing_selection(self):
        response = self.client.post(
            "/api/accounts/sms-verification-mark",
            json={"verified": True},
        )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
