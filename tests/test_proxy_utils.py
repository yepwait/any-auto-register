import json

import pytest

from core.proxy_utils import (
    build_playwright_proxy_config,
    build_requests_proxy_config,
    normalize_proxy_url,
    redact_proxy_url,
    redact_url_credentials,
    redact_log_values,
)


@pytest.mark.parametrize("scheme", ["http", "https", "socks4", "socks5", "socks5h"])
@pytest.mark.parametrize("secret", ["slash/value", "what?if", "hash#mark", 'a"b', r'escaped\"quote', 'mix@ed/?#"end'])
def test_url_special_characters_are_masked_until_last_host(scheme, secret):
    raw = f"{scheme}://example-user:{secret}@proxy.example:8181/path"
    expected = f"{scheme}://***:***@proxy.example:8181/path"
    assert redact_url_credentials(f"params=('{raw}',)") == f"params=('{expected}',)"
    assert redact_proxy_url(raw) == expected
    assert redact_url_credentials(expected) == expected


@pytest.mark.parametrize("raw, expected", [
    ("fixture:sample@localhost:8000", "***:***@localhost:8000"),
    ("proxy.example:8000:fixture:sample", "proxy.example:8000:***:***"),
    ('socks4:proxy.example:8080:fixture:a/"b?#c', 'socks4:proxy.example:8080:***:***'),
    ("socks5:proxy.example:8000:fixture:sample:extra", "socks5:proxy.example:8000:***:***"),
    ("socks5h:127.0.0.1:1080:fixture:sample", "socks5h:127.0.0.1:1080:***:***"),
    ("https://fixture:sample@[2001:db8::1]:8080", "https://***:***@[2001:db8::1]:8080"),
    ("http://fixture:sample@host", "http://***:***@host"),
])
def test_legacy_and_ipv6_proxy_in_exceptions(raw, expected):
    assert redact_url_credentials(f"proxy={raw}, retry") == f"proxy={expected}, retry"


@pytest.mark.parametrize("boundary", ["','", "'", ",", ")", "]", "}", ";", "<", ">", '","', "，", " "])
def test_redaction_does_not_merge_neighboring_email(boundary):
    text = f"('https://chatgpt.com{boundary}alice@outlook.com')"
    assert redact_url_credentials(text) == text


def test_structured_redaction_preserves_json_types_adjacent_fields_and_timestamps():
    stamp = "2026-10-08T18:23:55.089+00:00"
    raw = 'http://fixture:a/"b?c#d@host:8080'
    meta = {"link": "https://chatgpt.com", "email": "alice@outlook.com", "time": stamp,
            "items": [False, 123, None, {"detail": raw}]}
    safe = redact_log_values(json.loads(json.dumps(meta)))
    assert safe == {**meta, "items": [False, 123, None, {"detail": "http://***:***@host:8080"}]}
    assert meta["items"][3]["detail"] == raw
    assert redact_url_credentials(None) == ""
    assert redact_url_credentials("contact: alice@outlook.com") == "contact: alice@outlook.com"
    assert redact_url_credentials("https://example.org/people/alice@example.org") == "https://example.org/people/alice@example.org"


def test_redact_proxy_url_hides_url_credentials():
    redacted = redact_proxy_url("http://user-name:secret-pass@proxy.example:2000")

    assert redacted == "http://***:***@proxy.example:2000"
    assert "user-name" not in redacted
    assert "secret-pass" not in redacted


def test_redact_proxy_url_hides_legacy_credentials():
    redacted = redact_proxy_url("proxy.example:2000:user-name:secret-pass")

    assert redacted == "proxy.example:2000:***:***"


def test_normalize_proxy_url_converts_legacy_credentials():
    normalized = normalize_proxy_url("proxy.example:2000:user-name:secret-pass")

    assert normalized == "http://user-name:secret-pass@proxy.example:2000"


def test_normalize_proxy_url_escapes_legacy_credentials():
    normalized = normalize_proxy_url("proxy.example:2000:user name:secret/pass")

    assert normalized == "http://user%20name:secret%2Fpass@proxy.example:2000"


def test_normalize_proxy_url_converts_socks5_to_remote_dns():
    normalized = normalize_proxy_url("socks5://user:secret@proxy.example:2000")

    assert normalized == "socks5h://user:secret@proxy.example:2000"


def test_build_requests_proxy_config_normalizes_legacy_credentials():
    config = build_requests_proxy_config("proxy.example:2000:user-name:secret-pass")

    assert config == {
        "http": "http://user-name:secret-pass@proxy.example:2000",
        "https": "http://user-name:secret-pass@proxy.example:2000",
    }


def test_build_playwright_proxy_config_normalizes_legacy_credentials():
    config = build_playwright_proxy_config("proxy.example:2000:user-name:secret-pass")

    assert config == {
        "server": "http://proxy.example:2000",
        "username": "user-name",
        "password": "secret-pass",
    }


def test_build_playwright_proxy_config_keeps_authenticated_socks5():
    config = build_playwright_proxy_config("socks5://user:secret@proxy.example:2000")

    assert config == {
        "server": "socks5://proxy.example:2000",
        "username": "user",
        "password": "secret",
    }
