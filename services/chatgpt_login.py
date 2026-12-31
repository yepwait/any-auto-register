"""登录已有 ChatGPT 账号并补齐 Web 凭证。

导入的账号常常只有邮箱、密码和 TOTP 密钥，没有 access_token / session_token。
这里用协议层完整跑一遍已有账号登录链，把 AT、RT、Session Token 和 cookies
一起写回 ``extra_json``。

登录和注册是两条语义完全不同的路径：目标邮箱在 OpenAI 侧不存在时，这里必须
明确失败，不能顺手把号注册出来。
"""

from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from sqlmodel import Session

from core.db import AccountModel
from core.task_runtime import TaskInterruption
from platforms.chatgpt.protocol import AuthFlow, Config
from platforms.chatgpt.protocol_log_relay import mirror_protocol_logs
from platforms.chatgpt.rt_backfill import MailboxUnavailableProvider
from services.chatgpt_account_purpose import (
    is_web_pool_account,
    mark_web_credentials_changed,
    web_access_token,
)
from services.chatgpt_account_state import (
    DELETED_ACCOUNT_STATUS,
    INVALID_ACCOUNT_STATUS,
    REGISTERED_ACCOUNT_STATUS,
    is_account_deactivated_message,
)

logger = logging.getLogger(__name__)


def _access_token_expired(token: str, *, skew_seconds: int = 60) -> bool:
    """Return whether a JWT access token is expired or about to expire."""

    try:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return False
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("utf-8")))
        expiry = claims.get("exp") if isinstance(claims, dict) else None
    except Exception:
        return False
    if type(expiry) not in (int, float):
        return False
    return float(expiry) <= time.time() + skew_seconds


@dataclass
class ChatGPTLoginResult:
    """一次账号登录的结果。

    失败时也可能带回半套凭证（例如 AT 已刷新、末段 session 请求失败），
    调用方可以只写非空字段，不能拿空串覆盖库里已有的值。
    """

    success: bool
    email: str = ""
    access_token: str = ""
    refresh_token: str = ""
    session_token: str = ""
    id_token: str = ""
    cookie_header: str = ""
    totp_secret: str = ""
    error_message: str = ""
    account_deleted: bool = False

    def summary(self) -> str:
        if self.success:
            return "登录成功，凭证已更新"
        if self.account_deleted:
            return f"账号已被删除或停用（{self.error_message or '登录失败'}）"
        return self.error_message or "登录失败"


def login_account(
    *,
    email: str,
    password: str = "",
    extra: Optional[dict] = None,
    config: Optional[dict] = None,
    proxy: Optional[str] = None,
    log_fn: Optional[Callable[[str], None]] = None,
    task_control=None,
    attempt_id=None,
) -> ChatGPTLoginResult:
    """用邮箱 + 密码 + TOTP 登录，不落库（落库交给 ``apply_login_result``）。"""
    email = str(email or "").strip()
    password = str(password or "").strip()
    extra = dict(extra or {})
    config = dict(config or _load_config())
    log = log_fn or logger.info

    if not email:
        return ChatGPTLoginResult(success=False, error_message="账号没有邮箱，无法登录")
    if not password:
        return ChatGPTLoginResult(
            success=False, email=email, error_message="账号没有密码，无法登录"
        )

    totp_secret = str(extra.get("totp_secret") or "").strip()
    credential_only = bool(totp_secret)
    web_only = is_web_pool_account(extra)
    if web_only:
        log("[登录] Web 池账号：只续期 Web AT/Session，不跑 Codex OAuth，不接手机短信")
    if credential_only:
        log("[登录] 使用账号密码 + TOTP 登录，不读取邮箱验证码")
        mail_provider = None
    else:
        mail_provider = _resolve_mail_provider(
            email,
            extra=extra,
            config=config,
            proxy=proxy,
            log=log,
            task_control=task_control,
            attempt_id=attempt_id,
        )

    flow = AuthFlow(
        Config(proxy=(proxy or "").strip() or None),
        sms_callback=(
            None
            if web_only
            else _build_sms_callback(config, proxy=proxy, log=log, task_control=task_control)
        ),
        env_overrides=_env_overrides(config, web_only=web_only),
        account_callback=lambda _email: {
            "password": password,
            "totp_secret": totp_secret,
        },
    )
    if totp_secret:
        flow.result.totp_secret = totp_secret

    result = ChatGPTLoginResult(success=False, email=email, totp_secret=totp_secret)
    failure = ""
    try:
        with mirror_protocol_logs(log_fn):
            auth = flow.run_protocol_login(mail_provider, email, password)
    except TaskInterruption:
        raise
    except Exception as exc:  # noqa: BLE001
        failure = str(exc) or exc.__class__.__name__
        log(f"[登录] {email} 登录链报错: {failure}")
        auth = flow.result

    _absorb(result, auth)
    if not result.totp_secret:
        result.totp_secret = str(getattr(auth, "totp_secret", "") or "").strip()

    # Web 登录必须拿到 session_token；只有 AT/RT 时仍算失败，调用方会继续
    # 留在“缺登录凭证”队列里，避免把半套凭证误报成登录成功。
    result.success = bool(result.access_token and result.session_token)
    if not result.success:
        result.error_message = failure or "登录流程结束，但没有拿到有效凭证"
        result.account_deleted = is_account_deactivated_message("", failure)
    return result


def build_extra_patch(result: ChatGPTLoginResult) -> dict[str, Any]:
    """把登录结果整理成可合并进 ``extra_json`` 的补丁。"""
    patch: dict[str, Any] = {}
    for key in ("access_token", "refresh_token", "session_token", "id_token"):
        value = str(getattr(result, key, "") or "").strip()
        if value:
            patch[key] = value
    if result.cookie_header:
        patch["cookies"] = result.cookie_header
    if result.totp_secret:
        patch["totp_secret"] = result.totp_secret
    if result.refresh_token:
        patch["chatgpt_has_refresh_token_solution"] = True
    patch["chatgpt_login"] = {
        "ok": result.success,
        "message": result.summary(),
        "at": datetime.now(timezone.utc).isoformat(),
    }
    return patch


def apply_login_result(
    model: AccountModel,
    result: ChatGPTLoginResult,
    *,
    session: Optional[Session] = None,
    commit: bool = False,
) -> dict[str, Any]:
    """把登录结果写回账号行，返回实际写入的补丁。"""
    patch = build_extra_patch(result)
    extra = model.get_extra()
    previous_token = web_access_token(extra, model.token)
    extra.update(patch)
    mark_web_credentials_changed(extra, previous_token, web_access_token(extra, model.token))
    model.set_extra(extra)
    if patch.get("access_token"):
        model.token = patch["access_token"]

    status = str(getattr(model, "status", "") or "").lower()
    if result.account_deleted:
        model.status = DELETED_ACCOUNT_STATUS
    elif result.success and status in {INVALID_ACCOUNT_STATUS, DELETED_ACCOUNT_STATUS, ""}:
        model.status = REGISTERED_ACCOUNT_STATUS
    model.updated_at = datetime.now(timezone.utc)

    if session is not None:
        session.add(model)
        if commit:
            session.commit()
    return patch


def account_has_login_session(model: AccountModel) -> bool:
    """是否已有可直接使用的 Web 登录凭证。

    只认 AT + Session 同时存在；只有其中一个（或只有 RT）的账号仍然需要
    补登录，不能因为历史审计字段写着成功就跳过。
    """
    extra = model.get_extra()
    access_token = str(extra.get("access_token") or model.token or "").strip()
    has_access = bool(access_token) and not _access_token_expired(access_token)
    has_session = bool(str(extra.get("session_token") or "").strip())
    return has_access and has_session


def _absorb(result: ChatGPTLoginResult, auth) -> None:
    for attr in ("access_token", "refresh_token", "session_token", "id_token", "cookie_header"):
        value = str(getattr(auth, attr, "") or "").strip()
        if value:
            setattr(result, attr, value)


def _resolve_mail_provider(
    email: str,
    *,
    extra: dict,
    config: dict,
    proxy: Optional[str],
    log: Callable[[str], None],
    task_control,
    attempt_id,
):
    from services.chatgpt_otp_mailbox import resolve_otp_mail_provider

    provider, reason = resolve_otp_mail_provider(
        email,
        account_extra=extra,
        config=config,
        proxy=proxy,
        log_fn=log,
        task_control=task_control,
        attempt_id=attempt_id,
    )
    if provider is not None:
        log(f"[登录] 收件通道: {getattr(provider, 'display_name', '邮箱')} → {email}")
        return provider
    log(f"[登录] {email} 暂时读不到收件箱（{reason}），需要邮箱验证码时会明确失败")
    return MailboxUnavailableProvider(email, reason)


def _build_sms_callback(config: dict, *, proxy: Optional[str], log: Callable[[str], None], task_control):
    from services.sms_service import build_phone_callback, resolve_sms_settings

    settings = resolve_sms_settings(config)
    return build_phone_callback(
        settings,
        log_fn=lambda message: log(f"[登录][接码] {message}"),
        proxy=proxy,
        task_control=task_control,
    )


def _env_overrides(config: dict, *, web_only: bool = False) -> dict[str, str]:
    overrides = {
        "WEBUI_ALLOW_LOGIN": "1",
        # 登录失败不能悄悄走注册链；目标邮箱不存在时直接报错。
        "PROTOCOL_LOGIN_NO_SIGNUP": "1",
        "OAUTH_REFRESH_ONLY": "0",
        "OAUTH_CODEX_RT_EXCHANGE": "1",
        "OAUTH_CODEX_RT_ALLOW_RETRY": "1",
        # 先拿 Web session，再去换 Codex RT；RT 换不到不能把已到手的
        # access_token / session_token 一起丢掉。
        "OAUTH_CODEX_RT_BEFORE_CALLBACK": "0",
        "OAUTH_CODEX_PROMPT": "",
        "OTP_TIMEOUT": str(_otp_timeout(config)),
    }
    if web_only:
        # Web 池账号没有 RT，也不应该为了 RT 去跑 Codex OAuth：
        # 那条链经常落到 add-phone，把一次普通的 Web AT 续期拖成短信接码。
        overrides.update({
            "OAUTH_REFRESH_ONLY": "0",
            "OAUTH_CODEX_RT_EXCHANGE": "0",
            "OAUTH_CODEX_RT_BEFORE_CALLBACK": "0",
            "OAUTH_CODEX_RT_ALLOW_RETRY": "0",
            "OAUTH_CODEX_ADD_PHONE_REFRESH_RETRY": "0",
            "OPENAI_DISABLE_PHONE_VERIFICATION": "1",
            "OPENAI_PHONE_NUMBER": "",
            "OPENAI_PHONE_OTP": "",
            "OPENAI_PHONE_OTP_CMD": "",
        })
        return overrides
    for config_key, env_key in (
        ("sms_per_phone_timeout", "OPENAI_PHONE_OTP_TIMEOUT"),
        ("sms_max_phone_attempts", "OPENAI_PHONE_MAX_ATTEMPTS"),
        ("sms_code_retries_per_phone", "OPENAI_PHONE_OTP_CODE_RETRIES"),
        ("chatgpt_phone_number", "OPENAI_PHONE_NUMBER"),
    ):
        value = str(config.get(config_key) or "").strip()
        if value:
            overrides[env_key] = value
    return overrides


def _otp_timeout(config: dict) -> int:
    for key in ("mailbox_otp_timeout_seconds", "email_otp_timeout_seconds", "otp_timeout"):
        try:
            seconds = int(str(config.get(key) or "").strip())
        except ValueError:
            continue
        if seconds > 0:
            return seconds
    return 180


def _load_config() -> dict:
    from core.config_store import config_store

    return config_store.get_all() or {}
