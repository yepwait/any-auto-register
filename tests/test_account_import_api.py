"""账号导入接口：多行、2FA 落库和错误明细。"""

import json
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, delete, select

from core.db import AccountModel, engine
from services.chatgpt_account_state import (
    TWO_FACTOR_STATUS_BOUND,
    account_two_factor_state,
)


TOTP_SECRET = "JBSWY3DPEHPK3PXP"
ACCESS_TOKEN_VALUE = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJkZW1vIn0.signature"
REFRESH_TOKEN_VALUE = "v1.fake-refresh-token"


class AccountImportApiTests(unittest.TestCase):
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

    def _row(self, email):
        with Session(engine) as session:
            return session.exec(
                select(AccountModel).where(AccountModel.email == email)
            ).first()

    def test_multiline_import_persists_totp_and_tokens(self):
        response = self.client.post(
            "/accounts/import",
            json={
                "platform": "chatgpt",
                "lines": [
                    f"import-a@example.invalid----pw-a----{TOTP_SECRET}",
                    "",
                    (
                        "import-b@example.invalid----pw-b----"
                        f"{TOTP_SECRET}----{ACCESS_TOKEN_VALUE}----{REFRESH_TOKEN_VALUE}"
                    ),
                ],
            },
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["created"], 2)
        self.assertEqual(body["failed"], 0)
        self.assertEqual(body["skipped"], [])

        first = self._row("import-a@example.invalid")
        second = self._row("import-b@example.invalid")
        first_extra = first.get_extra()
        second_extra = second.get_extra()

        self.assertEqual(first.password, "pw-a")
        self.assertEqual(first_extra["totp_secret"], TOTP_SECRET)
        self.assertEqual(account_two_factor_state(first), TWO_FACTOR_STATUS_BOUND)
        self.assertEqual(first.token, "")

        self.assertEqual(second.password, "pw-b")
        self.assertEqual(second_extra["totp_secret"], TOTP_SECRET)
        self.assertEqual(second_extra["access_token"], ACCESS_TOKEN_VALUE)
        self.assertEqual(second_extra["refresh_token"], REFRESH_TOKEN_VALUE)
        self.assertEqual(second.token, ACCESS_TOKEN_VALUE)

    def test_json_account_persists_credentials_uid_and_metadata(self):
        metadata = {
            "signup": "email",
            "oai_did": "device-demo",
            "plus_1m_free": False,
            "promo": [],
            "impersonate": "chrome151",
            "i_seesion": "12345678",
            "Acode": "52",
        }
        data = {
            "email": "json@example.invalid",
            "password": "pw-json",
            "2fa": TOTP_SECRET,
            "phone": "0123456789",
            "chatgpt_account_id": "uid-demo",
            "access_token": ACCESS_TOKEN_VALUE,
            "refresh_token": REFRESH_TOKEN_VALUE,
            "id_token": "id-demo",
            **metadata,
        }
        line = json.dumps(data, separators=(",", ":"))
        response = self.client.post(
            "/accounts/import", json={"platform": "chatgpt", "lines": [line]}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["created"], 1)
        row = self._row(data["email"])
        self.assertEqual(row.password, data["password"])
        self.assertEqual(row.user_id, data["chatgpt_account_id"])
        self.assertEqual(row.token, ACCESS_TOKEN_VALUE)
        self.assertEqual(account_two_factor_state(row), TWO_FACTOR_STATUS_BOUND)
        extra = row.get_extra()
        self.assertEqual(extra["totp_secret"], TOTP_SECRET)
        self.assertEqual(extra["phone_number"], data["phone"])
        for key in ("chatgpt_account_id", "access_token", "refresh_token", "id_token", *metadata):
            self.assertEqual(extra[key], data[key])
        self.assertNotIn("password", extra)
        self.assertNotIn("2fa", extra)

    def test_json_and_legacy_lines_share_deduplication_and_line_numbers(self):
        line = json.dumps({"email": "mixed@example.invalid", "password": "pw-json"})
        lines = [line, "", line[:-1], "MIXED@example.invalid----pw", "other@example.invalid pw"]
        response = self.client.post(
            "/accounts/import", json={"platform": "chatgpt", "lines": lines}
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["created"], 2)
        self.assertEqual(body["failed"], 1)
        self.assertEqual(body["errors"][0]["line"], 3)
        self.assertIn("JSON", body["errors"][0]["message"])
        self.assertNotIn("pw-json", response.text)
        self.assertEqual(body["skipped"][0]["line"], 4)

    def test_duplicate_email_is_skipped_instead_of_created_again(self):
        line = f"duplicate@example.invalid----pw----{TOTP_SECRET}"
        first = self.client.post(
            "/accounts/import", json={"platform": "chatgpt", "lines": [line]}
        )
        second = self.client.post(
            "/accounts/import", json={"platform": "chatgpt", "lines": [line]}
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["created"], 1)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["created"], 0)
        self.assertEqual(second.json()["skipped"][0]["line"], 1)
        self.assertEqual(second.json()["skipped"][0]["message"], "账号已存在")

        with Session(engine) as session:
            count = len(
                session.exec(
                    select(AccountModel).where(
                        AccountModel.email == "duplicate@example.invalid"
                    )
                ).all()
            )
        self.assertEqual(count, 1)

    def test_mixed_lines_report_success_error_and_skip(self):
        valid_line = f"mixed@example.invalid----pw----{TOTP_SECRET}"
        response = self.client.post(
            "/accounts/import",
            json={
                "platform": "chatgpt",
                "lines": [valid_line, "broken-line", valid_line],
            },
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["created"], 1)
        self.assertEqual(body["failed"], 1)
        self.assertEqual(body["errors"], [{"line": 2, "message": "格式错误，至少需要 邮箱 密码"}])
        self.assertEqual(body["skipped"][0]["line"], 3)


if __name__ == "__main__":
    unittest.main()
