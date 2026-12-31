"""chatgpt2api Web pool: quota reads, scoped Session Token recovery and SMS-free refill.

Quota is image quota, not Codex quota. Recovery never re-logs in, deletes an
account, or calls a generation endpoint.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import threading
import time
from types import SimpleNamespace
from typing import Callable, Literal
from urllib.parse import urlsplit

import requests
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlmodel import Session, select

from core.config_store import config_store
from core.db import AccountModel, engine, retry_sqlite_locked
from core.proxy_utils import redact_url_credentials
from core.task_runtime import FatalPoolRegisterError, NonRetryableRegisterError, SkipCurrentAttemptRequested, StopTaskRequested
from platforms.chatgpt.status_probe import _decode_jwt_payload
from services.account_locks import get_account_lock
from services.chatgpt_account_purpose import is_web_pool_account, web_access_token, credential_fingerprint
from services.chatgpt_account_state import (
    DELETED_ACCOUNT_STATUS, INVALID_ACCOUNT_STATUS, NORMAL_ACCOUNT_STATUSES, is_account_deactivated_message,
)
from services.chatgpt_sync import _merge_account_credentials

SOURCE = "chatgpt_web_pool"
REGISTER_SOURCE = "chatgpt_web_pool_register"
PREFIX = "chatgpt_web_pool_"
_RECOVERABLE_LOCAL_STATUSES = NORMAL_ACCOUNT_STATUSES | {INVALID_ACCOUNT_STATUS, "expired"}
_LOCAL_PROBE_TTL_SECONDS = 3600
_LOCAL_PROBE_LIMIT = 10
_budget_lock = threading.Lock()


class PoolError(ValueError):
    """Messages must be safe for logs: no response bodies, tokens or URLs."""


class QuotaUnavailable(PoolError):
    """A valid remote response cannot be compared with a numeric quota goal."""


class WebPoolSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    base_url: str = ""
    admin_token: str = Field(default="", repr=False)
    target_mode: Literal["quota", "available_accounts"] = "quota"
    target_value: int = Field(default=100, ge=1, le=1000000)
    refill_below: int = Field(default=0, ge=0, le=1000000)  # 0 uses target_value (legacy behavior)
    interval_minutes: int = Field(default=30, ge=1, le=10080)
    max_attempts_per_run: int = Field(default=5, ge=0, le=100)  # 0 = no per-run count cap
    daily_registration_limit: int = Field(default=20, ge=0, le=1000)  # 0 = no daily cap
    max_consecutive_failures: int = Field(default=3, ge=0, le=10)  # 0 = no consecutive-failure cap
    delay_seconds: float = Field(default=5, ge=0, le=3600, allow_inf_nan=False)
    request_timeout: int = Field(default=60, ge=5, le=180)
    protocol: Literal["auto", "legacy", "yukkcat_v3"] = "auto"
    bind_2fa: bool = True

    @model_validator(mode="after")
    def validate_thresholds(self):
        if self.refill_below > self.target_value:
            raise ValueError("开始补号阈值不能高于补足目标；0 表示与目标相同")
        return self

    @property
    def start_threshold(self) -> int:
        return self.refill_below or self.target_value

    @field_validator("base_url")
    @classmethod
    def normalize_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value:
            return ""
        try:
            parts = urlsplit(value)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                raise ValueError
            if parts.username or parts.password or parts.query or parts.fragment:
                raise ValueError
            _ = parts.port
        except ValueError:
            raise ValueError("请填写不含用户名、密码、查询参数的 HTTP(S) 服务根地址") from None
        if parts.path.endswith(("/api/accounts", "/health")):
            raise ValueError("请填写服务根地址（可含反代前缀），不要填写 /api/accounts 或 /health")
        return value

    @field_validator("admin_token")
    @classmethod
    def normalize_token(cls, value: str) -> str:
        value = value.strip()
        if "\r" in value or "\n" in value:
            raise ValueError("管理员密钥不能包含换行")
        return value

    @classmethod
    def from_store(cls):
        return cls.model_validate({
            key: config_store.get(PREFIX + key, str(item.default))
            for key, item in cls.model_fields.items()
        })

    def public_dict(self) -> dict:
        return {**self.model_dump(exclude={"admin_token"}), "admin_token_configured": bool(self.admin_token)}

    def validate_connection(self) -> None:
        if not self.base_url or not self.admin_token:
            raise PoolError("请先配置 chatgpt2api 服务根地址和管理员密钥（不是普通用户 API Key）")

    @property
    def target_id(self) -> str:
        return hashlib.sha256(self.base_url.encode()).hexdigest()


def save_settings(settings: WebPoolSettings) -> None:
    config_store.set_many({
        PREFIX + key: ("1" if value else "0") if isinstance(value, bool) else str(value)
        for key, value in settings.model_dump().items()
    })


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def daily_used(day: str | None = None) -> int:
    if config_store.get(PREFIX + "budget_date", "") != (day or today()):
        return 0
    return max(0, int(config_store.get(PREFIX + "budget_used", "0")))


def reserve_registration(settings: WebPoolSettings, *, day: str | None = None) -> bool:
    with _budget_lock:
        day = day or today()
        used = daily_used(day)
        if settings.daily_registration_limit > 0 and used >= settings.daily_registration_limit:
            return False
        config_store.set_many({PREFIX + "budget_date": day, PREFIX + "budget_used": str(used + 1)})
        return True


def _release_registration(day: str) -> None:
    with _budget_lock:
        used = daily_used(day)
        if used:
            retry_sqlite_locked(config_store.set_many, {PREFIX + "budget_used": str(used - 1)})


def _quota(value) -> int:
    # Unknown/missing quota must never silently become zero and trigger spending.
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise PoolError("远端额度字段无效，停止补号；请检查 chatgpt2api 版本")
    try:
        return max(0, int(value))
    except (ValueError, TypeError):
        raise PoolError("远端额度字段无效，停止补号；请检查 chatgpt2api 版本") from None


def parse_items(data) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise PoolError("远端未返回 accounts.items，停止补号；请检查地址、鉴权及版本")
    items = data["items"]
    for item in items:
        if not isinstance(item, dict) or item.get("status") not in {"正常", "限流", "异常", "禁用"}:
            raise PoolError("远端账号状态格式不兼容，停止补号")
        if item.get("status") == "正常" and item.get("image_quota_unknown"):
            raise PoolError("远端存在图片额度未知的正常账号，停止自动补号；请先在远端确认额度")
        _quota(item.get("quota"))
    return items


def parse_v3_items(data) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise PoolError("远端 v3 账号列表格式不兼容")
    result = []
    for item in data["items"]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
            raise PoolError("远端 v3 账号缺少稳定 ID")
        status = item.get("backend_status")
        if status not in {"正常", "限流", "异常", "禁用"}:
            raise PoolError("远端 v3 账号状态格式不兼容")
        for key in ("available", "quota_unknown", "quota_unlimited"):
            if not isinstance(item.get(key), bool):
                raise PoolError("远端 v3 额度语义不兼容，未执行注册")
        result.append({
            "id": item["id"], "email": str(item.get("email") or ""),
            "user_id": str(item.get("user_id") or ""), "status": status,
            "quota": _quota(item.get("quota_remaining")), "available": item["available"],
            "image_quota_unknown": item["quota_unknown"], "quota_unlimited": item["quota_unlimited"],
        })
    return result


def summarize(items: list[dict]) -> dict:
    normal = [item for item in items if item["status"] == "正常"]
    return {
        "total_accounts": len(items),
        "normal_accounts": len(normal),
        "available_accounts": sum(_quota(item["quota"]) > 0 for item in normal),
        "remaining_quota": sum(_quota(item["quota"]) for item in normal),
        "limited_accounts": sum(item["status"] == "限流" for item in items),
        "abnormal_accounts": sum(item["status"] == "异常" for item in items),
        "disabled_accounts": sum(item["status"] == "禁用" for item in items),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


class WebPoolClient:
    def __init__(self, settings: WebPoolSettings):
        settings.validate_connection()
        self.settings = settings
        self._protocol = settings.protocol
        self.checkpoint: Callable[[], None] = lambda: None

    def _request(self, method: str, payload=None, *, path: str = "/api/accounts") -> dict:
        # Never follow redirects with account credentials. Ignore process-level
        # proxy/netrc: the explicitly configured management server is the target.
        self.checkpoint()
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.request(
                    method, self.settings.base_url + path,
                    headers={"Authorization": f"Bearer {self.settings.admin_token}", "Accept": "application/json"},
                    json=payload, timeout=self.settings.request_timeout, allow_redirects=False,
                )
                if response.status_code in {401, 403}:
                    raise PoolError("chatgpt2api 管理员鉴权失败，未执行后续注册")
                if not 200 <= response.status_code < 300:
                    raise PoolError(f"chatgpt2api 返回 HTTP {response.status_code}，停止本轮")
                try:
                    data = response.json()
                except ValueError:
                    raise PoolError("chatgpt2api 返回非 JSON（可能是登录页），停止本轮") from None
                if not isinstance(data, dict) or data.get("error") or data.get("detail") or data.get("success") is False:
                    raise PoolError("chatgpt2api 返回业务错误，停止本轮")
                return data
        except requests.RequestException as exc:
            raise PoolError(f"chatgpt2api 请求失败（{type(exc).__name__}），保留本地账号待重试") from None

    def _list_accounts(self) -> list[dict]:
        data = self._request("GET")
        items = data.get("items") if isinstance(data, dict) else None
        looks_v3 = isinstance(data, dict) and ("page_size" in data or (
            isinstance(items, list) and bool(items) and isinstance(items[0], dict) and "quota_remaining" in items[0]))
        if self._protocol == "auto":
            self._protocol = "yukkcat_v3" if looks_v3 else "legacy"
        if self._protocol == "legacy":
            if looks_v3:
                raise PoolError("远端是 yukkcat v3，请切换协议或使用自动识别")
            return parse_items(data)
        combined = parse_v3_items(data)
        for key in ("total", "page", "page_size"):
            if isinstance(data.get(key), bool) or not isinstance(data.get(key), int):
                raise PoolError("远端 v3 分页信息不完整，停止补号")
        total, size, page = data["total"], data["page_size"], data["page"]
        all_total = data.get("all_total", total)
        if (total < 0 or total > 100000 or not 1 <= size <= 500 or page != 1 or
                isinstance(all_total, bool) or not isinstance(all_total, int) or all_total != total or
                len(combined) > size):
            raise PoolError("远端 v3 分页范围无效或不是完整号池，停止补号")
        while len(combined) < total:
            page += 1
            if page > 10000:
                raise PoolError("远端分页过多，停止检查")
            following = self._request("GET", path=f"/api/accounts?page={page}&page_size={size}")
            if (following.get("total") != total or following.get("page") != page or
                    following.get("page_size") != size or following.get("all_total", total) != all_total):
                raise PoolError("检查期间远端号池或分页范围已变化，请稍后重试")
            more = parse_v3_items(following)
            if not more or len(more) > size:
                raise PoolError("远端 v3 分页提前结束，不能当作空号池")
            combined.extend(more)
        ids = [item["id"] for item in combined]
        if len(combined) != total or len(set(ids)) != total:
            raise PoolError("远端 v3 分页重复或不完整，停止补号")
        return combined

    def snapshot(self) -> dict:
        items = self._list_accounts()
        if self._protocol == "legacy":
            result = summarize(items)
            result.update(protocol="legacy", quota_known=True, unknown_quota_accounts=0, unlimited_accounts=0)
            return result
        available = [item for item in items if item["available"] and item["status"] == "正常"]
        unknown = sum(item["image_quota_unknown"] and not item["quota_unlimited"] for item in available)
        unlimited = sum(item["quota_unlimited"] for item in available)
        # A numeric target is not comparable with unknown/unlimited accounts;
        # expose those states instead of inventing 0 or infinity and spending.
        quota_known = not (unknown or unlimited)
        return {
            "total_accounts": len(items), "normal_accounts": sum(item["status"] == "正常" for item in items),
            "available_accounts": len(available),
            "remaining_quota": sum(item["quota"] for item in available) if quota_known else None,
            "known_remaining_quota": sum(item["quota"] for item in available if not item["image_quota_unknown"] and not item["quota_unlimited"]),
            "quota_known": quota_known, "unknown_quota_accounts": unknown, "unlimited_accounts": unlimited,
            "limited_accounts": sum(item["status"] == "限流" for item in items),
            "abnormal_accounts": sum(item["status"] == "异常" for item in items),
            "disabled_accounts": sum(item["status"] == "禁用" for item in items),
            "checked_at": datetime.now(timezone.utc).isoformat(), "protocol": "yukkcat_v3",
        }

    @staticmethod
    def _confirmed_item(item: dict, refresh_errors: int = 0) -> dict:
        ready = item["status"] == "正常" and _quota(item["quota"]) > 0 and not refresh_errors
        return {"imported": True, "ready": ready, "status": item["status"], "quota": _quota(item["quota"]), "refresh_errors": refresh_errors}

    @staticmethod
    def _match_item(items: list[dict], account: AccountModel, token: str) -> dict | None:
        matched = next((item for item in items if item.get("access_token") == token), None)
        if matched is not None:
            return matched
        # The remote refresh can rotate AT. Use a stable user/account id when
        # available, and require it together with the submitted email; email
        # alone is only a display hint and cannot confirm a rotated credential.
        user_id = str(account.user_id or account.get_extra().get("user_id") or "").strip()
        email = str(account.email or "").strip().lower()
        if not user_id or not email:
            return None
        return next((item for item in items if str(item.get("user_id") or "").strip() == user_id and str(item.get("email") or "").strip().lower() == email), None)

    def find_imported(self, account: AccountModel) -> dict | None:
        """Reconcile uncertain POSTs by token or stable identity before reimport."""
        if self._protocol == "yukkcat_v3":
            # Re-submit the exact same AT; v3 deduplicates its token fingerprint.
            return None
        extra = account.get_extra()
        token = str(extra.get("access_token") or extra.get("accessToken") or account.token or "").strip()
        items = parse_items(self._request("GET"))
        matched = self._match_item(items, account, token)
        return self._confirmed_item(matched) if matched is not None else None

    def _v3_confirmation(self, items: list[dict], remote_id: str, errors: list) -> dict:
        matched = next((item for item in items if item["id"] == remote_id), None)
        if matched is None:
            raise PoolError("远端 v3 未确认目标账号，保留本地待重试")
        ready = matched["available"] and matched["status"] == "正常" and not errors
        return {"imported": True, "ready": ready, "status": matched["status"],
                "quota": matched["quota"] if not matched["image_quota_unknown"] else None,
                "quota_unknown": matched["image_quota_unknown"], "quota_unlimited": matched["quota_unlimited"],
                "remote_id": remote_id, "protocol": "yukkcat_v3", "refresh_errors": len(errors)}

    @staticmethod
    def _validate_v3_mutation(data: dict, count_keys: tuple[str, ...]) -> None:
        for key in count_keys:
            if type(data.get(key)) is not int or data[key] < 0:
                raise PoolError("远端 v3 导入/更新计数字段不兼容")
        for key in ("updated_ids", "removed_ids", "errors", "events", "items"):
            if not isinstance(data.get(key), list):
                raise PoolError("远端 v3 导入/更新结果格式不兼容")
        for key in ("updated_ids", "removed_ids"):
            if any(not isinstance(value, str) or not value.strip() for value in data[key]):
                raise PoolError("远端 v3 返回无效账号 ID")

    def _upload_v3(self, account: AccountModel, token: str) -> dict:
        # Chat2API owns abnormal-account cleanup. The local uploader never
        # looks up or edits a remote record by ID; IDs here only confirm receipts.
        data = self._request("POST", {"accounts": [{"access_token": token, "email": account.email}],
                                      "sync_after_import": True, "return_items": True})
        self._validate_v3_mutation(data, ("added", "skipped", "synced"))
        ids, removed, errors = data.get("updated_ids"), data.get("removed_ids"), data.get("errors")
        if (not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str) or
                not isinstance(removed, list) or not isinstance(errors, list)):
            raise PoolError("远端 v3 导入返回格式不兼容，保留本地账号待复核")
        if ids[0] in removed:
            raise PoolError("远端 v3 导入账号已被移除，未计为成功")
        return self._v3_confirmation(parse_v3_items(data), ids[0], errors)

    def upload(self, account: AccountModel) -> dict:
        extra = account.get_extra()
        token = str(extra.get("access_token") or extra.get("accessToken") or account.token or "").strip()
        if not token:
            raise PoolError("本地账号缺少 Web access_token，不能上传")
        if self._protocol == "yukkcat_v3":
            return self._upload_v3(account, token)
        # Deliberately do not send password, mailbox credentials, RT, cookies or
        # global configuration. chatgpt2api accepts access_token-only imports.
        data = self._request("POST", {"accounts": [{"access_token": token, "email": account.email}]})
        if not all(isinstance(data.get(key), int) and not isinstance(data[key], bool) and data[key] >= 0 for key in ("added", "skipped", "refreshed")):
            raise PoolError("远端上传结果格式不兼容，保留本地账号待确认")
        if not isinstance(data.get("errors"), list):
            raise PoolError("远端上传结果缺少 errors，保留本地账号待确认")
        items = parse_items(data)
        matched = self._match_item(items, account, token)
        if matched is None:
            raise PoolError("上传后远端未确认该 access_token，保留本地账号待重试")
        return self._confirmed_item(matched, len(data["errors"]))


def remember_snapshot(settings: WebPoolSettings, snapshot: dict) -> None:
    config_store.set_many({PREFIX + "last_snapshot": json.dumps({"target_id": settings.target_id, **snapshot}, ensure_ascii=False)})


def last_snapshot(settings: WebPoolSettings) -> dict | None:
    try:
        value = json.loads(config_store.get(PREFIX + "last_snapshot", "{}"))
    except (ValueError, TypeError):
        return None
    if not isinstance(value, dict) or value.get("target_id") != settings.target_id:
        return None
    return {key: value[key] for key in ("total_accounts", "normal_accounts", "available_accounts", "remaining_quota", "known_remaining_quota", "quota_known", "unknown_quota_accounts", "unlimited_accounts", "protocol", "limited_accounts", "abnormal_accounts", "disabled_accounts", "checked_at") if key in value}


def check_quota(settings: WebPoolSettings) -> dict:
    snapshot = WebPoolClient(settings).snapshot()
    remember_snapshot(settings, snapshot)
    return snapshot


def _known_quota_lower_bound(snapshot: dict) -> int | None:
    if snapshot.get("quota_known") is not False:
        return None
    value = snapshot.get("known_remaining_quota")
    return None if value is None else _quota(value)


def _target_measure(settings: WebPoolSettings, snapshot: dict) -> int:
    key = "remaining_quota" if settings.target_mode == "quota" else "available_accounts"
    value = snapshot.get(key)
    if value is None or (settings.target_mode == "quota" and snapshot.get("quota_known") is False):
        raise QuotaUnavailable("远端存在未知/无限图片额度，无法比较数值目标；请核对额度或改用可用账号数模式")
    return _quota(value)


def target_reached(settings: WebPoolSettings, snapshot: dict) -> bool:
    if settings.target_mode == "quota":
        known = _known_quota_lower_bound(snapshot)
        if known is not None and known >= settings.target_value:
            return True
    return _target_measure(settings, snapshot) >= settings.target_value


def should_start_refill(settings: WebPoolSettings, snapshot: dict) -> bool:
    if settings.target_mode == "quota":
        known = _known_quota_lower_bound(snapshot)
        if known is not None and known >= settings.start_threshold:
            return False
    return _target_measure(settings, snapshot) < settings.start_threshold


def _web_sync(extra: dict) -> dict:
    return (extra.get("sync_statuses") or {}).get("chatgpt2api") or {}


def _recovery_scope(row: AccountModel, extra: dict, settings: WebPoolSettings) -> bool:
    return (row.platform == "chatgpt" and is_web_pool_account(extra)
            and extra.get("chatgpt_web_pool_target") == settings.target_id
            and _web_sync(extra).get("target_id") in (None, "", settings.target_id))


def _normalized_email(value) -> str:
    return str(value or "").strip().casefold()


def _stable_user(value) -> str:
    value = str(value or "").strip()
    return value if value.startswith("user-") and len(value) > 5 else ""


def _jwt_identity(claims: dict) -> tuple[str, str]:
    auth = claims.get("https://api.openai.com/auth") or {}
    profile = claims.get("https://api.openai.com/profile") or {}
    ids = {_stable_user(auth.get(name)) for name in ("user_id", "chatgpt_user_id")} - {""} if isinstance(auth, dict) else set()
    if len(ids) > 1:
        raise PoolError("Web 凭证的用户身份字段冲突，保留待复核")
    email = _normalized_email(profile.get("email")) if isinstance(profile, dict) and profile.get("email_verified") is not False else ""
    return next(iter(ids), ""), email


def _recovery_material(row: AccountModel, extra: dict, settings: WebPoolSettings) -> tuple[str, str, str]:
    state = _web_sync(extra)
    session_token = str(extra.get("session_token") or extra.get("sessionToken") or "").strip()
    fingerprint = credential_fingerprint(web_access_token(extra, row.token))
    session_fingerprint = credential_fingerprint(session_token)
    key = credential_fingerprint(json.dumps([settings.target_id, fingerprint, session_fingerprint]))
    marker = state.get("auth_recovery") or {}
    return session_token, key, marker.get("outcome", "") if marker.get("key") == key else ""


def _locally_deactivated(extra: dict) -> bool:
    probe = extra.get("chatgpt_local") or {}
    for name in ("auth", "codex"):
        part = probe.get(name) or {}
        if part.get("state") == "account_deactivated" or is_account_deactivated_message(part.get("error_code"), part.get("message")):
            return True
    return False


def _recovery_eligible(row: AccountModel, extra: dict, settings: WebPoolSettings) -> bool:
    return (_recovery_scope(row, extra, settings)
            and row.status in _RECOVERABLE_LOCAL_STATUSES
            and not _locally_deactivated(extra)
            and bool(_recovery_material(row, extra, settings)[0]))


def _local_auth_observation(row: AccountModel, extra: dict) -> tuple[bool, str]:
    probe = extra.get("chatgpt_local") or {}
    auth = probe.get("auth") or {}
    failed = (row.status in {INVALID_ACCOUNT_STATUS, "expired"}
              or auth.get("http_status") == 401
              or auth.get("state") in {"unauthorized", "access_token_invalidated", "missing_access_token"})
    # Web verification doesn't overwrite shared Codex state. Only suppress the
    # same historical failure; a newer local probe or changed AT can reopen it.
    observed = [row.status, auth.get("state"), auth.get("http_status"), auth.get("checked_at"),
                probe.get("checked_at"), credential_fingerprint(web_access_token(extra, row.token))]
    return failed, credential_fingerprint(json.dumps(observed))


def _local_recovery_needed(row: AccountModel, extra: dict, settings: WebPoolSettings) -> bool:
    token = web_access_token(extra, row.token)
    expiry = _decode_jwt_payload(token).get("exp")
    failed, observation = _local_auth_observation(row, extra)
    return (not token or (type(expiry) in (int, float) and expiry <= datetime.now(timezone.utc).timestamp())
            or (failed and _web_sync(extra).get("local_auth_verified_observation") != observation)
            or _recovery_material(row, extra, settings)[2] in {"verified", "rejected"})


def _next_recovery(settings: WebPoolSettings, attempted: set[int], *, probe_existing: bool) -> tuple[int, bool] | None:
    with Session(engine) as session:
        rows = session.exec(select(AccountModel).where(AccountModel.platform == "chatgpt")
                            .where(AccountModel.status.in_(_RECOVERABLE_LOCAL_STATUSES)).order_by(AccountModel.id)).all()
    due: list[tuple[float, int]] = []
    now = datetime.now(timezone.utc).timestamp() if probe_existing else 0
    for row in rows:
        extra = row.get_extra()
        if row.id in attempted or not _recovery_eligible(row, extra, settings):
            continue
        if _recovery_material(row, extra, settings)[2] == "rejected":
            continue
        if _local_recovery_needed(row, extra, settings):
            return int(row.id), False
        state = _web_sync(extra)
        if probe_existing and state.get("imported"):
            # Older imports can contain an unexpired but revoked JWT. Check a
            # bounded number only when the pool has a gap; no remote ID needed.
            expiry = _decode_jwt_payload(web_access_token(extra, row.token)).get("exp")
            checked = state.get("local_auth_checked_ts")
            checked = checked if type(checked) in (int, float) else 0
            if type(expiry) in (int, float) and now - checked >= _LOCAL_PROBE_TTL_SECONDS:
                due.append((checked, int(row.id)))
    return (min(due)[1], True) if due else None


def _save_auth_recovery(account_id: int, settings: WebPoolSettings, key: str,
                        outcome: str, *, access_token: str = "") -> None:
    with Session(engine) as session:
        row = session.get(AccountModel, account_id)
        if row is None:
            raise PoolError("本地待恢复账号已删除")
        extra = row.get_extra()
        if (not _recovery_eligible(row, extra, settings)
                or _recovery_material(row, extra, settings)[1] != key):
            raise PoolError("Web 恢复期间本地账号、目标映射或凭证已变更，保留待复核")
        if access_token:
            _merge_account_credentials(row, SimpleNamespace(access_token=access_token))
            extra = row.get_extra()
            _, key, _ = _recovery_material(row, extra, settings)
        state = extra.setdefault("sync_statuses", {}).setdefault("chatgpt2api", {})
        state["target_id"] = settings.target_id
        if access_token:
            _, state["local_auth_verified_observation"] = _local_auth_observation(row, extra)
            state["local_auth_checked_ts"] = datetime.now(timezone.utc).timestamp()
        if outcome:
            state["auth_recovery"] = {"key": key, "outcome": outcome}
            state["ready"] = False
            if outcome == "deactivated":
                row.status = DELETED_ACCOUNT_STATUS
        else:
            state.pop("auth_recovery", None)
        row.set_extra(extra)
        row.updated_at = datetime.now(timezone.utc)
        session.add(row)
        session.commit()


def _recover_account(account_id: int, settings: WebPoolSettings, client: WebPoolClient, *,
                     probe_existing: bool, sync: bool) -> dict | None:
    from platforms.chatgpt.status_probe import _probe_backend_me
    from platforms.chatgpt.token_refresh import TokenRefreshManager

    def measure(token):
        client.checkpoint()
        try:
            return _probe_backend_me(token, proxy=None)
        except Exception as exc:
            raise PoolError(f"Web 凭证校验请求失败（{type(exc).__name__}），保留待重试") from None

    def deactivated(probe):
        return is_account_deactivated_message(probe.error_code, probe.message)

    with get_account_lock(account_id):
        with Session(engine) as session:
            row = session.get(AccountModel, account_id)
        if row is None:
            return None
        extra = row.get_extra()
        if not _recovery_eligible(row, extra, settings):
            return None
        session_token, key, outcome = _recovery_material(row, extra, settings)
        if outcome == "rejected" or (not probe_existing and not _local_recovery_needed(row, extra, settings)):
            return None
        current_at = web_access_token(extra, row.token)
        probe = None
        access_token = ""
        if (probe_existing or outcome == "verified") and current_at:
            access_token = current_at
            probe = measure(access_token)
            if deactivated(probe):
                _save_auth_recovery(account_id, settings, key, "deactivated")
                return None
            if probe.status_code == 401:
                probe = None
        if probe is None:
            client.checkpoint()
            refreshed = TokenRefreshManager().refresh_by_session_token(session_token)
            access_token = str(refreshed.access_token or "").strip() if refreshed.success else ""
            if not access_token:
                if refreshed.error_message in {"Session token 刷新失败: HTTP 401", "Session token 刷新失败: 未找到 accessToken"}:
                    _save_auth_recovery(account_id, settings, key, "rejected")
                    return None
                raise PoolError("Web Session Token 刷新未得到明确结果，保留待重试")
            probe = measure(access_token)
        if deactivated(probe):
            _save_auth_recovery(account_id, settings, key, "deactivated")
            return None
        if probe.status_code == 401:
            _save_auth_recovery(account_id, settings, key, "rejected")
            return None

        profile = probe.body_json
        if probe.status_code != 200 or not profile or profile.get("error") or profile.get("detail"):
            raise PoolError("Web 凭证未通过 /backend-api/me 校验，保留待重试")
        token_user, token_email = _jwt_identity(_decode_jwt_payload(access_token))
        profile_user = _stable_user(profile.get("id"))
        profile_email = _normalized_email(profile.get("email"))
        user_id = token_user or profile_user
        local_email = _normalized_email(row.email)
        old_user, _ = _jwt_identity(_decode_jwt_payload(web_access_token(extra, row.token)))
        if (not user_id or not (profile_email or token_email) or
                (token_user and profile_user and token_user != profile_user) or
                any(email and email != local_email for email in (profile_email, token_email)) or
                any(identity and identity != user_id for identity in (old_user, _stable_user(row.user_id)))):
            raise PoolError("Web 凭证未能确认绑定本地账号，未上传")
        with Session(engine) as session:
            duplicates = session.exec(select(AccountModel).where(AccountModel.platform == "chatgpt", AccountModel.id != account_id)).all()
        for duplicate in duplicates:
            dup_extra = duplicate.get_extra()
            if not _recovery_scope(duplicate, dup_extra, settings):
                continue
            if (local_email == _normalized_email(duplicate.email)
                    or user_id == _jwt_identity(_decode_jwt_payload(web_access_token(dup_extra, duplicate.token)))[0]):
                raise PoolError("本地 Web 账号身份不唯一，未同步")

        # An unchanged AT already accepted by Chat2API needs only a local
        # check. Changed/unsent tokens stay verified locally even if import fails.
        state = _web_sync(extra)
        already_sent = (state.get("imported") and not state.get("uncertain") and
                        (state.get("credential_fingerprint") == credential_fingerprint(access_token) or
                         (probe_existing and access_token == current_at and not state.get("needs_resync") and
                          not state.get("credential_fingerprint"))))
        _save_auth_recovery(account_id, settings, key, "" if already_sent else "verified", access_token=access_token)
        if already_sent or not sync:
            return {"ready": False, "local_verified": True}
        return upload_account(account_id, settings, client, recovered=True)


def _pending_accounts(settings: WebPoolSettings) -> list[AccountModel]:
    with Session(engine) as session:
        rows = session.exec(select(AccountModel).where(AccountModel.platform == "chatgpt")
                            .where(AccountModel.status.in_(["registered", "trial", "subscribed"]))
                            .order_by(AccountModel.id)).all()
    pending = []
    for row in rows:
        extra = row.get_extra()
        token = web_access_token(extra, row.token)
        if (not token or not is_web_pool_account(extra) or extra.get("chatgpt_web_pool_target") != settings.target_id
                or _locally_deactivated(extra)):
            continue
        syncs = extra.get("sync_statuses") or {}
        state = syncs.get("chatgpt2api") or {}
        fingerprint = state.get("credential_fingerprint")
        if (not state.get("imported") or state.get("needs_resync") or
                (fingerprint and fingerprint != credential_fingerprint(token))):
            pending.append(row)
    return pending


def pending_count(settings: WebPoolSettings) -> int:
    return len(_pending_accounts(settings))


def _record_upload(account_id: int, settings: WebPoolSettings, result: dict, *, sent_fingerprint: str = "") -> None:
    with Session(engine) as session:
        row = session.get(AccountModel, account_id)
        if row is None:
            raise PoolError("本地账号已删除，不能保存同步结果")
        extra = row.get_extra()
        previous = extra.setdefault("sync_statuses", {}).get("chatgpt2api") or {}
        if result.get("imported"):
            current_fingerprint = credential_fingerprint(web_access_token(extra, row.token))
            confirmed_fingerprint = sent_fingerprint or current_fingerprint
            changed_during_upload = confirmed_fingerprint != current_fingerprint
            state = {**previous, **result,
                     "credential_fingerprint": confirmed_fingerprint,
                     "needs_resync": changed_during_upload, "uncertain": False}
            if changed_during_upload:
                state["ready"] = False
            # A definitive receipt records the exact submitted credential even
            # if the remote account is not presently usable. No repeated import.
            if not changed_during_upload:
                state.pop("auth_recovery", None)
        else:
            # Keep prior confirmed remote identity for reconciliation; failed
            # resync must not lose the fact that the old credential was imported.
            state = {**previous, **result, "imported": bool(previous.get("imported")),
                     "needs_resync": bool(previous.get("imported")) or bool(previous.get("needs_resync")),
                     "ready": False}
        extra["sync_statuses"]["chatgpt2api"] = {
            **state, "target_id": settings.target_id, "checked_at": datetime.now(timezone.utc).isoformat(),
        }
        row.set_extra(extra)
        row.updated_at = datetime.now(timezone.utc)
        session.add(row)
        session.commit()


def upload_account(account_id: int, settings: WebPoolSettings, client: WebPoolClient, *, recovered: bool = False) -> dict:
    with get_account_lock(account_id):
        with Session(engine) as session:
            row = session.get(AccountModel, account_id)
        if row is None or not is_web_pool_account(row) or row.get_extra().get("chatgpt_web_pool_target") != settings.target_id:
            raise PoolError("账号用途或目标不匹配，拒绝上传")
        extra = row.get_extra()
        if not _recovery_scope(row, extra, settings) or row.status not in _RECOVERABLE_LOCAL_STATUSES or _locally_deactivated(extra):
            raise PoolError("本地账号已删除/停用或目标不匹配，拒绝上传")
        previous = _web_sync(extra)
        if recovered:
            if _recovery_material(row, extra, settings)[2] != "verified":
                raise PoolError("本地已校验凭证发生变更，拒绝上传")
        elif _local_recovery_needed(row, extra, settings):
            raise PoolError("本地凭证需要先恢复，拒绝直接上传")
        sent_fingerprint = credential_fingerprint(web_access_token(extra, row.token))
        try:
            result = client.find_imported(row) if previous.get("uncertain") else None
            if result is None:
                result = client.upload(row)
        except (StopTaskRequested, SkipCurrentAttemptRequested):
            # Remote update/import may already have happened; keep a safe retry
            # marker without claiming it was confirmed.
            _record_upload(account_id, settings, {"imported": False, "ready": False, "uncertain": True,
                                                  "message": "同步被中断，保留待复核"})
            raise
        except PoolError as exc:
            _record_upload(account_id, settings, {"imported": False, "ready": False, "uncertain": True, "message": str(exc)})
            raise
        # Save completed side effects before responding to stop requests.
        _record_upload(account_id, settings, result, sent_fingerprint=sent_fingerprint)
        return result


@dataclass
class PoolRunResult:
    attempts: int = 0
    registrations: int = 0
    success: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    reason: str = ""
    snapshot: dict | None = None
    refill_started: bool = False
    budget_exhausted: bool = False
    retryable_failure: bool = False
    error_count: int = 0
    non_retryable: bool = False

    def add_error(self, message: str) -> None:
        # An unlimited run must not retain an unlimited in-memory error array.
        self.error_count += 1
        self.errors.append(message)
        if len(self.errors) > 100:
            del self.errors[:-100]


def replenish(settings: WebPoolSettings, *, control, log: Callable, register: Callable, progress: Callable, should_continue: Callable, refill_active: bool = False) -> PoolRunResult:
    client = WebPoolClient(settings)
    result = PoolRunResult()
    upload_attempt_id: int | None = None
    def request_checkpoint():
        control.checkpoint(consume_skip=upload_attempt_id is not None, attempt_id=upload_attempt_id)
        if not should_continue():
            raise StopTaskRequested("配置已关闭或改变，停止后续远端请求")
    client.checkpoint = request_checkpoint
    failures = 0
    attempted: set[int] = set()
    pause = threading.Event()
    saved_metrics = None
    saved_at = 0.0

    def measure():
        nonlocal saved_metrics, saved_at
        control.checkpoint(consume_skip=False)
        result.snapshot = client.snapshot()
        metrics = {key: value for key, value in result.snapshot.items() if key != "checked_at"}
        now = time.monotonic()
        if metrics != saved_metrics or now - saved_at >= 60:
            remember_snapshot(settings, result.snapshot)
            saved_metrics, saved_at = metrics, now
        progress(result)
        quota = result.snapshot['remaining_quota']
        quota_label = '未知' if quota is None else str(quota)
        log(f"[Web 号池] 剩余图片额度 {quota_label}，可用账号 {result.snapshot['available_accounts']}")

    def may_attempt() -> bool:
        return settings.max_attempts_per_run == 0 or result.attempts < settings.max_attempts_per_run

    def failure_limit_reached() -> bool:
        return settings.max_consecutive_failures > 0 and failures >= settings.max_consecutive_failures

    def delay():
        # With no count bounds and immediate mock/invalid-provider failures,
        # delay=0 must not produce a tight retry loop. This is pacing, not a cap.
        seconds = settings.delay_seconds
        if settings.max_attempts_per_run == 0:
            seconds = max(seconds, 1.0 if failures else 0.25)
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            control.checkpoint(consume_skip=False)
            if not should_continue():
                raise StopTaskRequested("配置已关闭或改变，停止后续尝试")
            pause.wait(min(0.25, max(0, deadline - time.monotonic())))

    read_error = None
    try:
        measure()
    except PoolError as exc:
        # A failed remote read blocks import and registration, not local AT
        # recovery. In particular, auto protocol cannot be guessed on error.
        read_error = exc
    result.refill_started = refill_active
    probe_existing = False
    if result.snapshot is not None:
        try:
            result.refill_started |= should_start_refill(settings, result.snapshot)
            probe_existing = result.refill_started and not target_reached(settings, result.snapshot)
        except QuotaUnavailable:
            pass

    recovery_attempted: set[int] = set()
    probes = 0
    imported = False
    while may_attempt():
        candidate = _next_recovery(settings, recovery_attempted, probe_existing=probe_existing and probes < _LOCAL_PROBE_LIMIT)
        if candidate is None or not should_continue():
            break
        if recovery_attempted:
            delay()
        account_id, probe_current = candidate
        probes += probe_current
        recovery_attempted.add(account_id)
        result.attempts += 1
        attempt_id = control.start_attempt()
        upload_attempt_id = attempt_id
        try:
            progress(result)
            log(f"[Web 恢复] {'测活' if probe_current else '恢复'}本地账号 #{account_id}")
            uploaded = _recover_account(account_id, settings, client, probe_existing=probe_current, sync=read_error is None)
            if uploaded and uploaded["ready"]:
                imported = True
                result.success += 1
                log(f"[Web 恢复] 账号 #{account_id} 已同步并确认可用，不消耗注册预算")
            elif uploaded and uploaded.get("local_verified"):
                log(f"[Web 恢复] 账号 #{account_id} 凭证已在本地验证")
            elif uploaded:
                imported = True
                result.add_error(f"本地账号 #{account_id} 已验证，远端导入未确认可用")
            else:
                log(f"[Web 恢复] 账号 #{account_id} 未恢复，不消耗注册预算")
        except SkipCurrentAttemptRequested:
            result.skipped += 1
            log("[SKIP] 已跳过本次 Web 凭证恢复")
        except PoolError as exc:
            result.add_error(str(exc))
            result.reason = "Web 凭证恢复或远端状态未确认，停止本轮以免重复注册"
            result.retryable_failure = True
            return result
        finally:
            upload_attempt_id = None
            control.finish_attempt(attempt_id)
            progress(result)

    if read_error is not None:
        raise read_error
    if imported:
        measure()  # Recalculate aggregate quota after import, before registration.
    # Keep an already-latched refill going to its goal; evaluate even if
    # latched so unknown quota still blocks registrations.
    result.refill_started |= should_start_refill(settings, result.snapshot)

    def pending_accounts():
        return [row for row in _pending_accounts(settings)
                if not _local_recovery_needed(row, row.get_extra(), settings)]

    def resync_pending(row):
        state = (row.get_extra().get("sync_statuses") or {}).get("chatgpt2api") or {}
        return bool(state.get("imported") and (state.get("needs_resync") or (
            state.get("credential_fingerprint") and state["credential_fingerprint"] != credential_fingerprint(web_access_token(row.get_extra(), row.token)))))

    if not result.refill_started and not any(resync_pending(row) for row in pending_accounts()):
        result.reason = "远端额度未低于补号阈值，无需注册"
        progress(result)
        return result
    while may_attempt():
        control.checkpoint(consume_skip=False)
        if result.attempts > len(recovery_attempted):
            measure()  # Recheck after delay; other writers may have filled the pool.
        if not should_continue():
            result.reason = "自动巡检已关闭或配置已变更，不再注册/上传"
            break
        pending_rows = pending_accounts()
        # Forget confirmed rows between iterations; an unlimited run should not
        # accumulate every account ID ever uploaded in a process-local set.
        attempted.intersection_update(row.id for row in pending_rows)
        pending = [row for row in pending_rows if row.id not in attempted]
        resync = next((row for row in pending if resync_pending(row)), None)
        if (target_reached(settings, result.snapshot) or not result.refill_started) and resync is None:
            result.reason = "远端号池已达到目标" if result.refill_started else "未低于补号阈值，无需注册"
            break
        if failure_limit_reached():
            result.reason = "连续失败达到上限，停止本轮"
            break
        candidate = resync or next(iter(pending), None)
        result.attempts += 1
        progress(result)
        attempt_id = None
        try:
            if candidate is None:
                budget_day = today()
                if not reserve_registration(settings, day=budget_day):
                    result.attempts -= 1
                    result.reason = "达到每日注册尝试上限（UTC）"
                    result.budget_exhausted = True
                    break
                result.registrations += 1
                progress(result)
                log("[Web 注册] 邮箱注册，仅取 Web AT；禁止手机接码、Codex OAuth 和全局自动上传")
                try:
                    account_id = register(settings, control)
                except FatalPoolRegisterError as exc:
                    result.registrations -= 1
                    result.non_retryable = True
                    result.reason = f"不可重试，已中止本轮补号：{redact_url_credentials(exc)}"
                    result.add_error(result.reason)
                    log(f"[FAIL] {result.reason}")
                    try:
                        _release_registration(budget_day)
                    except Exception as error:
                        log(f"[WARN] 未能退回本次注册额度（{type(error).__name__}）")
                    break
                except NonRetryableRegisterError as exc:
                    log(f"[FAIL] 单号注册失败：{redact_url_credentials(exc)}")
                    account_id = None
                control.checkpoint()
                if account_id is None:
                    failures += 1
                    result.add_error("本次 Web 注册未取得 access_token")
                    log(f"[FAIL] 第 {result.attempts} 次尝试未取得 Web AT；连续失败 {failures} 次")
                    if may_attempt() and not failure_limit_reached():
                        delay()
                    continue
            else:
                account_id = int(candidate.id)
                log(f"[Web 补传] 优先上传本地待同步账号 #{account_id}，不重复注册")
            attempted.add(account_id)
            control.checkpoint()
            if not should_continue():
                result.reason = "配置已关闭或变更，账号已留在本地待上传"
                break
            # Re-read immediately before sending credentials: a separate registrar
            # may already have filled the target during our registration.
            measure()
            if target_reached(settings, result.snapshot) and resync is None:
                result.reason = "远端已达标，新账号保留本地待下次补传"
                break
            attempt_id = control.start_attempt()
            upload_attempt_id = attempt_id
            control.checkpoint(attempt_id=attempt_id)
            uploaded = upload_account(account_id, settings, client)
            if uploaded["ready"]:
                result.success += 1
                failures = 0
                log(f"[Web 上传] 账号 #{account_id} 已确认正常，图片额度 {uploaded['quota']}")
            else:
                failures += 1
                result.add_error(f"账号 #{account_id} 已入池但未确认可用（{uploaded['status']}，额度 {uploaded['quota']}）")
                log("[Web 上传] 已入池但未确认可用，不计为补号成功")
            measure()  # Verify actual pool, not estimated per-account quota.
        except StopTaskRequested:
            raise
        except SkipCurrentAttemptRequested:
            result.skipped += 1
            failures += 1
            log("[SKIP] 跳过本次操作；已注册账号仍保留本地")
        except QuotaUnavailable:
            raise
        except PoolError as exc:
            result.add_error(str(exc))
            result.reason = "远端查询/上传未确认，停止本轮以免重复注册"
            result.retryable_failure = True
            break
        finally:
            upload_attempt_id = None
            if attempt_id is not None:
                control.finish_attempt(attempt_id)
            progress(result)
        if target_reached(settings, result.snapshot) and not any(
            row.id not in attempted and resync_pending(row) for row in pending_accounts()
        ):
            result.reason = "远端号池已达到目标"
            break
        if may_attempt() and not failure_limit_reached():
            delay()
    if not result.reason:
        result.reason = "远端号池已达到目标" if target_reached(settings, result.snapshot) else "达到每轮尝试上限，剩余缺口留待下轮"
    progress(result)
    return result
