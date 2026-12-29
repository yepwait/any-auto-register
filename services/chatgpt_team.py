"""ChatGPT Team/Enterprise invitation and acceptance protocol.

The protocol uses two separate identities:

1. The Team owner discovers its active workspace from ``accounts/check``.
2. The owner sends invitations with ``ChatGPT-Account-Id=<workspace_id>``.
3. Each invited pool account accepts with its own access token.
4. The invited account checks its workspace list again to confirm membership.

This module updates only the in-memory account objects. The task layer owns the
database transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional
import base64
import json
import logging
import re
import time
import uuid
from urllib.parse import quote

from curl_cffi import requests as cffi_requests
from sqlmodel import Session

from platforms.chatgpt.protocol import AuthFlow, Config
from platforms.chatgpt.token_refresh import TokenRefreshManager
from services.chatgpt_account_state import INACTIVE_TEAM_STATUSES, TEAM_PLAN_VALUES, WORKSPACE_ERRORS


logger = logging.getLogger(__name__)

ACCOUNTS_CHECK_URL = "https://chatgpt.com/backend-api/accounts/check/v4-2023-04-27"
SUBSCRIPTIONS_URL = "https://chatgpt.com/backend-api/subscriptions"
NO_JSON_BODY = object()
TEAM_ROLE_OWNER = "account-owner"
TEAM_ROLE_ADMIN = "account-admin"
TEAM_ROLE_MEMBER = "standard-user"

# Bearer API 请求只需要 Cloudflare / 设备类 cookie。认证 session cookie
# （__Secure-next-auth.session-token、next-auth 等）会和 Authorization: Bearer 冲突，
# 服务端可能优先按旧 session 鉴权而返回 401 invalidated oauth token。
_BEARER_COOKIE_NAMES = frozenset(
    {
        "__cf_bm",
        "cf_clearance",
        "_cfuvid",
        "__cflb",
        "oai-did",
    }
)

_REFRESH_STRATEGIES = ("refresh_token", "session_token", "auth_flow")

_TEAM_MEMBER_FIELDS = (
    "workspace_id",
    "workspace_account_id",
    "workspace_name",
    "workspace_role",
    "workspace_plan_type",
    "workspace_plan",
    "workspace_kind",
    "role",
    "subscription_active_until",
)

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/145.0.0.0 Safari/537.36"
)


class TeamProtocolError(RuntimeError):
    """A Team protocol failure with task-friendly metadata."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        error_code: str = "",
    ):
        super().__init__(message)
        self.status_code = int(status_code or 0)
        self.error_code = str(error_code or "")


@dataclass
class TeamHTTPResult:
    status_code: int
    body_text: str
    body_json: dict[str, Any]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _build_proxies(proxy: Optional[str]) -> Optional[dict[str, str]]:
    if proxy:
        return {"http": proxy, "https": proxy}
    return None


def _safe_json(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text or "")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _request_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    proxy: Optional[str],
    cookies: Optional[dict[str, str]] = None,
    json_body: Any = NO_JSON_BODY,
) -> TeamHTTPResult:
    kwargs: dict[str, Any] = {
        "headers": headers,
        "proxies": _build_proxies(proxy),
        "timeout": 30,
        "impersonate": "chrome120",
    }
    if cookies:
        kwargs["cookies"] = cookies
    if json_body is not NO_JSON_BODY:
        kwargs["json"] = json_body

    response = cffi_requests.request(method.upper(), url, **kwargs)
    body_text = str(response.text or "")
    return TeamHTTPResult(
        status_code=int(response.status_code),
        body_text=body_text,
        body_json=_safe_json(body_text),
    )


def _account_extra(account: Any) -> dict[str, Any]:
    getter = getattr(account, "get_extra", None)
    if callable(getter):
        try:
            value = getter() or {}
        except Exception:
            value = {}
    else:
        value = getattr(account, "extra", {}) or {}
    return dict(value) if isinstance(value, dict) else {}


def _set_account_extra(account: Any, extra: dict[str, Any]) -> None:
    setter = getattr(account, "set_extra", None)
    if callable(setter):
        setter(extra)
        return
    if hasattr(account, "extra"):
        setattr(account, "extra", extra)
        return
    if isinstance(account, dict):
        account["extra"] = extra


def _account_email(account: Any) -> str:
    extra = _account_extra(account)
    bound_email = str(extra.get("bound_email") or "").strip()
    if bound_email:
        return bound_email
    if isinstance(account, dict):
        return str(account.get("email") or "").strip()
    return str(getattr(account, "email", "") or "").strip()


def _account_db_id(account: Any) -> Optional[int]:
    if isinstance(account, dict):
        raw = account.get("id")
    else:
        raw = getattr(account, "id", None)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _credential_fields(account: Any) -> dict[str, str]:
    extra = _account_extra(account)
    if isinstance(account, dict):
        token = str(account.get("token") or "")
    else:
        token = str(getattr(account, "token", "") or "")
    return {
        "access_token": str(extra.get("access_token") or token).strip(),
        "session_token": str(extra.get("session_token") or "").strip(),
        "refresh_token": str(
            extra.get("refresh_token") or extra.get("refreshToken") or ""
        ).strip(),
        "client_id": str(extra.get("client_id") or "").strip(),
        "device_id": str(extra.get("device_id") or "").strip(),
        "cookies": str(extra.get("cookies") or "").strip(),
    }


def _update_credentials(
    account: Any,
    *,
    access_token: str = "",
    refresh_token: str = "",
    session_token: str = "",
    cookies: str = "",
) -> None:
    extra = _account_extra(account)
    if access_token:
        extra["access_token"] = access_token
        try:
            if isinstance(account, dict):
                account["token"] = access_token
            else:
                setattr(account, "token", access_token)
        except Exception:
            pass
    if refresh_token:
        extra["refresh_token"] = refresh_token
    if session_token:
        extra["session_token"] = session_token
    if cookies:
        extra["cookies"] = cookies
    _set_account_extra(account, extra)


def _extract_device_id(account: Any, credentials: dict[str, str]) -> str:
    if credentials["device_id"]:
        return credentials["device_id"]
    for part in credentials["cookies"].split(";"):
        key, separator, value = part.strip().partition("=")
        if separator and key == "oai-did" and value.strip():
            return value.strip()
    email = _account_email(account).casefold()
    if not email:
        return ""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"chatgpt-team:{email}"))


def _cookies(credentials: dict[str, str]) -> dict[str, str]:
    raw = credentials["cookies"]
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        return {
            str(key).strip(): str(value).strip()
            for key, value in parsed.items()
            if str(key).strip()
        }
    result: dict[str, str] = {}
    for part in raw.split(";"):
        key, separator, value = part.strip().partition("=")
        if separator and key.strip():
            result[key.strip()] = value.strip()
    return result


def _bearer_cookies(credentials: dict[str, str]) -> dict[str, str]:
    """Return only non-auth cookies that are safe alongside a Bearer token."""

    return {
        name: value
        for name, value in _cookies(credentials).items()
        if name in _BEARER_COOKIE_NAMES and value
    }


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    try:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        value = json.loads(base64.urlsafe_b64decode(payload.encode("utf-8")))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _access_token_expired(token: str, *, skew_seconds: int = 60) -> bool:
    """Return whether a JWT access token is expired or about to expire."""

    expiry = _decode_jwt_payload(token).get("exp")
    if type(expiry) not in (int, float):
        return False
    return float(expiry) <= time.time() + skew_seconds


def _refresh_rejection_reason(
    token: Any,
    *,
    rejected_tokens: Iterable[str] = (),
    skew_seconds: int = 60,
) -> str:
    """Return why a refreshed access token is unusable, or ``""`` if valid."""

    value = str(token or "").strip()
    if not value:
        return "empty"
    if value in {str(item or "").strip() for item in rejected_tokens if str(item or "").strip()}:
        return "duplicate"
    if _access_token_expired(value, skew_seconds=skew_seconds):
        return "expired"
    return ""


def _normalize_plan(*values: Any) -> str:
    raw = " ".join(str(value or "").strip().casefold() for value in values)
    if not raw.strip():
        return "unknown"
    if "enterprise" in raw:
        return "enterprise"
    if "team" in raw or "business" in raw or "chatgptbusinessplan" in raw:
        return "team"
    if "plus" in raw:
        return "plus"
    if "pro" in raw:
        return "pro"
    if "free" in raw:
        return "free"
    return "unknown"


def team_role_can_invite(role: Any) -> bool:
    """Return whether an account role may create workspace invitations."""

    normalized = str(role or "").strip().casefold().replace("_", "-")
    return normalized in {
        "owner",
        "admin",
        "account-owner",
        "account-admin",
        "workspace-owner",
        "workspace-admin",
    }


def team_role_is_owner(role: Any) -> bool:
    """Return whether a workspace role identifies the workspace owner."""

    normalized = str(role or "").strip().casefold().replace("_", "-")
    return normalized in {
        "owner",
        "account-owner",
        "workspace-owner",
    }


def team_login_sources(account: Any) -> list[str]:
    """Describe usable login credentials without exposing their values.

    An access token that has already expired is not a usable login source.
    Refresh/session tokens still are, because the protocol can exchange them
    for a fresh access token before calling Team endpoints.
    """

    credentials = _credential_fields(account)
    sources: list[str] = []
    access_token = credentials["access_token"]
    if access_token and not _access_token_expired(access_token):
        sources.append("access_token")
    if credentials["refresh_token"]:
        sources.append("refresh_token")
    if credentials["session_token"]:
        sources.append("session_token")
    return sources


def _ordered_account_entries(
    payload: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    accounts = payload.get("accounts")
    if not isinstance(accounts, dict):
        return []

    ordered: list[str] = []
    ordering = payload.get("account_ordering")
    if isinstance(ordering, list):
        for item in ordering:
            key = ""
            if isinstance(item, str):
                key = item.strip()
            elif isinstance(item, dict):
                key = str(item.get("account_id") or item.get("id") or "").strip()
            if key and key in accounts and key not in ordered:
                ordered.append(key)

    for key in ("default", *accounts.keys()):
        key = str(key)
        if key in accounts and key not in ordered:
            ordered.append(key)

    return [
        (key, accounts[key])
        for key in ordered
        if isinstance(accounts.get(key), dict)
    ]


def _workspace_detail(key: str, entry: dict[str, Any]) -> dict[str, Any]:
    account = entry.get("account") if isinstance(entry.get("account"), dict) else {}
    entitlement = (
        entry.get("entitlement")
        if isinstance(entry.get("entitlement"), dict)
        else {}
    )
    plan_type = str(account.get("plan_type") or "")
    display_name = str(account.get("plan_display_name") or plan_type)
    subscription_plan = str(entitlement.get("subscription_plan") or "")
    account_id = str(account.get("account_id") or key).strip()
    return {
        "workspace_id": account_id,
        "workspace_account_id": account_id,
        "workspace_name": str(account.get("name") or "").strip(),
        "organization_id": str(account.get("organization_id") or "").strip(),
        "structure": str(account.get("structure") or "").strip().casefold(),
        "role": str(account.get("account_user_role") or "").strip(),
        "plan": _normalize_plan(plan_type, display_name, subscription_plan),
        "plan_type": display_name or plan_type or subscription_plan,
        "subscription_plan": subscription_plan,
        "active": bool(entitlement.get("has_active_subscription")),
        "subscription_active_until": str(
            entitlement.get("expires_at")
            or entitlement.get("renews_at")
            or ""
        ).strip(),
        "_entry_key": key,
        "_has_active_flag": "has_active_subscription" in entitlement,
    }


def _workspace_is_active(detail: dict[str, Any]) -> bool:
    if detail.get("plan") not in {"team", "enterprise"}:
        return False
    if detail.get("_has_active_flag"):
        return bool(detail.get("active"))
    return bool(detail.get("subscription_plan"))


def _clean_workspace(detail: dict[str, Any]) -> dict[str, Any]:
    result = dict(detail)
    result.pop("_entry_key", None)
    result.pop("_has_active_flag", None)
    return result


def _pick_team_workspace(payload: dict[str, Any], preferred_id: str = "") -> dict[str, Any]:
    first = None
    for key, entry in _ordered_account_entries(payload):
        detail = _workspace_detail(key, entry)
        if _workspace_is_active(detail):
            if not preferred_id or preferred_id in {key, detail["workspace_id"]}:
                return _clean_workspace(detail)
            first = first or detail
    if first:
        return _clean_workspace(first)
    raise TeamProtocolError(
        "No active Team/Enterprise workspace was found",
        status_code=200,
        error_code="team_workspace_not_found",
    )


def team_workspace_from_accounts_check(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the active Team/Enterprise entry from an ``accounts/check`` payload."""

    return _pick_team_workspace(payload)


def _member_workspace(
    payload: dict[str, Any],
    workspace_id: str,
) -> Optional[dict[str, Any]]:
    wanted = str(workspace_id or "").strip()
    if not wanted:
        return None
    for key, entry in _ordered_account_entries(payload):
        detail = _workspace_detail(key, entry)
        if wanted in {str(detail.get("workspace_id") or ""), key}:
            return _clean_workspace(detail)
    return None


def _refresh_strategy_available(credentials: dict[str, str], strategy: str) -> bool:
    if strategy == "refresh_token":
        return bool(credentials["refresh_token"])
    if strategy in {"session_token", "auth_flow"}:
        return bool(credentials["session_token"])
    return False


def _fetch_refreshed_token(
    account: Any,
    strategy: str,
    *,
    credentials: dict[str, str],
    proxy: Optional[str],
) -> Optional[dict[str, str]]:
    """Run one refresh strategy and return the raw credential updates."""

    if strategy == "refresh_token":
        manager = TokenRefreshManager(proxy_url=proxy)
        refreshed = manager.refresh_by_oauth_token(
            credentials["refresh_token"],
            client_id=credentials["client_id"] or None,
        )
        if not (refreshed and refreshed.success and refreshed.access_token):
            return None
        return {
            "access_token": refreshed.access_token,
            "refresh_token": refreshed.refresh_token or "",
        }
    if strategy == "session_token":
        manager = TokenRefreshManager(proxy_url=proxy)
        refreshed = manager.refresh_by_session_token(credentials["session_token"])
        if not (refreshed and refreshed.success and refreshed.access_token):
            return None
        return {"access_token": refreshed.access_token}
    if strategy == "auth_flow":
        flow = AuthFlow(Config(proxy=proxy or None))
        result = flow.from_existing_credentials(
            credentials["session_token"],
            credentials["access_token"],
            _extract_device_id(account, credentials),
        )
        if not (result and result.access_token):
            return None
        return {
            "access_token": result.access_token,
            "refresh_token": result.refresh_token or "",
            "session_token": result.session_token or "",
            "cookies": result.cookie_header or "",
        }
    return None


def _refresh_with_strategy(
    account: Any,
    strategy: str,
    *,
    proxy: Optional[str],
    credentials: Optional[dict[str, str]] = None,
    rejected_tokens: Iterable[str] = (),
) -> Optional[str]:
    """Try one refresh strategy; persist only a validated, usable token."""

    credentials = credentials or _credential_fields(account)
    if not _refresh_strategy_available(credentials, strategy):
        return None
    try:
        candidate = _fetch_refreshed_token(
            account,
            strategy,
            credentials=credentials,
            proxy=proxy,
        )
    except Exception as exc:
        logger.warning(
            "Team access token refresh failed: strategy=%s error=%s",
            strategy,
            type(exc).__name__,
        )
        return None
    if not candidate:
        logger.warning("Team access token refresh failed: strategy=%s", strategy)
        return None

    access_token = str(candidate.get("access_token") or "").strip()
    reason = _refresh_rejection_reason(access_token, rejected_tokens=rejected_tokens)
    if reason:
        logger.warning(
            "Team access token refresh rejected: strategy=%s reason=%s",
            strategy,
            reason,
        )
        return None

    logger.info("Team access token refresh succeeded: strategy=%s", strategy)
    _update_credentials(
        account,
        access_token=access_token,
        refresh_token=str(candidate.get("refresh_token") or ""),
        session_token=str(candidate.get("session_token") or ""),
        cookies=str(candidate.get("cookies") or ""),
    )
    return access_token


def _refresh_access_token(
    account: Any,
    *,
    proxy: Optional[str],
    failed_token: str = "",
) -> str:
    credentials = _credential_fields(account)
    rejected_tokens = {
        str(token or "").strip()
        for token in (failed_token, credentials["access_token"])
        if str(token or "").strip()
    }
    for strategy in _REFRESH_STRATEGIES:
        refreshed = _refresh_with_strategy(
            account,
            strategy,
            proxy=proxy,
            credentials=credentials,
            rejected_tokens=rejected_tokens,
        )
        if refreshed:
            return refreshed

    raise TeamProtocolError(
        "The account login session is invalid and cannot refresh an access token",
        error_code="team_access_token_unavailable",
    )


def _authorized_request(
    account: Any,
    *,
    method: str,
    url: str,
    proxy: Optional[str],
    account_header: str = "",
    json_body: Any = NO_JSON_BODY,
) -> TeamHTTPResult:
    credentials = _credential_fields(account)
    access_token = credentials["access_token"]
    if not access_token or _access_token_expired(access_token):
        access_token = _refresh_access_token(
            account,
            proxy=proxy,
            failed_token=access_token,
        )
        credentials = _credential_fields(account)

    def send(token: str) -> TeamHTTPResult:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": BROWSER_USER_AGENT,
            "Origin": "https://chatgpt.com",
            "Referer": "https://chatgpt.com/",
        }
        if account_header:
            headers["ChatGPT-Account-Id"] = account_header
        device_id = _extract_device_id(account, credentials)
        if device_id:
            headers["OAI-Device-Id"] = device_id
        if json_body is not NO_JSON_BODY:
            headers["Content-Type"] = "application/json"
        request_kwargs: dict[str, Any] = {
            "headers": headers,
            "proxy": proxy,
            "json_body": json_body,
        }
        bearer_cookies = _bearer_cookies(credentials)
        if bearer_cookies:
            request_kwargs["cookies"] = bearer_cookies
        return _request_json(method, url, **request_kwargs)

    response = send(access_token)
    if response.status_code != 401:
        return response

    logger.info("Team request unauthorized; attempting token refresh strategies")
    rejected_tokens = {access_token}
    for strategy in _REFRESH_STRATEGIES:
        refreshed_token = _refresh_with_strategy(
            account,
            strategy,
            proxy=proxy,
            credentials=_credential_fields(account),
            rejected_tokens=rejected_tokens,
        )
        if not refreshed_token:
            continue
        credentials = _credential_fields(account)
        response = send(refreshed_token)
        if response.status_code != 401:
            return response
        rejected_tokens.add(refreshed_token)
        logger.warning(
            "Team request still unauthorized after refresh: strategy=%s",
            strategy,
        )

    raise TeamProtocolError(
        "The account login session is invalid and cannot refresh an access token",
        error_code="team_access_token_unavailable",
    )


def _error_message(payload: dict[str, Any], body_text: str) -> str:
    error = payload.get("error")
    if isinstance(error, dict):
        nested = error.get("message") or error.get("detail") or ""
        if nested:
            return str(nested)[:500]
    for key in ("detail", "message", "error"):
        value = payload.get(key)
        if value:
            return str(value)[:500]
    return str(body_text or "")[:500]


def _accounts_check(account: Any, *, proxy: Optional[str]) -> dict[str, Any]:
    from platforms.chatgpt.status_probe import _extract_error_code

    response = _authorized_request(
        account,
        method="GET",
        url=ACCOUNTS_CHECK_URL,
        proxy=proxy,
    )
    code = _extract_error_code({}, response.body_json, {})
    if code in WORKSPACE_ERRORS:
        raise TeamProtocolError(code, status_code=response.status_code, error_code=code)
    if response.status_code != 200 or not isinstance(response.body_json.get("accounts"), dict):
        detail = _error_message(response.body_json, response.body_text)
        raise TeamProtocolError(
            f"ChatGPT workspace check failed: {detail}",
            status_code=response.status_code,
            error_code="team_accounts_check_failed",
        )
    return response.body_json


def discover_team_workspace(
    account: Any,
    *,
    proxy: Optional[str] = None,
) -> dict[str, Any]:
    """Return the active Team/Enterprise workspace for an account."""

    payload = _accounts_check(account, proxy=proxy)
    team = _account_extra(account).get("chatgpt_team")
    preferred = str(team.get("workspace_id") or "").strip() if isinstance(team, dict) else ""
    return _pick_team_workspace(payload, preferred)


def resolve_team_workspace(
    account: Any,
    workspace_id: str,
    *,
    proxy: Optional[str] = None,
) -> dict[str, Any]:
    """Resolve one exact active Team/Enterprise workspace for an account."""

    wanted = str(workspace_id or "").strip()
    if not wanted:
        raise TeamProtocolError(
            "The Team workspace_id is required",
            error_code="team_workspace_id_missing",
        )

    payload = _accounts_check(account, proxy=proxy)
    for key, entry in _ordered_account_entries(payload):
        detail = _workspace_detail(key, entry)
        if wanted not in {str(detail.get("workspace_id") or ""), key}:
            continue
        if not _workspace_is_active(detail):
            raise TeamProtocolError(
                "The requested Team/Enterprise workspace is not active",
                status_code=200,
                error_code="team_workspace_inactive",
            )
        return _clean_workspace(detail)
    raise TeamProtocolError(
        "The requested Team/Enterprise workspace was not found",
        status_code=200,
        error_code="team_workspace_not_found",
    )


def _payload_collection(
    payload: Any,
    keys: tuple[str, ...],
) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []

    candidates = [payload]
    for container_key in ("data", "result", "response"):
        nested = payload.get(container_key)
        if isinstance(nested, (dict, list)):
            candidates.append(nested)

    for candidate in candidates:
        if isinstance(candidate, list):
            return candidate
        for key in keys:
            value = candidate.get(key)
            if isinstance(value, list):
                return value
    return []


def _first_present(item: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = item.get(key)
        if value is not None and str(value).strip():
            return value
    return ""


def _normalize_remote_member(item: Any) -> dict[str, Any]:
    value = item if isinstance(item, dict) else {}
    nested_user = (
        value.get("user")
        if isinstance(value.get("user"), dict)
        else {}
    )
    data = {**value, **nested_user}
    return {
        "user_id": str(
            _first_present(
                data,
                "user_id",
                "id",
                "member_id",
                "account_user_id",
            )
            or ""
        ).strip(),
        "email": str(
            _first_present(
                data,
                "email",
                "email_address",
                "user_email",
            )
            or ""
        ).strip(),
        "name": str(
            _first_present(data, "name", "display_name", "full_name")
            or ""
        ).strip(),
        "role": str(
            _first_present(
                data,
                "role",
                "account_role",
                "account_user_role",
                "membership_role",
            )
            or ""
        ).strip(),
        "status": str(
            _first_present(
                data,
                "status",
                "state",
                "account_user_status",
                "membership_status",
            )
            or "active"
        ).strip(),
        "seat_type": str(
            _first_present(
                data,
                "seat_type",
                "seat",
                "plan_type",
                "pending_seat_type",
            )
            or ""
        ).strip(),
        "joined_at": str(
            _first_present(
                data,
                "joined_at",
                "created_at",
                "added_at",
                "created_time",
                "updated_at",
            )
            or ""
        ).strip(),
    }


def _normalize_remote_invite(item: Any) -> dict[str, Any]:
    value = item if isinstance(item, dict) else {}
    return {
        "invite_id": str(
            _first_present(value, "invite_id", "id")
            or ""
        ).strip(),
        "email": str(
            _first_present(
                value,
                "email_address",
                "email",
                "user_email",
            )
            or ""
        ).strip(),
        "role": str(
            _first_present(
                value,
                "role",
                "account_user_role",
                "membership_role",
            )
            or ""
        ).strip(),
        "status": str(
            _first_present(value, "status", "state", "invite_status")
            or "pending"
        ).strip(),
        "seat_type": str(
            _first_present(value, "seat_type", "seat", "plan_type")
            or ""
        ).strip(),
        "invited_at": str(
            _first_present(
                value,
                "invited_at",
                "created_at",
                "created",
                "created_time",
            )
            or ""
        ).strip(),
        "expires_at": str(
            _first_present(value, "expires_at", "expiration", "expires")
            or ""
        ).strip(),
        "inviter_email": str(
            _first_present(
                value,
                "inviter_email",
                "invited_by_email",
                "created_by_email",
            )
            or ""
        ).strip(),
    }


def _fetch_team_collection(
    account: Any,
    *,
    workspace_id: str,
    collection: str,
    proxy: Optional[str],
) -> list[dict[str, Any]]:
    workspace_id = str(workspace_id or "").strip()
    if not workspace_id:
        raise TeamProtocolError(
            "The Team workspace is missing workspace_id",
            error_code="team_workspace_id_missing",
        )

    if collection == "users":
        page_size = 100
        offset = 0
        members: list[dict[str, Any]] = []
        for _ in range(100):
            response = _authorized_request(
                account,
                method="GET",
                url=(
                    "https://chatgpt.com/backend-api/accounts/"
                    f"{workspace_id}/users"
                    f"?offset={offset}&limit={page_size}&query="
                ),
                proxy=proxy,
                account_header=workspace_id,
            )
            if response.status_code != 200:
                detail = _error_message(
                    response.body_json,
                    response.body_text,
                )
                raise TeamProtocolError(
                    f"Team users request failed: {detail}",
                    status_code=response.status_code,
                    error_code="team_users_failed",
                )

            body = response.body_json
            items = _payload_collection(
                body,
                ("items", "users", "members"),
            )
            members.extend(
                _normalize_remote_member(item) for item in items
            )
            if not isinstance(body, dict):
                break
            try:
                total = int(body.get("total"))
            except (TypeError, ValueError):
                total = -1
            if not items:
                break
            if total >= 0 and offset + len(items) >= total:
                break
            if body.get("has_more") is False:
                break
            if len(items) < page_size:
                break
            offset += len(items)
        return members

    if collection == "invites":
        page_size = 100
        offset = 0
        invites: list[dict[str, Any]] = []
        for _ in range(100):
            response = _authorized_request(
                account,
                method="GET",
                url=(
                    f"https://chatgpt.com/backend-api/accounts/{workspace_id}/"
                    f"{collection}?offset={offset}&limit={page_size}&query="
                ),
                proxy=proxy,
                account_header=workspace_id,
            )
            if response.status_code != 200:
                detail = _error_message(
                    response.body_json,
                    response.body_text,
                )
                raise TeamProtocolError(
                    f"Team {collection} request failed: {detail}",
                    status_code=response.status_code,
                    error_code=f"team_{collection}_failed",
                )
            body = response.body_json
            items = _payload_collection(
                body,
                ("invites", "account_invites", "pending_invites", "items"),
            )
            invites.extend(
                _normalize_remote_invite(item) for item in items
            )
            if not isinstance(body, dict) or not items:
                break
            try:
                total = int(body.get("total"))
            except (TypeError, ValueError):
                total = -1
            if total >= 0:
                if offset + len(items) >= total:
                    break
            elif body.get("has_more") is False or len(items) < page_size:
                break
            offset += len(items)
        return invites
    raise ValueError(f"Unsupported Team collection: {collection}")


def list_team_workspace_members(
    account: Any,
    workspace_id: str,
    *,
    proxy: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Return the current workspace members without exposing credentials."""

    return _fetch_team_collection(
        account,
        workspace_id=workspace_id,
        collection="users",
        proxy=proxy,
    )


def list_team_workspace_invites(
    account: Any,
    workspace_id: str,
    *,
    proxy: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Return pending workspace invitations."""

    return _fetch_team_collection(
        account,
        workspace_id=workspace_id,
        collection="invites",
        proxy=proxy,
    )


def _non_negative_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _subscription_capacity_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    for key in ("data", "items", "subscriptions"):
        items = payload.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict):
                return item
    return payload


def normalize_team_workspace_capacity(
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Normalize the ChatGPT subscription response into safe seat counts."""

    raw = _subscription_capacity_payload(payload)
    capacity_rows: list[dict[str, Any]] = []
    raw_rows = raw.get("seat_capacity")
    if isinstance(raw_rows, list):
        for item in raw_rows:
            if not isinstance(item, dict):
                continue
            capacity_rows.append(
                {
                    "type": str(item.get("type") or "").strip(),
                    "paid": _non_negative_int(item.get("paid")),
                    "held": _non_negative_int(item.get("held")),
                    "available": _non_negative_int(item.get("available")),
                    "renewal_requested": _non_negative_int(
                        item.get("renewal_requested")
                    ),
                }
            )

    assigned: dict[str, int] = {}
    raw_assigned = raw.get("assigned")
    if isinstance(raw_assigned, dict):
        for key, value in raw_assigned.items():
            count = _non_negative_int(value)
            if count is not None:
                assigned[str(key)] = count

    paid_values = [
        row["paid"]
        for row in capacity_rows
        if row.get("paid") is not None
    ]
    total = sum(paid_values) if paid_values else None
    if total is None:
        total = _non_negative_int(raw.get("seats_entitled"))
    if total is None:
        total = _non_negative_int(raw.get("quantity"))

    used = _non_negative_int(raw.get("seats_in_use"))
    if used is None and assigned:
        used = sum(assigned.values())

    available_values = [
        row["available"]
        for row in capacity_rows
        if row.get("available") is not None
    ]
    available = (
        sum(available_values)
        if available_values
        else _non_negative_int(raw.get("seats_available"))
    )
    if available is None and total is not None and used is not None:
        available = max(total - used, 0)
    if total is None and used is not None and available is not None:
        total = used + available
    if used is None and total is not None and available is not None:
        used = max(total - available, 0)

    known = total is not None and used is not None and available is not None
    entitlement = (
        raw.get("entitlement")
        if isinstance(raw.get("entitlement"), dict)
        else {}
    )
    return {
        "status": "known" if known else "unavailable",
        "total_seats": total,
        "used_seats": used,
        "available_seats": available,
        "is_full": bool(available <= 0) if known else None,
        "plan_type": str(raw.get("plan_type") or "").strip(),
        "active": (
            bool(raw.get("is_active"))
            if "is_active" in raw
            else None
        ),
        "active_until": str(
            raw.get("active_until")
            or entitlement.get("expires_at")
            or ""
        ).strip(),
        "seat_capacity": capacity_rows,
        "assigned": assigned,
        "checked_at": _utcnow_iso(),
    }


def get_team_workspace_capacity(
    account: Any,
    workspace_id: str,
    *,
    proxy: Optional[str] = None,
) -> dict[str, Any]:
    """Read the workspace subscription and return its seat capacity."""

    workspace_id = str(workspace_id or "").strip()
    if not workspace_id:
        raise TeamProtocolError(
            "The Team workspace is missing workspace_id",
            error_code="team_workspace_id_missing",
        )
    response = _authorized_request(
        account,
        method="GET",
        url=f"{SUBSCRIPTIONS_URL}?account_id={quote(workspace_id, safe='')}",
        proxy=proxy,
        account_header=workspace_id,
    )
    if response.status_code != 200:
        detail = _error_message(response.body_json, response.body_text)
        raise TeamProtocolError(
            f"Team subscription request failed: {detail}",
            status_code=response.status_code,
            error_code="team_capacity_failed",
        )
    capacity = normalize_team_workspace_capacity(response.body_json)
    if capacity["status"] != "known":
        raise TeamProtocolError(
            "The Team subscription response did not include seat capacity",
            status_code=response.status_code,
            error_code="team_capacity_unavailable",
        )
    return capacity


def remove_team_workspace_member(
    account: Any,
    workspace_id: str,
    user_id: str,
    *,
    proxy: Optional[str] = None,
) -> dict[str, Any]:
    """Remove one member from a Team workspace using the owner's identity."""

    workspace_id = str(workspace_id or "").strip()
    user_id = str(user_id or "").strip()
    if not workspace_id:
        raise TeamProtocolError(
            "The Team workspace is missing workspace_id",
            error_code="team_workspace_id_missing",
        )
    if not user_id:
        raise TeamProtocolError(
            "The Team member is missing user_id",
            error_code="team_member_id_missing",
        )

    response = _authorized_request(
        account,
        method="DELETE",
        url=(
            "https://chatgpt.com/backend-api/accounts/"
            f"{quote(workspace_id, safe='')}/users/{quote(user_id, safe='')}"
        ),
        proxy=proxy,
        account_header=workspace_id,
    )
    if response.status_code not in (200, 204):
        detail = _error_message(response.body_json, response.body_text)
        if response.status_code in (401, 403):
            error_code = "team_member_remove_permission_denied"
        elif response.status_code == 404:
            error_code = "team_member_not_found"
        else:
            error_code = "team_member_remove_failed"
        raise TeamProtocolError(
            f"Team member removal failed: {detail or response.status_code}",
            status_code=response.status_code,
            error_code=error_code,
        )
    return {
        "workspace_id": workspace_id,
        "user_id": user_id,
        "removed": True,
        "status_code": response.status_code,
    }


def _member_user_id(account: Any) -> str:
    credentials = _credential_fields(account)
    payload = _decode_jwt_payload(credentials["access_token"])
    auth = payload.get("https://api.openai.com/auth")
    candidates: list[Any] = []
    if isinstance(auth, dict):
        candidates.extend([auth.get("chatgpt_user_id"), auth.get("user_id")])
    candidates.append(payload.get("sub"))
    for value in candidates:
        text = str(value or "").strip()
        if text.startswith("user-"):
            return text
    return ""


def leave_team_workspace(
    account: Any,
    workspace_id: str,
    *,
    proxy: Optional[str] = None,
    user_id: str = "",
) -> dict[str, Any]:
    """Leave a Team workspace using the member's own identity."""

    workspace_id = str(workspace_id or "").strip()
    if not workspace_id:
        raise TeamProtocolError(
            "The Team workspace is missing workspace_id",
            error_code="team_workspace_id_missing",
        )
    response = _authorized_request(
        account,
        method="DELETE",
        url=(
            "https://chatgpt.com/backend-api/accounts/"
            f"{quote(workspace_id, safe='')}/users/leave"
        ),
        proxy=proxy,
        account_header=workspace_id,
    )
    member_id = str(user_id or "").strip() or _member_user_id(account)
    if response.status_code in (404, 405) and member_id:
        response = _authorized_request(
            account,
            method="DELETE",
            url=(
                "https://chatgpt.com/backend-api/accounts/"
                f"{quote(workspace_id, safe='')}/users/{quote(member_id, safe='')}"
            ),
            proxy=proxy,
            account_header=workspace_id,
        )
    if response.status_code not in (200, 204):
        detail = _error_message(response.body_json, response.body_text)
        if response.status_code in (401, 403):
            error_code = "team_leave_permission_denied"
        elif response.status_code == 404:
            error_code = "team_leave_not_member"
        else:
            error_code = "team_leave_failed"
        raise TeamProtocolError(
            f"Team leave failed: {detail or response.status_code}",
            status_code=response.status_code,
            error_code=error_code,
        )
    return {
        "workspace_id": workspace_id,
        "user_id": member_id,
        "left": True,
        "status_code": response.status_code,
    }


def decline_team_workspace_invite(
    account: Any,
    workspace_id: str,
    invite_id: str,
    *,
    proxy: Optional[str] = None,
) -> dict[str, Any]:
    """Decline one pending Team invitation using the invited member identity."""

    workspace_id = str(workspace_id or "").strip()
    invite_id = str(invite_id or "").strip()
    if not workspace_id:
        raise TeamProtocolError(
            "The Team workspace is missing workspace_id",
            error_code="team_workspace_id_missing",
        )
    if not invite_id:
        raise TeamProtocolError(
            "The Team invite is missing invite_id",
            error_code="team_invite_id_missing",
        )

    response = _authorized_request(
        account,
        method="POST",
        url=(
            "https://chatgpt.com/backend-api/accounts/"
            f"{quote(workspace_id, safe='')}/invites/"
            f"{quote(invite_id, safe='')}/decline"
        ),
        proxy=proxy,
    )
    if response.status_code not in (200, 204):
        detail = _error_message(response.body_json, response.body_text)
        if response.status_code in (401, 403):
            error_code = "team_invite_decline_permission_denied"
        elif response.status_code == 404:
            error_code = "team_invite_not_found"
        else:
            error_code = "team_invite_decline_failed"
        raise TeamProtocolError(
            f"Team invite decline failed: {detail or response.status_code}",
            status_code=response.status_code,
            error_code=error_code,
        )
    return {
        "workspace_id": workspace_id,
        "invite_id": invite_id,
        "declined": True,
        "status_code": response.status_code,
    }


def _team_api_role(role: Any) -> str:
    normalized = str(role or "").strip().casefold().replace("_", "-")
    if normalized in {"owner", "account-owner", "workspace-owner"}:
        return TEAM_ROLE_OWNER
    if normalized in {"admin", "account-admin", "workspace-admin"}:
        return TEAM_ROLE_ADMIN
    if normalized in {"member", "standard-user", "user"}:
        return TEAM_ROLE_MEMBER
    raise TeamProtocolError(
        f"Unsupported Team role: {role or '(empty)'}",
        error_code="team_member_role_invalid",
    )


def update_team_workspace_member_role(
    account: Any,
    workspace_id: str,
    user_id: str,
    role: str,
    *,
    proxy: Optional[str] = None,
) -> dict[str, Any]:
    """Change one member's workspace role using the owner's identity."""

    workspace_id = str(workspace_id or "").strip()
    user_id = str(user_id or "").strip()
    if not workspace_id:
        raise TeamProtocolError(
            "The Team workspace is missing workspace_id",
            error_code="team_workspace_id_missing",
        )
    if not user_id:
        raise TeamProtocolError(
            "The Team member is missing user_id",
            error_code="team_member_id_missing",
        )
    api_role = _team_api_role(role)

    response = _authorized_request(
        account,
        method="PATCH",
        url=(
            "https://chatgpt.com/backend-api/accounts/"
            f"{quote(workspace_id, safe='')}/users/{quote(user_id, safe='')}"
        ),
        proxy=proxy,
        account_header=workspace_id,
        json_body={"role": api_role},
    )
    if response.status_code not in (200, 204):
        detail = _error_message(response.body_json, response.body_text)
        if response.status_code in (401, 403):
            error_code = "team_member_role_permission_denied"
        elif response.status_code == 404:
            error_code = "team_member_not_found"
        elif response.status_code == 409:
            error_code = "team_member_role_conflict"
        else:
            error_code = "team_member_role_update_failed"
        raise TeamProtocolError(
            f"Team member role update failed: {detail or response.status_code}",
            status_code=response.status_code,
            error_code=error_code,
        )
    return {
        "workspace_id": workspace_id,
        "user_id": user_id,
        "role": api_role,
        "updated": True,
        "status_code": response.status_code,
    }


def _team_check_id(check: dict[str, Any]) -> str:
    return str(
        check.get("workspace_id") or check.get("workspace_account_id") or check.get("inactive_workspace_id") or ""
    ).strip()


def _is_team_check(check: dict[str, Any]) -> bool:
    if str(check.get("status") or "").lower() in {"team_active", "team_inactive"}:
        return True
    plan = check.get("workspace_plan_type") or check.get("workspace_plan") or check.get("workspace_kind")
    return bool(_team_check_id(check) and str(plan or "").strip().lower() in TEAM_PLAN_VALUES)


def _preserve_unrelated_check(extra: dict[str, Any], patch: dict[str, Any]) -> None:
    check = extra.get("plus_check")
    if isinstance(check, dict) and check and not _is_team_check(check):
        patch.pop("plus_check")


def build_probe_workspace_patch(extra: dict[str, Any], probe: dict[str, Any]) -> dict[str, Any]:
    subscription = probe.get("subscription")
    subscription = subscription if isinstance(subscription, dict) else {}
    codex = probe.get("codex")
    codex = codex if isinstance(codex, dict) else {}
    status = subscription.get("workspace_status")
    code = str(subscription.get("workspace_error_code") or "").strip().lower()
    if status == "not_found":
        code = "team_workspace_not_found"
    elif not code:
        code = str(codex.get("error_code") or "").strip().lower()
    inactive = code in WORKSPACE_ERRORS
    if not inactive and status != "active":
        return {}

    workspace_id = str(subscription.get("workspace_id") or subscription.get("workspace_account_id") or "").strip()
    if code == "deactivated_workspace" and not workspace_id and codex.get("error_code") == code:
        workspace_id = str(codex.get("chatgpt_account_id") or subscription.get("chatgpt_account_id") or "").strip()
    team = extra.get("chatgpt_team")
    team = dict(team) if isinstance(team, dict) else {}
    check = extra.get("plus_check")
    check = dict(check) if isinstance(check, dict) else {}
    team_id = str(team.get("workspace_id") or "").strip()
    check_id = _team_check_id(check)
    check_status = str(check.get("status") or "").lower()
    target = workspace_id or team_id or check_id
    match_team = bool(team and (team_id == target or (not team_id and not workspace_id)))
    match_check = _is_team_check(check) and (check_id or team_id) == target
    if not match_team and not match_check:
        return {}

    checked_at = subscription.get("checked_at") or probe.get("checked_at") or _utcnow_iso()
    patch = {}
    if inactive:
        evidence = {"reason": code, "error_code": code, "checked_at": checked_at}
        if match_team:
            patch["chatgpt_team"] = {**team, **evidence, "status": "inactive", "active": False}
        if match_check:
            plan = check.get("workspace_plan_type") or check.get("workspace_plan") or check.get("workspace_kind")
            role = str(
                check.get("role")
                or check.get("inactive_role")
                or check.get("workspace_role")
                or ""
            ).strip()
            for field in _TEAM_MEMBER_FIELDS:
                check.pop(field, None)
            check.update(evidence, status="team_inactive", label="Team inactive", message=code)
            if role:
                check["inactive_role"] = role
            if target:
                check["inactive_workspace_id"] = target
            if str(plan or "").lower() == "enterprise":
                check["plan"] = "enterprise"
            patch["plus_check"] = check
        return patch

    if not workspace_id:
        return {}
    if match_team and str(team.get("status") or "").lower() in INACTIVE_TEAM_STATUSES:
        team.update(status="active", active=True, checked_at=checked_at)
        team.pop("reason", None)
        team.pop("error_code", None)
        patch["chatgpt_team"] = team
    if match_check and check_status == "team_inactive":
        inactive_role = str(check.get("inactive_role") or "").strip()
        for field in ("reason", "error_code", "inactive_workspace_id", "inactive_role"):
            check.pop(field, None)
        check.update(
            status="team_active", label="Team active", message="", checked_at=checked_at,
            workspace_account_id=workspace_id,
            workspace_plan_type=subscription.get("workspace_plan_type") or team.get("plan_type") or check.get("plan"),
            workspace_name=subscription.get("workspace_name") or team.get("workspace_name") or "",
            role=subscription.get("role") or team.get("role") or inactive_role or "",
            subscription_active_until=subscription.get("subscription_active_until") or "",
        )
        patch["plus_check"] = check
    return patch


def mark_workspace_inactive(account: Any, code: str, workspace_id: str = "") -> None:
    extra = _account_extra(account)
    subscription = {"workspace_id": workspace_id, "workspace_error_code": code}
    patch = build_probe_workspace_patch(extra, {"subscription": subscription})
    if patch:
        _set_account_extra(account, {**extra, **patch})
        account.updated_at = datetime.now(timezone.utc)


def apply_team_workspace_to_account(
    account: Any,
    workspace: dict[str, Any],
    *,
    session: Optional[Session] = None,
    commit: bool = False,
) -> dict[str, Any]:
    """Persist Team ownership details without creating a second account row."""

    workspace_id = str(workspace.get("workspace_id") or "").strip()
    if not workspace_id:
        raise ValueError("The Team workspace is missing workspace_id")

    checked_at = _utcnow_iso()
    workspace_name = str(workspace.get("workspace_name") or "").strip()
    plan = str(workspace.get("plan") or "team").strip() or "team"
    plan_type = str(workspace.get("plan_type") or plan).strip() or plan
    role = str(workspace.get("role") or "").strip()
    subscription_active_until = str(
        workspace.get("subscription_active_until") or ""
    ).strip()
    extra = _account_extra(account)
    team_record = (
        dict(extra.get("chatgpt_team"))
        if isinstance(extra.get("chatgpt_team"), dict)
        else {}
    )
    team_record.pop("reason", None)
    team_record.pop("error_code", None)
    team_record.update(
        {
            "status": "active",
            "workspace_id": workspace_id,
            "workspace_name": workspace_name,
            "plan": plan,
            "plan_type": plan_type,
            "role": role,
            "active": bool(workspace.get("active", True)),
            "subscription_active_until": subscription_active_until,
            "checked_at": checked_at,
        }
    )
    patch = {
        "workspace_id": workspace_id,
        "workspace_account_id": workspace_id,
        "workspace_name": workspace_name,
        "workspace_role": role,
        "plan_type": plan,
        "chatgpt_team": team_record,
        "plus_check": {
            "status": "team_active",
            "label": "Team active",
            "plan": plan,
            "workspace_plan_type": plan_type,
            "workspace_account_id": workspace_id,
            "workspace_name": workspace_name,
            "role": role,
            "subscription_active_until": subscription_active_until,
            "checked_at": checked_at,
            "message": "",
        },
    }
    _preserve_unrelated_check(extra, patch)
    extra.update(patch)
    _set_account_extra(account, extra)
    try:
        if isinstance(account, dict):
            account["updated_at"] = datetime.now(timezone.utc)
        else:
            setattr(account, "updated_at", datetime.now(timezone.utc))
    except Exception:
        pass
    if session is not None:
        session.add(account)
        if commit:
            session.commit()
    return patch


def save_team_workspace_snapshot(
    account: Any,
    workspace: dict[str, Any],
    members: list[dict[str, Any]],
    invites: list[dict[str, Any]],
    *,
    capacity: Optional[dict[str, Any]] = None,
    invites_complete: Optional[bool] = None,
    warnings: Optional[list[str]] = None,
    session: Optional[Session] = None,
    commit: bool = False,
) -> dict[str, Any]:
    """Cache a Team member snapshot on the owner account."""

    workspace_id = str(workspace.get("workspace_id") or "").strip()
    if not workspace_id:
        raise ValueError("The Team workspace is missing workspace_id")

    extra = _account_extra(account)
    existing_cache = extra.get("team_workspace_cache")
    existing_capacity: dict[str, Any] = {}
    existing_invites_complete = True
    if isinstance(existing_cache, dict):
        cached_workspace = existing_cache.get("workspace")
        cached_capacity = existing_cache.get("capacity")
        cached_invites_complete = existing_cache.get("invites_complete")
        if (
            isinstance(cached_workspace, dict)
            and str(cached_workspace.get("workspace_id") or "").strip()
            == workspace_id
        ):
            if isinstance(cached_capacity, dict):
                existing_capacity = dict(cached_capacity)
            if isinstance(cached_invites_complete, bool):
                existing_invites_complete = cached_invites_complete
    resolved_capacity = (
        dict(capacity)
        if capacity is not None
        else existing_capacity
    )
    resolved_invites_complete = (
        invites_complete
        if isinstance(invites_complete, bool)
        else existing_invites_complete
    )

    checked_at = _utcnow_iso()
    snapshot = {
        "checked_at": checked_at,
        "workspace": dict(workspace),
        "members": [dict(item) for item in members],
        "invites": [dict(item) for item in invites],
        "capacity": resolved_capacity,
        "invites_complete": resolved_invites_complete,
        "warnings": list(warnings or []),
    }

    apply_team_workspace_to_account(account, workspace)
    extra = _account_extra(account)
    extra["team_workspace_cache"] = snapshot
    _set_account_extra(account, extra)
    try:
        if isinstance(account, dict):
            account["updated_at"] = datetime.now(timezone.utc)
        else:
            setattr(account, "updated_at", datetime.now(timezone.utc))
    except Exception:
        pass
    if session is not None:
        session.add(account)
        if commit:
            session.commit()
    return snapshot


def refresh_team_workspace_snapshot(
    account: Any,
    *,
    workspace: Optional[dict[str, Any]] = None,
    proxy: Optional[str] = None,
    session: Optional[Session] = None,
    commit: bool = False,
) -> dict[str, Any]:
    """Fetch the live member list and cache it on the workspace owner."""

    resolved = workspace or discover_team_workspace(account, proxy=proxy)
    workspace_id = str(resolved.get("workspace_id") or "").strip()
    if not workspace_id:
        raise TeamProtocolError(
            "The Team workspace is missing workspace_id",
            error_code="team_workspace_id_missing",
        )

    members = list_team_workspace_members(
        account,
        workspace_id,
        proxy=proxy,
    )
    warnings: list[str] = []
    invites_complete = True
    try:
        invites = list_team_workspace_invites(
            account,
            workspace_id,
            proxy=proxy,
        )
    except TeamProtocolError as exc:
        invites = []
        invites_complete = False
        warnings.append(f"待邀请列表读取失败：{exc}")

    snapshot = save_team_workspace_snapshot(
        account,
        resolved,
        members,
        invites,
        invites_complete=invites_complete,
        warnings=warnings,
        session=session,
        commit=commit,
    )
    return {
        "workspace": resolved,
        "members": members,
        "invites": invites,
        "warnings": warnings,
        "snapshot": snapshot,
    }


def _nested_error_text(value: Any) -> str:
    if isinstance(value, dict):
        return str(
            value.get("message")
            or value.get("detail")
            or value.get("error")
            or value
        ).strip()
    return str(value or "").strip()


def _normalize_errored_emails(payload: dict[str, Any]) -> dict[str, str]:
    errors: dict[str, str] = {}
    raw_errors = (
        payload.get("errored_emails")
        or payload.get("failed_emails")
        or []
    )
    if isinstance(raw_errors, dict):
        iterable: Iterable[Any] = [
            {"email": key, "message": value}
            for key, value in raw_errors.items()
        ]
    elif isinstance(raw_errors, list):
        iterable = raw_errors
    else:
        iterable = []

    for item in iterable:
        if isinstance(item, dict):
            email = str(
                item.get("email")
                or item.get("email_address")
                or item.get("address")
                or ""
            ).strip()
            detail = _nested_error_text(
                item.get("message")
                or item.get("error")
                or item.get("detail")
                or "Invitation failed"
            )
        else:
            email = str(item or "").strip()
            detail = "Invitation failed"
        if email:
            errors[email.casefold()] = detail[:500]
    return errors


def _confirmed_invite_emails(payload: dict[str, Any]) -> set[str]:
    """Return emails explicitly confirmed by the invitation response."""

    confirmed: set[str] = set()
    for item in _payload_collection(
        payload,
        ("invites", "account_invites", "pending_invites", "invited_emails", "items"),
    ):
        email = (
            str(item or "").strip()
            if isinstance(item, str)
            else _normalize_remote_invite(item)["email"]
        )
        if email:
            confirmed.add(email.casefold())
    return confirmed


def _normalize_member_accounts(accounts: Iterable[Any]) -> list[Any]:
    members: list[Any] = []
    seen: set[str] = set()
    for account in accounts:
        email = _account_email(account)
        if not email:
            raise ValueError("An invited account is missing its email address")
        key = email.casefold()
        if key in seen:
            raise ValueError(f"Duplicate invited email: {email}")
        seen.add(key)
        members.append(account)
    if not members:
        raise ValueError("At least one invited account is required")
    return members


def _member_status(
    account: Any,
    *,
    invited: bool,
    accepted: bool,
    already_member: bool,
    workspace: dict[str, Any],
    error: str = "",
) -> dict[str, Any]:
    return {
        "account_id": _account_db_id(account),
        "email": _account_email(account),
        "ok": accepted,
        "invited": invited,
        "accepted": accepted,
        "already_member": already_member,
        "workspace": dict(workspace),
        "error": error,
    }


def _send_invites(
    admin_account: Any,
    workspace: dict[str, Any],
    recipients: list[Any],
    *,
    proxy: Optional[str],
    role: str,
    seat_type: str,
    resend_emails: bool,
) -> TeamHTTPResult:
    workspace_id = str(workspace.get("workspace_id") or "").strip()
    if not workspace_id:
        raise TeamProtocolError("The Team workspace is missing workspace_id")
    return _authorized_request(
        admin_account,
        method="POST",
        url=f"https://chatgpt.com/backend-api/accounts/{workspace_id}/invites",
        proxy=proxy,
        account_header=workspace_id,
        json_body={
            "email_addresses": [
                (
                    str(recipient or "").strip()
                    if isinstance(recipient, str)
                    else _account_email(recipient)
                )
                for recipient in recipients
            ],
            "role": role,
            "seat_type": seat_type,
            "resend_emails": bool(resend_emails),
        },
    )


def _accept_invite(
    member_account: Any,
    workspace_id: str,
    *,
    proxy: Optional[str],
) -> TeamHTTPResult:
    # The invited identity accepts without an account-id header or invite code.
    return _authorized_request(
        member_account,
        method="POST",
        url=(
            f"https://chatgpt.com/backend-api/accounts/{workspace_id}"
            "/invites/accept"
        ),
        proxy=proxy,
    )


def _sleep(seconds: float) -> None:
    time.sleep(max(float(seconds or 0), 0.0))


def apply_team_membership_to_account(
    account: Any,
    member_result: dict[str, Any],
    *,
    session: Optional[Session] = None,
    commit: bool = False,
) -> dict[str, Any]:
    """Write a confirmed Team membership into the account extra payload."""

    workspace = (
        member_result.get("workspace")
        if isinstance(member_result.get("workspace"), dict)
        else {}
    )
    workspace_id = str(workspace.get("workspace_id") or "").strip()
    if not workspace_id:
        raise ValueError("The Team member result is missing workspace_id")

    checked_at = _utcnow_iso()
    workspace_name = str(workspace.get("workspace_name") or "").strip()
    plan_type = str(workspace.get("plan_type") or "Team").strip()
    role = str(workspace.get("role") or "").strip()
    subscription_active_until = str(
        workspace.get("subscription_active_until") or ""
    ).strip()
    patch = {
        "workspace_id": workspace_id,
        "workspace_account_id": workspace_id,
        "workspace_name": workspace_name,
        "plan_type": "team",
        "chatgpt_team": {
            "status": "active",
            "workspace_id": workspace_id,
            "workspace_name": workspace_name,
            "plan": str(workspace.get("plan") or "team"),
            "plan_type": plan_type,
            "role": role,
            "active": bool(workspace.get("active", True)),
            "subscription_active_until": subscription_active_until,
            "checked_at": checked_at,
        },
        "plus_check": {
            "status": "team_active",
            "label": "Team active",
            "plan": "team",
            "workspace_plan_type": plan_type,
            "workspace_account_id": workspace_id,
            "workspace_name": workspace_name,
            "role": role,
            "subscription_active_until": subscription_active_until,
            "checked_at": checked_at,
            "message": "",
        },
    }
    extra = _account_extra(account)
    _preserve_unrelated_check(extra, patch)
    extra.update(patch)
    _set_account_extra(account, extra)
    try:
        if isinstance(account, dict):
            account["updated_at"] = datetime.now(timezone.utc)
        else:
            setattr(account, "updated_at", datetime.now(timezone.utc))
    except Exception:
        pass
    if session is not None:
        session.add(account)
        if commit:
            session.commit()
    return patch


def clear_team_membership_from_account(
    account: Any,
    workspace_id: str,
    *,
    session: Optional[Session] = None,
    commit: bool = False,
) -> dict[str, Any]:
    """Remove one confirmed Team membership from an account's local state."""

    workspace_id = str(workspace_id or "").strip()
    if not workspace_id:
        raise ValueError("The Team workspace is missing workspace_id")

    extra = _account_extra(account)
    changed = False
    team_matched = False

    team = extra.get("chatgpt_team")
    if isinstance(team, dict):
        team_workspace_id = str(team.get("workspace_id") or "").strip()
        if not team_workspace_id or team_workspace_id == workspace_id:
            extra.pop("chatgpt_team", None)
            team_matched = True
            changed = True

    cache = extra.get("team_workspace_cache")
    if isinstance(cache, dict):
        cached_workspace = (
            cache.get("workspace")
            if isinstance(cache.get("workspace"), dict)
            else {}
        )
        if str(cached_workspace.get("workspace_id") or "").strip() == workspace_id:
            extra.pop("team_workspace_cache", None)
            changed = True

    plus_check = extra.get("plus_check")
    if isinstance(plus_check, dict):
        plus_workspace_ids = {
            str(plus_check.get("inactive_workspace_id") or "").strip(),
            str(plus_check.get("workspace_account_id") or "").strip(),
            str(plus_check.get("workspace_id") or "").strip(),
        } - {""}
        plus_status = str(plus_check.get("status") or "").strip().casefold()
        if workspace_id in plus_workspace_ids or (
            not plus_workspace_ids
            and plus_status in {"team_active", "team_inactive"}
            and team_matched
        ):
            if plus_status in {"team_active", "team_inactive"}:
                extra.pop("plus_check", None)
            else:
                extra["plus_check"] = {
                    key: value
                    for key, value in plus_check.items()
                    if key not in _TEAM_MEMBER_FIELDS
                }
            changed = True

    local = extra.get("chatgpt_local")
    if isinstance(local, dict):
        subscription = local.get("subscription")
        if isinstance(subscription, dict):
            subscription_workspace_ids = {
                str(subscription.get("workspace_account_id") or "").strip(),
                str(subscription.get("workspace_id") or "").strip(),
            } - {""}
            if workspace_id in subscription_workspace_ids:
                local = dict(local)
                subscription = dict(subscription)
                for key in _TEAM_MEMBER_FIELDS:
                    subscription.pop(key, None)
                if str(
                    subscription.get("chatgpt_account_id") or ""
                ).strip() == workspace_id:
                    subscription.pop("chatgpt_account_id", None)
                if str(
                    subscription.get("plan") or ""
                ).strip().casefold() in {"team", "business", "enterprise"}:
                    subscription["plan"] = "unknown"
                local["subscription"] = subscription
                extra["chatgpt_local"] = local
                changed = True

    top_workspace_ids = {
        str(extra.get("workspace_account_id") or "").strip(),
        str(extra.get("workspace_id") or "").strip(),
    } - {""}
    if workspace_id in top_workspace_ids:
        for key in _TEAM_MEMBER_FIELDS:
            extra.pop(key, None)
        if str(
            extra.get("plan_type") or ""
        ).strip().casefold() in {"team", "business", "enterprise"}:
            extra.pop("plan_type", None)
        changed = True

    if not changed:
        return {"workspace_id": workspace_id, "cleared": False}

    _set_account_extra(account, extra)
    try:
        if isinstance(account, dict):
            account["updated_at"] = datetime.now(timezone.utc)
        else:
            setattr(account, "updated_at", datetime.now(timezone.utc))
    except Exception:
        pass
    if session is not None:
        session.add(account)
        if commit:
            session.commit()
    return {"workspace_id": workspace_id, "cleared": True}


def invite_team_members(
    admin_account: Any,
    member_accounts: Iterable[Any],
    *,
    workspace: Optional[dict[str, Any]] = None,
    proxy: Optional[str] = None,
    role: str = "standard-user",
    seat_type: str = "default",
    resend_emails: bool = True,
    accept_attempts: int = 3,
    accept_delay_seconds: float = 1.0,
    accept_only: bool = False,
    log_fn: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Invite existing pool accounts and accept with each member's identity.

    ``accept_only`` skips the invitation POST and only accepts an invitation
    that already exists in the workspace. This is the row action used by the
    pending-invite table; it must not resend or recreate the invitation.
    """

    log = log_fn or (lambda _message: None)
    members = _normalize_member_accounts(member_accounts)
    workspace = (
        dict(workspace)
        if isinstance(workspace, dict) and workspace.get("workspace_id")
        else discover_team_workspace(admin_account, proxy=proxy)
    )
    workspace_id = str(workspace["workspace_id"])
    log(
        "Resolved Team workspace: "
        f"{workspace.get('workspace_name') or workspace_id} ({workspace_id})"
    )
    if not team_role_can_invite(workspace.get("role")):
        role = str(workspace.get("role") or "unknown")
        raise TeamProtocolError(
            f"账号 {_account_email(admin_account)} 在 Team 工作区中的角色是 "
            f"{role}，没有发送邀请的权限；请改选 owner 或 admin 账号作为主号",
            error_code="team_invite_permission_denied",
        )

    preexisting: dict[str, Optional[dict[str, Any]]] = {}
    precheck_errors: dict[str, str] = {}
    for member in members:
        email_key = _account_email(member).casefold()
        try:
            payload = _accounts_check(member, proxy=proxy)
            member_workspace = _member_workspace(payload, workspace_id)
        except TeamProtocolError as exc:
            precheck_errors[email_key] = str(exc)
            preexisting[email_key] = None
        else:
            preexisting[email_key] = member_workspace

    members_to_invite = (
        []
        if accept_only
        else [
            member
            for member in members
            if preexisting.get(_account_email(member).casefold()) is None
        ]
    )
    invite_response = (
        _send_invites(
            admin_account,
            workspace,
            members_to_invite,
            proxy=proxy,
            role=role,
            seat_type=seat_type,
            resend_emails=resend_emails,
        )
        if members_to_invite
        else TeamHTTPResult(status_code=200, body_text="{}", body_json={})
    )
    if invite_response.status_code != 200:
        raise TeamProtocolError(
            "Team invitation failed: "
            + _error_message(invite_response.body_json, invite_response.body_text),
            status_code=invite_response.status_code,
            error_code="team_invite_failed",
        )

    errored_emails = _normalize_errored_emails(invite_response.body_json)
    results: list[dict[str, Any]] = []
    for member in members:
        email = _account_email(member)
        email_key = email.casefold()
        existing_workspace = preexisting.get(email_key)
        already_member = existing_workspace is not None
        if already_member:
            result = _member_status(
                member,
                invited=False,
                accepted=True,
                already_member=True,
                workspace=existing_workspace or workspace,
            )
            apply_team_membership_to_account(member, result)
            results.append(result)
            continue

        if email_key in errored_emails:
            results.append(
                _member_status(
                    member,
                    invited=False,
                    accepted=False,
                    already_member=False,
                    workspace=workspace,
                    error=errored_emails[email_key],
                )
            )
            continue

        accepted = False
        last_error = precheck_errors.get(email_key, "")
        member_workspace: Optional[dict[str, Any]] = None
        attempts = max(1, int(accept_attempts or 1))
        for attempt in range(attempts):
            try:
                response = _accept_invite(member, workspace_id, proxy=proxy)
                if response.status_code not in (200, 201, 204):
                    last_error = _error_message(
                        response.body_json,
                        response.body_text,
                    )
                member_payload = _accounts_check(member, proxy=proxy)
                member_workspace = _member_workspace(member_payload, workspace_id)
            except TeamProtocolError as exc:
                last_error = str(exc)
            if member_workspace is not None:
                accepted = True
                break
            if attempt + 1 < attempts:
                _sleep(accept_delay_seconds)

        result = _member_status(
            member,
            invited=not accept_only,
            accepted=accepted,
            already_member=False,
            workspace=member_workspace or workspace,
            error=(
                ""
                if accepted
                else (last_error or "Workspace was not visible after accepting the invite")
            ),
        )
        if accepted:
            apply_team_membership_to_account(member, result)
        results.append(result)

    success = sum(1 for item in results if item["ok"])
    return {
        "ok": success == len(results),
        "workspace": workspace,
        "total": len(results),
        "success": success,
        "failed": len(results) - success,
        "members": results,
        "accept_only": accept_only,
        "invite_http_status": invite_response.status_code,
        "errored_emails": sorted(errored_emails),
    }


def invite_external_team_members(
    admin_account: Any,
    email_addresses: Iterable[str],
    *,
    workspace: Optional[dict[str, Any]] = None,
    proxy: Optional[str] = None,
    role: str = "standard-user",
    seat_type: str = "default",
    resend_emails: bool = True,
    log_fn: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Invite external email addresses and leave them pending acceptance."""

    log = log_fn or (lambda _message: None)
    normalized: list[str] = []
    seen: set[str] = set()
    for value in email_addresses:
        email = str(value or "").strip()
        if not email or not re.fullmatch(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+", email):
            raise ValueError(f"Invalid invited email address: {email or '(empty)'}")
        key = email.casefold()
        if key in seen:
            raise ValueError(f"Duplicate invited email: {email}")
        seen.add(key)
        normalized.append(email)
    if not normalized:
        raise ValueError("At least one external email address is required")

    workspace = (
        dict(workspace)
        if isinstance(workspace, dict) and workspace.get("workspace_id")
        else discover_team_workspace(admin_account, proxy=proxy)
    )
    workspace_id = str(workspace["workspace_id"])
    log(
        "Resolved Team workspace: "
        f"{workspace.get('workspace_name') or workspace_id} ({workspace_id})"
    )
    if not team_role_can_invite(workspace.get("role")):
        current_role = str(workspace.get("role") or "unknown")
        raise TeamProtocolError(
            f"账号 {_account_email(admin_account)} 在 Team 工作区中的角色是 "
            f"{current_role}，没有发送邀请的权限；请改用 owner 或 admin 账号作为主号",
            error_code="team_invite_permission_denied",
        )

    response = _send_invites(
        admin_account,
        workspace,
        normalized,
        proxy=proxy,
        role=role,
        seat_type=seat_type,
        resend_emails=resend_emails,
    )
    if response.status_code != 200:
        raise TeamProtocolError(
            "Team invitation failed: "
            + _error_message(response.body_json, response.body_text),
            status_code=response.status_code,
            error_code="team_invite_failed",
        )

    errored_emails = _normalize_errored_emails(response.body_json)
    confirmed_emails = _confirmed_invite_emails(response.body_json)
    missing_confirmation = (
        "邀请接口未返回该邮箱的邀请记录"
        if not confirmed_emails
        else "邀请接口未确认该邮箱"
    )
    results: list[dict[str, Any]] = []
    for email in normalized:
        email_key = email.casefold()
        error = errored_emails.get(email_key, "")
        if not error and email_key not in confirmed_emails:
            error = missing_confirmation
        invited = not error
        results.append(
            {
                "account_id": None,
                "email": email,
                "ok": invited,
                "invited": invited,
                "accepted": False,
                "already_member": False,
                "pending": invited,
                "external": True,
                "workspace": dict(workspace),
                "error": error,
            }
        )

    success = sum(1 for item in results if item["ok"])
    return {
        "ok": success == len(results),
        "workspace": workspace,
        "total": len(results),
        "success": success,
        "failed": len(results) - success,
        "members": results,
        "accept_only": False,
        "invite_http_status": response.status_code,
        "errored_emails": sorted(errored_emails),
    }
