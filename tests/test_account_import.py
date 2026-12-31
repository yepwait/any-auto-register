"""账号文本导入解析：账号商格式、2FA 和项目导出格式。"""

import json
import unittest
from dataclasses import asdict

from services.account_import import AccountImportError, parse_account_line


TOTP_SECRET = "JBSWY3DPEHPK3PXP"
ACCESS_TOKEN_VALUE = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJkZW1vIn0.signature"
REFRESH_TOKEN_VALUE = "v1.fake-refresh-token"


class SeparatedAccountLineTests(unittest.TestCase):
    def test_three_columns_keep_totp(self):
        parsed = parse_account_line(
            f"demo@example.invalid----pw-demo----{TOTP_SECRET}", platform="chatgpt"
        )
        payload = asdict(parsed)

        self.assertEqual(parsed.email, "demo@example.invalid")
        self.assertIn("pw-demo", payload.values())
        self.assertEqual(parsed.totp_secret, TOTP_SECRET)

    def test_otpauth_uri_is_reduced_to_secret(self):
        uri = (
            "otpauth://totp/ChatGPT:demo%40example.invalid"
            f"?secret={TOTP_SECRET}&issuer=ChatGPT"
        )

        parsed = parse_account_line(
            f"demo@example.invalid----pw-demo----{uri}", platform="chatgpt"
        )

        self.assertEqual(parsed.totp_secret, TOTP_SECRET)

    def test_numeric_totp_is_not_mistaken_for_a_phone_number(self):
        parsed = parse_account_line(
            "demo@example.invalid----pw-demo----223344556677", platform="chatgpt"
        )

        self.assertEqual(parsed.totp_secret, "223344556677")
        self.assertNotIn("phone_number", parsed.extra)

    def test_phone_number_is_kept_when_it_is_not_a_totp_secret(self):
        parsed = parse_account_line(
            "demo@example.invalid----pw-demo----+8613800000000", platform="chatgpt"
        )

        self.assertEqual(parsed.totp_secret, "")
        self.assertEqual(parsed.extra["phone_number"], "+8613800000000")

    def test_third_column_can_be_an_access_or_refresh_token(self):
        access = parse_account_line(
            f"demo@example.invalid----pw-demo----{ACCESS_TOKEN_VALUE}",
            platform="chatgpt",
        )
        refresh = parse_account_line(
            f"demo@example.invalid----pw-demo----{REFRESH_TOKEN_VALUE}",
            platform="chatgpt",
        )

        self.assertEqual(access.access_token, ACCESS_TOKEN_VALUE)
        self.assertEqual(access.totp_secret, "")
        self.assertEqual(refresh.refresh_token, REFRESH_TOKEN_VALUE)
        self.assertEqual(refresh.totp_secret, "")

    def test_four_column_exports_keep_totp_and_the_fourth_field(self):
        with_access = parse_account_line(
            f"demo@example.invalid----pw-demo----{TOTP_SECRET}----{ACCESS_TOKEN_VALUE}",
            platform="chatgpt",
        )
        with_refresh = parse_account_line(
            f"demo@example.invalid----pw-demo----{TOTP_SECRET}----{REFRESH_TOKEN_VALUE}",
            platform="chatgpt",
        )
        with_phone = parse_account_line(
            f"demo@example.invalid----pw-demo----{TOTP_SECRET}----+8613800000000",
            platform="chatgpt",
        )

        self.assertEqual(with_access.totp_secret, TOTP_SECRET)
        self.assertEqual(with_access.access_token, ACCESS_TOKEN_VALUE)
        self.assertEqual(with_refresh.totp_secret, TOTP_SECRET)
        self.assertEqual(with_refresh.refresh_token, REFRESH_TOKEN_VALUE)
        self.assertEqual(with_phone.totp_secret, TOTP_SECRET)
        self.assertEqual(with_phone.extra["phone_number"], "+8613800000000")

    def test_five_column_export_keeps_totp_and_both_tokens(self):
        parsed = parse_account_line(
            f"demo@example.invalid----pw-demo----{TOTP_SECRET}----{ACCESS_TOKEN_VALUE}----{REFRESH_TOKEN_VALUE}",
            platform="chatgpt",
        )

        self.assertEqual(parsed.totp_secret, TOTP_SECRET)
        self.assertEqual(parsed.access_token, ACCESS_TOKEN_VALUE)
        self.assertEqual(parsed.refresh_token, REFRESH_TOKEN_VALUE)

    def test_empty_third_column_does_not_create_a_secret(self):
        parsed = parse_account_line(
            "demo@example.invalid----pw-demo----", platform="chatgpt"
        )

        self.assertEqual(parsed.totp_secret, "")

    def test_invalid_totp_is_rejected(self):
        with self.assertRaises(AccountImportError):
            parse_account_line(
                "demo@example.invalid----pw-demo----not-a-totp-secret",
                platform="chatgpt",
            )

    def test_short_line_is_rejected(self):
        with self.assertRaises(AccountImportError):
            parse_account_line("demo@example.invalid", platform="chatgpt")

    def test_non_chatgpt_platform_keeps_the_old_cashier_column(self):
        parsed = parse_account_line(
            "demo@example.invalid----pw-demo----https://pay.example.invalid/checkout",
            platform="cursor",
        )

        self.assertEqual(parsed.cashier_url, "https://pay.example.invalid/checkout")
        self.assertEqual(parsed.totp_secret, "")


class JsonAccountLineTests(unittest.TestCase):
    def test_json_takes_priority_over_delimiters_and_preserves_password(self):
        data = {
            "email": "  demo+json@example.invalid  ",
            "password": "  pw----with spaces  ",
            "2fa": TOTP_SECRET.lower(),
            "phone": "0123456789",
        }
        parsed = parse_account_line(json.dumps(data), platform="chatgpt")

        self.assertEqual(parsed.email, "demo+json@example.invalid")
        self.assertEqual(parsed.password, data["password"])
        self.assertEqual(parsed.totp_secret, TOTP_SECRET)
        self.assertEqual(parsed.extra, {"phone_number": data["phone"]})

    def test_invalid_json_fields_are_reported_without_echoing_values(self):
        data = {"email": "a@example.invalid", "password": "pw-demo"}
        for invalid in (
            {"email": " "}, {"password": " "}, {"2fa": "invalid!"}, {"access_token": []},
        ):
            with self.subTest(field=next(iter(invalid))):
                with self.assertRaises(AccountImportError) as error:
                    parse_account_line(json.dumps({**data, **invalid}), platform="chatgpt")
                self.assertNotIn("pw-demo", str(error.exception))


class LegacyAccountLineTests(unittest.TestCase):
    def test_space_separated_json_extra_is_preserved(self):
        extra = {"totp_secret": TOTP_SECRET, "phone_number": "+8613800000000"}
        parsed = parse_account_line(
            f"demo@example.invalid pw-demo {json.dumps(extra)}"
        )

        self.assertEqual(parsed.email, "demo@example.invalid")
        self.assertEqual(parsed.extra["totp_secret"], TOTP_SECRET)
        self.assertEqual(parsed.extra["phone_number"], "+8613800000000")

    def test_space_separated_cashier_url_is_preserved(self):
        parsed = parse_account_line(
            "demo@example.invalid pw-demo https://pay.example.invalid/checkout"
        )

        self.assertEqual(parsed.cashier_url, "https://pay.example.invalid/checkout")


if __name__ == "__main__":
    unittest.main()
