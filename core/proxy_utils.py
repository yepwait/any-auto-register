from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import quote, unquote, urlsplit, urlunsplit


_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = rf"(?:{_HOST_LABEL}(?:\.{_HOST_LABEL})*|\[[0-9a-f:.]+\])"
_USER = r"[^\s:/?#@'\",()\[\]{};<>，。；]+"
_PASS = r"[^\s',()\[\]{};<>，。；]*"
_HOST_END = r"(?=$|[\s/?#'\",()\[\]{};<>，。；])"
_URL_USERINFO = re.compile(
    rf"([a-z][a-z0-9+.-]{{0,31}}://)(?:{_USER}|(?:{_USER})?:{_PASS})@(?={_HOST}(?::\d{{1,5}})?{_HOST_END})",
    re.IGNORECASE | re.ASCII,
)
_BARE_USERINFO = re.compile(
    rf"(?<![\w./:@+%*-])[\w.%+*-]+:(?!//){_PASS}@(?={_HOST}:\d{{1,5}}{_HOST_END})",
    re.IGNORECASE | re.ASCII,
)
_LEGACY_AUTH = re.compile(
    rf"(?<![\w./:@+-])(?!\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}:)(?!\d{{1,2}}:\d{{2}}:\d{{2}}[.+-])"
    rf"((?:(?:https?|socks4|socks5h?):)?{_HOST}:\d{{1,5}}:){_USER}:{_PASS}(?<!\")",
    re.IGNORECASE | re.ASCII,
)


def redact_url_credentials(message: object) -> str:
    """Remove userinfo from URLs embedded in log lines and exception parameters."""
    if message is None:
        return ""
    text = str(message)
    if ":" not in text:
        return text
    if "@" in text:
        if "://" in text:
            text = _URL_USERINFO.sub(r"\1***:***@", text)
        text = _BARE_USERINFO.sub("***:***@", text)
    if text.count(":") >= 3:
        text = _LEGACY_AUTH.sub(r"\1***:***", text)
    return text


def redact_log_values(value):
    """Redact parsed JSON values independently, preserving keys, nulls and scalar types."""
    if isinstance(value, str):
        return redact_url_credentials(value)
    if isinstance(value, dict):
        return {key: redact_log_values(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_log_values(item) for item in value]
    return value


@dataclass(frozen=True)
class _LegacyProxyParts:
    scheme: str
    host: str
    port: str
    username: str = ""
    password: str = ""


def _parse_legacy_proxy(value: str) -> _LegacyProxyParts | None:
    fields = value.split(":")
    if len(fields) == 2 and fields[1].isdigit():
        return _LegacyProxyParts("http", fields[0], fields[1])
    if len(fields) == 4 and fields[1].isdigit():
        return _LegacyProxyParts("http", fields[0], fields[1], fields[2], fields[3])
    if len(fields) >= 5 and fields[2].isdigit() and fields[0].lower() in {
        "http",
        "https",
        "socks4",
        "socks5",
        "socks5h",
    }:
        return _LegacyProxyParts(
            fields[0].lower(),
            fields[1],
            fields[2],
            fields[3],
            ":".join(fields[4:]),
        )
    return None


def _legacy_to_url(parts: _LegacyProxyParts) -> str:
    scheme = "socks5h" if parts.scheme == "socks5" else parts.scheme
    host = parts.host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    auth = ""
    if parts.username or parts.password:
        username = quote(parts.username, safe="")
        password = quote(parts.password, safe="")
        auth = f"{username}:{password}@"
    return f"{scheme}://{auth}{host}:{parts.port}"


def _is_auth_socks_proxy(scheme: str, username: str, password: str) -> bool:
    normalized = (scheme or "").lower()
    return normalized in {"socks5", "socks5h"} and bool(username or password)


def is_authenticated_socks5_proxy(proxy_url: Optional[str]) -> bool:
    if not proxy_url:
        return False

    value = str(proxy_url).strip()
    if not value:
        return False

    if value.startswith("{"):
        try:
            data = json.loads(value)
            if isinstance(data, dict):
                server = str(data.get("server") or "").strip()
                if not server:
                    return False
                scheme = (urlsplit(server).scheme or "").lower()
                username = str(data.get("username") or "").strip()
                password = str(data.get("password") or "").strip()
                return _is_auth_socks_proxy(scheme, username, password)
        except Exception:
            return False

    parts = urlsplit(value)
    return _is_auth_socks_proxy(
        parts.scheme or "",
        unquote(parts.username or ""),
        unquote(parts.password or ""),
    )


def normalize_proxy_url(proxy_url: Optional[str]) -> Optional[str]:
    """补齐 HTTP 协议，并将 socks5:// 规范化为 socks5h://。"""
    if proxy_url is None:
        return None

    value = str(proxy_url).strip()
    if not value:
        return None
    if value.startswith("{"):
        return value

    # Parse host:port:user:pass BEFORE adding a scheme; otherwise the legacy
    # parser mistakes //host for the host, causing repeated failed retries.
    if "://" not in value:
        legacy = _parse_legacy_proxy(value)
        if legacy:
            return _legacy_to_url(legacy)
        # Proxy pools also return user:pass@host:port.
        value = f"http://{value}"

    parts = urlsplit(value)
    if (parts.scheme or "").lower() == "socks5":
        parts = parts._replace(scheme="socks5h")
        return urlunsplit(parts)
    return value


def redact_proxy_url(proxy_url: Optional[str]) -> str:
    """Return a log-safe proxy URL without authentication credentials."""
    value = str(proxy_url or "").strip()
    if not value:
        return ""

    redacted = redact_url_credentials(value)
    if redacted != value:
        return redacted

    legacy = _parse_legacy_proxy(value)
    if legacy and "://" not in value:
        if legacy.username or legacy.password:
            if value.split(":", 1)[0].lower() in {
                "http",
                "https",
                "socks4",
                "socks5",
                "socks5h",
            }:
                return f"{legacy.scheme}:{legacy.host}:{legacy.port}:***:***"
            return f"{legacy.host}:{legacy.port}:***:***"
        return f"{legacy.host}:{legacy.port}"

    parts = urlsplit(value)
    if not parts.scheme:
        return "(configured proxy)"

    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = f":{parts.port}" if parts.port is not None else ""
    except ValueError:
        return f"{parts.scheme}://(configured proxy)"
    auth = (
        "***:***@" if parts.username is not None or parts.password is not None else ""
    )
    return urlunsplit(
        (parts.scheme, f"{auth}{host}{port}", parts.path, parts.query, parts.fragment)
    )


def build_requests_proxy_config(proxy_url: Optional[str]) -> Optional[dict[str, str]]:
    normalized = normalize_proxy_url(proxy_url)
    if not normalized:
        return None
    return {"http": normalized, "https": normalized}


def build_playwright_proxy_config(proxy_url: Optional[str]) -> Optional[dict[str, str]]:
    value = normalize_proxy_url(proxy_url)
    if not value:
        return None
    parts = urlsplit(value)
    if not parts.scheme or not parts.hostname or parts.port is None:
        server = value
        if server.startswith("socks5h://"):
            server = "socks5://" + server[len("socks5h://") :]
        return {"server": server}

    scheme = (parts.scheme or "").lower()
    if scheme == "socks5h":
        scheme = "socks5"

    config = {"server": f"{scheme}://{parts.hostname}:{parts.port}"}
    if parts.username:
        config["username"] = unquote(parts.username)
    if parts.password:
        config["password"] = unquote(parts.password)
    return config
