"""给库里已有的 ChatGPT 账号补绑 TOTP 2FA。

和补 RT 一样按代价从低到高试两条路：

    ① 会话复用：拿库里的 session_token/access_token 恢复登录态直接 enroll。
       不发邮件、不碰密码页、不跑 PoW，几秒钟完事。会话还活着的号都走这条。

    ② 协议重登：会话过期时才走。邮箱 + 密码重跑一遍登录正式链再 enroll，
       要一次 PoW，多半还要收一封验证码邮件。

``replace_existing=True`` 只用于显式换绑：必须已有旧 TOTP，用旧码登录后
申请新因子；只有激活和复核都明确成功才覆盖库里的旧密钥。

密钥只在 enroll 响应里下发一次，服务端取不回。所以拿到就往 ``extra_json`` 里
写，写不进去这个号的 2FA 等于废了。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

from sqlmodel import Session

from core.db import AccountModel
from platforms.chatgpt.protocol import AuthFlow, Config
from platforms.chatgpt.protocol.two_factor import (
    TwoFactorBindResult,
    bind_totp_inline,
    bind_totp_via_login,
)
from platforms.chatgpt.protocol_log_relay import mirror_protocol_logs
from services.chatgpt_account_selection import (
    normalize_account_ids,
    select_chatgpt_accounts,
)
from services.chatgpt_account_purpose import mark_web_credentials_changed, web_access_token

logger = logging.getLogger(__name__)


def account_totp_secret(model: AccountModel) -> str:
    return str(model.get_extra().get("totp_secret") or "").strip()


def account_missing_two_factor(model: AccountModel) -> bool:
    return not account_totp_secret(model)


def account_has_two_factor(model: AccountModel) -> bool:
    return bool(account_totp_secret(model))


def _workspace_account_id(extra: dict) -> str:
    for key in ("workspace_account_id", "workspace_id"):
        value = str(extra.get(key) or "").strip()
        if value:
            return value

    team = extra.get("chatgpt_team")
    if isinstance(team, dict):
        for key in ("workspace_account_id", "workspace_id"):
            value = str(team.get(key) or "").strip()
            if value:
                return value

    plus_check = extra.get("plus_check")
    if isinstance(plus_check, dict):
        for key in ("workspace_account_id", "workspace_id"):
            value = str(plus_check.get(key) or "").strip()
            if value:
                return value

    local = extra.get("chatgpt_local")
    subscription = (
        local.get("subscription")
        if isinstance(local, dict) and isinstance(local.get("subscription"), dict)
        else {}
    )
    for key in ("workspace_account_id", "workspace_id"):
        value = str(subscription.get(key) or "").strip()
        if value:
            return value

    cache = extra.get("team_workspace_cache")
    if isinstance(cache, dict):
        workspace = cache.get("workspace")
        if isinstance(workspace, dict):
            for key in ("workspace_account_id", "workspace_id"):
                value = str(workspace.get(key) or "").strip()
                if value:
                    return value
    return ""


def select_two_factor_targets(
    session: Session,
    *,
    account_ids: Optional[Iterable[int]] = None,
    all_filtered: bool = False,
    email: str = "",
    status: str = "",
    plus_status: str = "",
    sms_verified: str = "",
    two_factor_status: str = "",
    quality_status: str = "",
    cleanup_status: str = "",
    only_missing_2fa: bool = True,
    replace_existing: bool = False,
) -> tuple[list[AccountModel], list[int]]:
    """挑出要绑 2FA 的号，返回 ``(账号列表, 找不到的 id)``。

    ``only_missing_2fa`` 是默认行为：库里已经有密钥的号再 enroll 一遍只会把用户
    手上的验证器废掉。手动对单个号操作时可以关掉，让它把"已绑"这个结论也跑出来。
    """
    if replace_existing:
        selected_ids = normalize_account_ids(account_ids)
        if not selected_ids:
            raise ValueError("换绑 2FA 必须显式选择账号，不能按筛选范围批量覆盖旧密钥")
        if all_filtered or any(
            value
            for value in (
                email,
                status,
                plus_status,
                sms_verified,
                two_factor_status,
                quality_status,
                cleanup_status,
            )
        ):
            raise ValueError("换绑 2FA 只接受明确的账号 ID，不能混用列表筛选")
        accounts, missing_ids = select_chatgpt_accounts(
            session,
            account_ids=selected_ids,
        )
        without_secret = [
            int(row.id)
            for row in accounts
            if row.id and not account_has_two_factor(row)
        ]
        if without_secret:
            ids = ", ".join(f"#{account_id}" for account_id in without_secret)
            raise ValueError(f"以下账号没有旧 TOTP 密钥，无法换绑: {ids}")
        return accounts, missing_ids

    return select_chatgpt_accounts(
        session,
        account_ids=account_ids,
        all_filtered=all_filtered,
        email=email,
        status=status,
        plus_status=plus_status,
        sms_verified=sms_verified,
        two_factor_status=two_factor_status,
        quality_status=quality_status,
        cleanup_status=cleanup_status,
        keep=account_missing_two_factor if only_missing_2fa else None,
    )


def bind_account_two_factor(
    *,
    email: str,
    password: str = "",
    extra: Optional[dict] = None,
    token: str = "",
    config: Optional[dict] = None,
    proxy: Optional[str] = None,
    allow_login: bool = True,
    log_fn: Optional[Callable[[str], None]] = None,
    task_control=None,
    attempt_id=None,
    replace_existing: bool = False,
) -> TwoFactorBindResult:
    """按账号字段绑 2FA，不落库（落库交给 ``build_extra_patch``）。

    只收纯数据不收 ORM 对象：这一趟要跑几十秒网络请求，调用方得以在这期间把
    数据库连接还回池子里。
    """
    extra = dict(extra or {})
    config = dict(config or _load_config())
    log = log_fn or logger.info
    action = "换绑2FA" if replace_existing else "绑2FA"

    existing = str(extra.get("totp_secret") or "").strip()
    if replace_existing and not existing:
        return TwoFactorBindResult(
            error_message="库里没有旧 TOTP 密钥，无法执行换绑"
        )
    if existing and not replace_existing:
        two_factor = extra.get("chatgpt_2fa")
        if isinstance(two_factor, dict) and two_factor.get("bound") is False:
            return TwoFactorBindResult(error_message="已有 TOTP 密钥，启用状态未确认，请在 ChatGPT 安全设置中核对")
        return TwoFactorBindResult(
            already_bound=True, secret=existing, error_message="库里已经有这个号的 TOTP 密钥"
        )

    session_token = str(extra.get("session_token") or "")
    access_token = str(extra.get("access_token") or token or "")
    device_id = str(extra.get("device_id") or "")
    workspace_account_id = _workspace_account_id(extra)

    result = TwoFactorBindResult(error_message="没有可用的绑定路径")
    if session_token or access_token:
        with mirror_protocol_logs(log_fn):
            result = _bind_via_session(
                email=email,
                session_token=session_token,
                access_token=access_token,
                device_id=device_id,
                proxy=proxy,
                log=log,
                replace_existing=replace_existing,
                account_id=workspace_account_id,
            )
        if result.ok or result.already_bound or result.secret:
            return result
        log(f"[{action}] 复用会话未果：{result.summary()}")
    else:
        log(f"[{action}] 库里没有 session_token / access_token，跳过会话复用")

    if not allow_login:
        return TwoFactorBindResult(error_message=f"{result.summary()}；已关闭协议重登")
    if not password:
        return TwoFactorBindResult(error_message=f"{result.summary()}；库里没有密码，无法协议重登")

    log(f"[{action}] 改走协议重登: {email}")
    mail_provider = (
        None
        if replace_existing
        else _resolve_mail_provider(
            email,
            extra=extra,
            config=config,
            proxy=proxy,
            log=log,
            task_control=task_control,
            attempt_id=attempt_id,
        )
    )
    with mirror_protocol_logs(log_fn):
        return bind_totp_via_login(
            Config(proxy=(proxy or "").strip() or None),
            email,
            password,
            mail_provider=mail_provider,
            env_overrides={"OTP_TIMEOUT": str(_otp_timeout(config)), "WEBUI_ALLOW_LOGIN": "1"},
            totp_secret=existing if replace_existing else "",
            replace_existing=replace_existing,
            account_id=workspace_account_id,
        )


def build_extra_patch(
    result: TwoFactorBindResult,
    *,
    replace_existing: bool = False,
    previous_secret: str = "",
) -> dict[str, Any]:
    """把绑定结果整理成可以合并进 ``extra_json`` 的补丁。

    没拿到密钥就只留一条留痕：用空串覆盖掉库里原有的 totp_secret 等于把号的
    2FA 弄成永久锁死状态。
    """
    checked_at = datetime.now(timezone.utc).isoformat()
    patch: dict[str, Any] = {}
    for key in ("access_token", "refresh_token", "session_token", "id_token"):
        value = str(getattr(result, key, "") or "").strip()
        if value:
            patch[key] = value
    if result.cookie_header:
        patch["cookies"] = result.cookie_header
    if result.device_id:
        patch["device_id"] = result.device_id
    workspace_account_id = str(result.workspace_account_id or "").strip()
    if workspace_account_id:
        patch["workspace_account_id"] = workspace_account_id
        patch["workspace_id"] = workspace_account_id

    if replace_existing:
        previous_secret = str(previous_secret or "").strip()
        if result.ok and result.secret and result.secret != previous_secret:
            patch["totp_secret"] = result.secret
            patch["two_factor_rotation"] = {
                "status": "completed",
                "message": "2FA 换绑成功",
                "at": checked_at,
            }
            patch["chatgpt_2fa"] = {
                "bound": True,
                "message": "2FA 换绑成功",
                "at": checked_at,
            }
            return patch

        if result.secret and result.secret != previous_secret:
            patch["two_factor_rotation"] = {
                "status": "pending_activation",
                "candidate_secret": result.secret,
                "previous_secret_preserved": bool(previous_secret),
                "message": result.summary(),
                "at": checked_at,
            }
            bound = bool(previous_secret)
        else:
            patch["two_factor_rotation"] = {
                "status": "failed_before_activation",
                "previous_secret_preserved": bool(previous_secret),
                "message": result.summary(),
                "at": checked_at,
            }
            bound = bool(previous_secret)
        patch["chatgpt_2fa"] = {
            "bound": bound,
            "message": result.summary(),
            "at": checked_at,
        }
        return patch

    if result.secret:
        patch["totp_secret"] = result.secret
    patch["chatgpt_2fa"] = {
        "bound": result.ok or result.already_bound,
        "message": result.summary(),
        "at": checked_at,
    }
    return patch


def apply_two_factor_result(
    model: AccountModel,
    result: TwoFactorBindResult,
    *,
    session: Optional[Session] = None,
    commit: bool = False,
    replace_existing: bool = False,
) -> dict[str, Any]:
    """把绑定结果落到账号行上，返回实际写入的补丁。"""
    extra = model.get_extra()
    previous_access_token = web_access_token(extra, model.token)
    patch = build_extra_patch(
        result,
        replace_existing=replace_existing,
        previous_secret=str(extra.get("totp_secret") or ""),
    )
    extra.update(patch)
    mark_web_credentials_changed(
        extra,
        previous_access_token,
        web_access_token(extra, model.token),
    )
    model.set_extra(extra)
    if patch.get("access_token"):
        model.token = str(patch["access_token"])
    model.updated_at = datetime.now(timezone.utc)
    if session is not None:
        session.add(model)
        if commit:
            session.commit()
    return patch


def _bind_via_session(
    *,
    email: str,
    session_token: str,
    access_token: str,
    device_id: str,
    proxy: Optional[str],
    log: Callable[[str], None],
    replace_existing: bool = False,
    account_id: str = "",
) -> TwoFactorBindResult:
    action = "换绑2FA" if replace_existing else "绑2FA"
    log(f"[{action}] 尝试复用已有会话: {email}")
    try:
        flow = AuthFlow(Config(proxy=(proxy or "").strip() or None))
        flow.from_existing_credentials(session_token, access_token, device_id)
    except Exception as exc:  # noqa: BLE001
        return TwoFactorBindResult(error_message=f"恢复会话失败: {exc}")
    if not flow.result.access_token:
        return TwoFactorBindResult(error_message="库里的 session/access token 已失效")
    return bind_totp_inline(
        flow,
        flow.result.access_token,
        replace_existing=replace_existing,
        account_id=account_id,
    )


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

    mail_provider, reason = resolve_otp_mail_provider(
        email,
        account_extra=extra,
        config=config,
        proxy=proxy,
        log_fn=log,
        task_control=task_control,
        attempt_id=attempt_id,
    )
    if mail_provider is None:
        log(f"[绑2FA] {email} 暂时读不到收件箱（{reason}），需要邮箱验证码时会失败")
    else:
        log(f"[绑2FA] 收件通道: {getattr(mail_provider, 'display_name', '邮箱')} → {email}")
    return mail_provider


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
