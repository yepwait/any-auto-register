import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from api.accounts import router
from core.db import AccountModel, get_session


class AccountQualityApiTests(unittest.TestCase):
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

    def _add_account(self, email, extra=None):
        with Session(self.engine) as session:
            account = AccountModel(
                platform="chatgpt",
                email=email,
                password="pw",
                status="registered",
            )
            account.set_extra(extra or {})
            session.add(account)
            session.commit()
            session.refresh(account)
            return account.id

    def _list_ids(self, quality_status):
        response = self.client.get(
            "/api/accounts",
            params={
                "platform": "chatgpt",
                "quality_status": quality_status,
                "page_size": 100,
            },
        )
        self.assertEqual(response.status_code, 200)
        return {item["id"] for item in response.json()["items"]}

    def test_mark_persists_and_filters_degraded_and_rate_limited(self):
        degraded_id = self._add_account("degraded@example.com")
        limited_id = self._add_account("limited@example.com")
        both_id = self._add_account("both@example.com")
        normal_id = self._add_account("normal@example.com")
        unmarked_id = self._add_account("unmarked@example.com")

        for account_id, status in (
            (degraded_id, "degraded"),
            (limited_id, "rate_limited"),
            (both_id, "both"),
            (normal_id, "normal"),
        ):
            response = self.client.post(
                "/api/accounts/quality-mark",
                json={"account_ids": [account_id], "mark_status": status},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["updated"], 1)

        self.assertEqual(self._list_ids("degraded"), {degraded_id, both_id})
        self.assertEqual(self._list_ids("rate_limited"), {limited_id, both_id})
        self.assertEqual(self._list_ids("both"), {both_id})
        self.assertEqual(self._list_ids("normal"), {normal_id})
        self.assertEqual(self._list_ids("unmarked"), {unmarked_id})

        with Session(self.engine) as session:
            account = session.get(AccountModel, degraded_id)
            mark = account.get_extra()["chatgpt_quality_mark"]
            self.assertEqual(mark["status"], "degraded")
            self.assertTrue(mark["marked_at"])

    def test_bulk_mark_respects_current_quality_filter(self):
        degraded_id = self._add_account("degraded@example.com")
        both_id = self._add_account("both@example.com")
        normal_id = self._add_account("normal@example.com")
        unmarked_id = self._add_account("unmarked@example.com")

        with Session(self.engine) as session:
            for account_id, status in (
                (degraded_id, "degraded"),
                (both_id, "both"),
                (normal_id, "normal"),
            ):
                account = session.get(AccountModel, account_id)
                extra = account.get_extra()
                extra["chatgpt_quality_mark"] = {"status": status}
                account.set_extra(extra)
                session.add(account)
            session.commit()

        response = self.client.post(
            "/api/accounts/quality-mark",
            json={
                "all_filtered": True,
                "quality_status": "degraded",
                "mark_status": "rate_limited",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["updated"], 2)
        self.assertEqual(self._list_ids("rate_limited"), {degraded_id, both_id})
        self.assertEqual(self._list_ids("normal"), {normal_id})
        self.assertEqual(self._list_ids("unmarked"), {unmarked_id})

    def test_clear_mark_removes_extra_key(self):
        account_id = self._add_account(
            "clear@example.com",
            {"chatgpt_quality_mark": {"status": "both"}},
        )

        response = self.client.post(
            "/api/accounts/quality-mark",
            json={"account_ids": [account_id], "mark_status": "unmarked"},
        )

        self.assertEqual(response.status_code, 200)
        with Session(self.engine) as session:
            account = session.get(AccountModel, account_id)
            self.assertNotIn("chatgpt_quality_mark", account.get_extra())
        self.assertEqual(self._list_ids("unmarked"), {account_id})

    def test_rejects_unknown_mark_status(self):
        account_id = self._add_account("invalid@example.com")
        response = self.client.post(
            "/api/accounts/quality-mark",
            json={"account_ids": [account_id], "mark_status": "slow"},
        )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
