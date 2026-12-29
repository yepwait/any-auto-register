"""
Sub2API 上传功能
"""

from __future__ import annotations

import base64
import json
import logging
import random
import time
from typing import Any, Tuple

from curl_cffi import requests as cffi_requests

from platforms.chatgpt.cpa_upload import generate_token_json

logger = logging.getLogger(__name__)

DEFAULT_GROUP_IDS = [2]
DEFAULT_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
SELF_SERVE_BUSINESS_PROLITE = "self_serve_business_prolite"


def _get_config_value(key: str) -> str:
    try:
        from core.config_store import config_store

        return str(config_store.get(key, "") or "").strip()
    except Exception:
        return ""


def _parse_group_ids(raw: Any, fallback: list[int] | None = None) -> list[int]:
    candidates: list[Any]
    if isinstance(raw, str):
        candidates = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        candidates = list(raw)
    elif raw is None:
        candidates = []
    else:
        candidates = [raw]

    values: list[int] = []
    for item in candidates:
        text = str(item or "").strip()
        if not text:
            continue
        try:
            values.append(int(text))
        except ValueError:
            continue

    return values or list(fallback or DEFAULT_GROUP_IDS)


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    try:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1]
        padding = 4 - len(payload) % 4
        if padding != 4:
            payload += "=" * padding
        decoded = base64.urlsafe_b64decode(payload)
        data = json.loads(decoded)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _extract_auth(payload: dict[str, Any]) -> dict[str, Any]:
    auth_info = payload.get("https://api.openai.com/auth")
    return auth_info if isinstance(auth_info, dict) else {}


def _extract_organization_id(id_token_payload: dict[str, Any]) -> str:
    auth_info = _extract_auth(id_token_payload)
    organization_id = str(auth_info.get("organization_id") or "").strip()
    if organization_id:
        return organization_id

    organizations = auth_info.get("organizations") or []
    if isinstance(organizations, list):
        for item in organizations:
            if isinstance(item, dict):
                organization_id = str(item.get("id") or "").strip()
                if organization_id:
                    return organization_id
    return ""


def _normalize_plan_type(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if text == SELF_SERVE_BUSINESS_PROLITE:
        return SELF_SERVE_BUSINESS_PROLITE
    if "enterprise" in text:
        return "enterprise"
    if (
        "team" in text
        or "business" in text
        or "chatgptbusinessplan" in text
        or "团队" in text
    ):
        return "team"
    if "plus" in text:
        return "plus"
    if "prolite" in text or "pro lite" in text:
        return "prolite"
    if "pro" in text:
        return "pro"
    if "free" in text:
        return "free"
    return ""


def _plan_type_candidates(
    account: Any,
    *jwt_payloads: dict[str, Any],
) -> list[Any]:
    getter = getattr(account, "get_extra", None)
    if callable(getter):
        try:
            extra = getter() or {}
        except Exception:
            extra = {}
    else:
        extra = getattr(account, "extra", None)
    extra = extra if isinstance(extra, dict) else {}
    candidates: list[Any] = [
        extra.get("plan_type"),
        extra.get("workspace_plan_type"),
    ]
    plus_check = extra.get("plus_check")
    if isinstance(plus_check, dict):
        candidates.extend(
            [
                plus_check.get("plan"),
                plus_check.get("workspace_plan_type"),
                plus_check.get("workspace_plan"),
                plus_check.get("workspace_kind"),
                plus_check.get("label"),
            ]
        )
    team = extra.get("chatgpt_team")
    if isinstance(team, dict):
        candidates.extend(
            [
                team.get("plan"),
                team.get("plan_type"),
                team.get("workspace_plan_type"),
            ]
        )
    local = extra.get("chatgpt_local")
    if isinstance(local, dict):
        subscription = local.get("subscription")
        if isinstance(subscription, dict):
            candidates.extend(
                [
                    subscription.get("plan"),
                    subscription.get("workspace_plan_type"),
                ]
            )
    for payload in jwt_payloads:
        if isinstance(payload, dict):
            candidates.append(_extract_auth(payload).get("chatgpt_plan_type"))
    return candidates


def _resolve_plan_type(
    account: Any,
    id_token_payload: dict[str, Any],
    access_token_payload: dict[str, Any] | None = None,
) -> str:
    payloads = [id_token_payload]
    if isinstance(access_token_payload, dict):
        payloads.append(access_token_payload)
    normalized = [
        plan_type
        for plan_type in (
            _normalize_plan_type(value)
            for value in _plan_type_candidates(account, *payloads)
        )
        if plan_type
    ]
    if SELF_SERVE_BUSINESS_PROLITE in normalized:
        return SELF_SERVE_BUSINESS_PROLITE
    for plan_type in normalized:
        if plan_type != "free":
            return plan_type
    return normalized[0] if normalized else "free"


def _build_sub2api_account_payload(account, group_ids: list[int] | None = None) -> dict[str, Any]:
    token_data = generate_token_json(account)
    access_token = str(token_data.get("access_token") or "").strip()
    refresh_token = str(token_data.get("refresh_token") or "").strip()
    id_token = str(token_data.get("id_token") or "").strip()
    email = str(token_data.get("email") or getattr(account, "email", "") or "").strip()

    access_payload = _decode_jwt_payload(access_token)
    access_auth = _extract_auth(access_payload)
    expires_at = access_payload.get("exp")
    if not isinstance(expires_at, int) or expires_at <= 0:
        expires_at = int(time.time()) + 863999

    # 关键逻辑：Sub2API 依赖 OpenAI OAuth 结构化字段，这里尽量从现有 token 自动补齐。
    id_token_payload = _decode_jwt_payload(id_token)
    organization_id = _extract_organization_id(id_token_payload)
    plan_type = _resolve_plan_type(account, id_token_payload, access_payload)

    return {
        "name": email,
        "notes": "",
        "platform": "openai",
        "type": "oauth",
        "credentials": {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_in": 863999,
            "expires_at": expires_at,
            "chatgpt_account_id": str(
                access_auth.get("chatgpt_account_id") or token_data.get("account_id") or ""
            ).strip(),
            "chatgpt_user_id": str(access_auth.get("chatgpt_user_id") or "").strip(),
            "organization_id": organization_id,
            "client_id": str(getattr(account, "client_id", "") or DEFAULT_CLIENT_ID).strip() or DEFAULT_CLIENT_ID,
            "id_token": id_token,
            "email": email,
            "plan_type": plan_type,
        },
        "extra": {"email": email},
        "group_ids": _parse_group_ids(group_ids),
        "concurrency": 10,
        "priority": 1,
        "auto_pause_on_expired": True,
    }


def _sub2api_headers(api_url: str, api_key: str) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Referer": f"{api_url.rstrip('/')}/admin/accounts",
        "x-api-key": api_key,
    }


def _find_existing_sub2api_accounts(
    api_url: str,
    api_key: str,
    email: str,
) -> list[dict[str, Any]]:
    response = cffi_requests.get(
        f"{api_url.rstrip('/')}/api/v1/admin/accounts",
        headers=_sub2api_headers(api_url, api_key),
        params={
            "platform": "openai",
            "type": "oauth",
            "search": email,
            "page": 1,
            "page_size": 50,
        },
        proxies=None,
        verify=False,
        timeout=30,
        impersonate="chrome110",
    )
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}")

    data = response.json()
    payload = data.get("data") if isinstance(data, dict) else None
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []

    target = email.strip().casefold()
    return [
        item
        for item in items
        if isinstance(item, dict)
        and str(item.get("name") or "").strip().casefold() == target
    ]


def _list_active_sub2api_proxy_ids(api_url: str, api_key: str) -> list[int]:
    response = cffi_requests.get(
        f"{api_url.rstrip('/')}/api/v1/admin/proxies",
        headers=_sub2api_headers(api_url, api_key),
        params={"page": 1, "page_size": 100},
        proxies=None,
        verify=False,
        timeout=30,
        impersonate="chrome110",
    )
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}")

    data = response.json()
    payload = data.get("data") if isinstance(data, dict) else None
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []

    proxy_ids: list[int] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "").strip().lower() != "active":
            continue
        try:
            proxy_id = int(item.get("id") or 0)
        except (TypeError, ValueError):
            continue
        if proxy_id > 0:
            proxy_ids.append(proxy_id)
    return proxy_ids


def _pick_random_sub2api_proxy_id(api_url: str, api_key: str) -> int | None:
    try:
        proxy_ids = _list_active_sub2api_proxy_ids(api_url, api_key)
    except Exception as exc:
        logger.warning("Sub2API 获取代理列表失败，本次不分配代理: %s", exc)
        return None
    if not proxy_ids:
        logger.warning("Sub2API 没有可用的活跃代理，本次不分配代理")
        return None
    return random.choice(proxy_ids)


def _sub2api_error_message(response: Any, fallback: str) -> str:
    try:
        detail = response.json()
        if isinstance(detail, dict):
            return str(
                detail.get("message")
                or detail.get("msg")
                or detail.get("error")
                or fallback
            )
    except Exception:
        pass
    return f"{fallback} - {str(getattr(response, 'text', ''))[:200]}"


def _reset_sub2api_account_state(
    api_url: str,
    api_key: str,
    account_id: int,
    *,
    clear_error: bool = True,
) -> tuple[bool, str]:
    headers = _sub2api_headers(api_url, api_key)
    base = f"{api_url.rstrip('/')}/api/v1/admin/accounts/{account_id}"
    if clear_error:
        response = cffi_requests.post(
            f"{base}/recover-state",
            headers=headers,
            proxies=None,
            verify=False,
            timeout=30,
            impersonate="chrome110",
        )
        if response.status_code not in (200, 201):
            return False, _sub2api_error_message(
                response, f"重置错误状态失败: HTTP {response.status_code}"
            )
    response = cffi_requests.post(
        f"{base}/schedulable",
        headers=headers,
        json={"schedulable": True},
        proxies=None,
        verify=False,
        timeout=30,
        impersonate="chrome110",
    )
    if response.status_code not in (200, 201):
        return False, _sub2api_error_message(
            response, f"恢复调度失败: HTTP {response.status_code}"
        )
    return True, ""


def upload_to_sub2api(
    account,
    api_url: str | None = None,
    api_key: str | None = None,
    group_ids: list[int] | None = None,
) -> Tuple[bool, str]:
    """上传单个账号到 Sub2API 管理后台。"""
    api_url = str(api_url or _get_config_value("sub2api_api_url")).strip()
    api_key = str(api_key or _get_config_value("sub2api_api_key")).strip()
    resolved_group_ids = _parse_group_ids(
        _get_config_value("sub2api_group_ids") if group_ids is None else group_ids
    )

    if not api_url:
        return False, "Sub2API API URL 未配置"
    if not api_key:
        return False, "Sub2API API Key 未配置"

    payload = _build_sub2api_account_payload(account, group_ids=resolved_group_ids)
    url = f"{api_url.rstrip('/')}/api/v1/admin/accounts"
    headers = _sub2api_headers(api_url, api_key)

    try:
        existing = _find_existing_sub2api_accounts(api_url, api_key, payload["name"])
        if existing:
            update_payload = {
                "credentials": payload["credentials"],
                "group_ids": payload["group_ids"],
            }
            random_proxy_id: int | None = None
            proxy_checked = False
            updated_ids: list[int] = []
            reset_ids: list[int] = []
            error_ids: list[int] = []
            for item in existing:
                account_id = int(item.get("id") or 0)
                if account_id <= 0:
                    continue
                item_payload = dict(update_payload)
                if not item.get("proxy_id"):
                    if not proxy_checked:
                        random_proxy_id = _pick_random_sub2api_proxy_id(api_url, api_key)
                        proxy_checked = True
                    if random_proxy_id is not None:
                        item_payload["proxy_id"] = random_proxy_id
                response = cffi_requests.put(
                    f"{url}/{account_id}",
                    headers=headers,
                    json=item_payload,
                    proxies=None,
                    verify=False,
                    timeout=30,
                    impersonate="chrome110",
                )
                if response.status_code not in (200, 201):
                    return False, _sub2api_error_message(
                        response, f"更新失败: HTTP {response.status_code}"
                    )
                updated_ids.append(account_id)
                has_error = (
                    str(item.get("status") or "").strip().lower() == "error"
                    or str(item.get("error_message") or "").strip()
                )
                ok, message = _reset_sub2api_account_state(
                    api_url, api_key, account_id, clear_error=has_error
                )
                if not ok:
                    return False, message
                reset_ids.append(account_id)
                if has_error:
                    error_ids.append(account_id)
            if updated_ids:
                suffix = (
                    f"#{updated_ids[0]}"
                    if len(updated_ids) == 1
                    else f"{len(updated_ids)} 个同名账号"
                )
                reset_suffix = (
                    "，已重置错误状态"
                    if error_ids
                    else ("，已恢复调度" if reset_ids else "")
                )
                return True, f"更新成功（已存在 {suffix}）{reset_suffix}"

        proxy_id = _pick_random_sub2api_proxy_id(api_url, api_key)
        if proxy_id is not None:
            payload["proxy_id"] = proxy_id
        response = cffi_requests.post(
            url,
            headers=headers,
            json=payload,
            proxies=None,
            verify=False,
            timeout=30,
            impersonate="chrome110",
        )

        if response.status_code in (200, 201):
            return True, "上传成功"

        return False, _sub2api_error_message(
            response, f"上传失败: HTTP {response.status_code}"
        )
    except Exception as exc:
        logger.error("Sub2API 上传异常: %s", exc)
        return False, f"Sub2API 上传失败: {exc}"
