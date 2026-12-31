"""给 ChatGPT 账号程序化绑定 TOTP 双因素。

一共三个接口：``enroll_totp`` 是真正干活的三步（查已绑 → enroll → activate），
``bind_totp_inline`` 和 ``bind_totp_via_login`` 只是两种「怎么弄到 access_token」
的办法，弄到之后动作完全一样。

``replace_existing=True`` 是显式换绑：跳过「已绑就不做」的预检，使用旧 TOTP
完成必要登录后 enroll 一个新因子。只有 activate 明确返回成功并复核通过，调用方
才可以替换数据库里的旧密钥。

    快路径 ``bind_totp_inline``
        复用刚跑完注册的那条 flow 和它的 access_token 直接 enroll。注册链几十秒前
        才做完 OTP 验证 + create_account，服务端眼里这就是"最近认证过"，
        enroll 要的 recent-auth 条件本来就满足。零 PoW、零邮件，几秒钟完事。

    慢路径 ``bind_totp_via_login``
        快路径失败、或者给库里的老号补绑时才走：新起一条 AuthFlow 重跑登录正式链
        （PoW + 可能一封验证码邮件），拿到 access_token 再 enroll。

★ secret 只在 enroll 响应里下发一次，服务端不存明文、任何接口都取不回。丢了
  等于这个号的 2FA 永久锁死。所以两条路都在拿到 secret 的第一时间写进
  ``flow.result.totp_secret``，调用方负责立刻落库。

★ 绑定即生效：之后该号所有登录都要过 mfa-challenge，靠
  ``AuthFlow.submit_mfa_totp`` 用同一个 secret 算码通过。
"""

from __future__ import annotations

import logging
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Optional

from platforms.chatgpt.protocol.auth_flow import AuthFlow, LoginStateInvalidError
from platforms.chatgpt.protocol.config import Config
from platforms.chatgpt.protocol.mail_provider import MailProvider
from platforms.chatgpt.protocol.response_summary import describe_error
from platforms.chatgpt.protocol.totp import totp_now

logger = logging.getLogger(__name__)

MFA_INFO_URL = "https://chatgpt.com/backend-api/accounts/mfa_info"
MFA_ENROLL_URL = "https://chatgpt.com/backend-api/accounts/mfa/enroll"
MFA_ACTIVATE_URL = "https://chatgpt.com/backend-api/accounts/mfa/user/activate_enrollment"

# 登录链走到一半发现号早就绑过了。这不是失败，调用方要能和真失败分开。
_ALREADY_BOUND = "该号已启用 2FA（登录直接进 mfa-challenge），无需重复绑定"


@dataclass
class TwoFactorBindResult:
    """绑定结果。

    ``already_bound`` 和失败要分开看：服务端不下发第二次 secret，已绑的号再
    enroll 一遍只会把它的验证器废掉，所以这种情况必须当"不用做"而不是"没做成"。
    """

    ok: bool = False
    secret: str = ""
    factor_id: str = ""
    already_bound: bool = False
    error_message: str = ""
    access_token: str = ""
    refresh_token: str = ""
    session_token: str = ""
    id_token: str = ""
    cookie_header: str = ""
    device_id: str = ""
    workspace_account_id: str = ""

    def summary(self) -> str:
        if self.already_bound:
            return "账号已绑定 2FA（密钥无法从服务端取回）"
        if self.ok:
            return "2FA 绑定成功"
        return self.error_message or "2FA 绑定失败"


def _with_flow_credentials(result: TwoFactorBindResult, auth: Any) -> TwoFactorBindResult:
    """Carry credentials refreshed or created by the login flow back to the caller."""

    for attr in (
        "access_token",
        "refresh_token",
        "session_token",
        "id_token",
        "cookie_header",
        "device_id",
    ):
        raw = getattr(auth, attr, "")
        if not isinstance(raw, str):
            continue
        value = raw.strip()
        if value:
            setattr(result, attr, value)
    return result


def _resolve_team_workspace_id(
    flow: AuthFlow,
    access_token: str,
    fallback: str,
) -> str:
    """Read the active Team workspace with the freshly established login session."""

    fallback = str(fallback or "").strip()
    try:
        from services.chatgpt_team import (
            ACCOUNTS_CHECK_URL,
            team_workspace_from_accounts_check,
        )

        response = flow.session.get(
            ACCOUNTS_CHECK_URL,
            headers=_mfa_headers(flow, ACCOUNTS_CHECK_URL, access_token),
            timeout=30,
        )
        if response.status_code != 200:
            return fallback
        payload = response.json() or {}
        if not isinstance(payload, dict):
            return fallback
        workspace = team_workspace_from_accounts_check(payload)
        return str(workspace.get("workspace_id") or "").strip() or fallback
    except Exception:
        return fallback


def enroll_totp(
    flow: AuthFlow,
    access_token: str,
    *,
    replace_existing: bool = False,
    account_id: str = "",
) -> TwoFactorBindResult:
    """查已绑 → enroll → activate → 复核。

    整条链只用 ``flow.session`` 和 Bearer token，不碰 authorize 状态机，所以
    快慢两条路都能直接调。

    ``replace_existing`` 绕开预检并启用更严格的激活响应校验。调用方必须先确认
    账号已有旧 TOTP，且只能在新因子成功激活后覆盖旧密钥。
    """
    token = (access_token or "").strip()
    if not token:
        return TwoFactorBindResult(error_message="没有 access_token，无法调用 mfa 接口")

    if not replace_existing:
        already, probe_error = _probe_existing_totp(
            flow,
            token,
            account_id=account_id,
        )
        if already:
            return TwoFactorBindResult(ok=False, already_bound=True)
        if probe_error:
            return TwoFactorBindResult(error_message=f"无法确认现有 2FA 状态（{probe_error}）")

    enrollment, error = _enroll(flow, token, account_id=account_id)
    if error:
        return TwoFactorBindResult(error_message=error)

    secret = enrollment["secret"]
    # 把 secret 挂到 result 上要抢在 activate 之前：activate 再失败这个号也已经
    # 有了一个待激活的 totp factor，密钥丢了就再也补不回来。
    flow.result.totp_secret = secret

    try:
        code = totp_now(secret)
    except Exception as exc:  # noqa: BLE001
        return TwoFactorBindResult(
            secret=secret, error_message=f"enroll 给的密钥算不出动态码（不是合法 Base32）: {exc}"
        )

    result = TwoFactorBindResult(secret=secret, factor_id=enrollment["factor_id"])
    try:
        result.error_message = _activate(
            flow,
            token,
            code,
            enrollment["session_id"],
            require_success=replace_existing,
            account_id=account_id,
        )
    except Exception as exc:  # noqa: BLE001
        result.error_message = f"TOTP 激活请求异常（{type(exc).__name__}），已保留密钥"
    if result.error_message:
        return result

    result.error_message = _confirm(flow, token, account_id=account_id)
    result.ok = not result.error_message
    return result


def _access_token_expired(token: str, *, skew_seconds: int = 60) -> bool:
    import base64
    import json

    parts = str(token or "").split(".")
    if len(parts) < 2:
        return False
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        exp = int(claims.get("exp") or 0)
    except Exception:
        return False
    return bool(exp and exp <= int(time.time()) + skew_seconds)


def bind_totp_inline(
    flow: AuthFlow,
    access_token: str = "",
    *,
    replace_existing: bool = False,
    account_id: str = "",
) -> TwoFactorBindResult:
    """快路径：直接用注册那条 flow 绑，不重新登录。

    任何异常都收成失败结果返回 —— 这一步跑在"号已经注册成功"之后，绝不能因为
    没绑上 2FA 就把号一起丢掉，调用方看结果决定要不要回落慢路径。
    """
    try:
        token = (access_token or "").strip() or (flow.result.access_token or "").strip()
        if _access_token_expired(token):
            return TwoFactorBindResult(
                error_message="Web access_token 已过期，session 无法换出新 token，需要重新登录"
            )
        if not token:
            return TwoFactorBindResult(error_message="注册会话没有 access_token")
        result = enroll_totp(
            flow,
            token,
            replace_existing=replace_existing,
            account_id=account_id,
        )
        return _with_flow_credentials(result, flow.result)
    except Exception as exc:  # noqa: BLE001
        return TwoFactorBindResult(error_message=f"快路径异常: {exc}")


def bind_totp_via_login(
    config: Config,
    email: str,
    password: str,
    *,
    mail_provider: Optional[MailProvider] = None,
    env_overrides: Optional[dict] = None,
    sms_callback: Optional[Any] = None,
    totp_secret: str = "",
    replace_existing: bool = False,
    account_id: str = "",
) -> TwoFactorBindResult:
    """慢路径：新起一条 flow 重走登录正式链，拿到 access_token 再 enroll。

    独立实例意味着独立 device_id + 独立指纹，批量补绑时不会几十个号共用一套
    特征。整条链跑下来要一次 PoW，低信任新号还会被要求收一封邮件验证码。
    """
    if not email or not password:
        return TwoFactorBindResult(error_message="缺邮箱或密码，无法重新登录绑定")

    totp_secret = (totp_secret or "").strip()
    try:
        overrides = dict(env_overrides or {})
        flow = AuthFlow(
            config,
            sms_callback=sms_callback,
            env_overrides=overrides,
        )
        if totp_secret:
            flow.result.totp_secret = totp_secret
        if replace_existing:
            if not totp_secret:
                return TwoFactorBindResult(
                    error_message="换绑 2FA 必须先有旧 TOTP 密钥，无法完成 MFA 登录"
                )
            # run_protocol_login 已经处理密码页、mfa_challenge 和组织工作区选择。
            # 这里必须走同一套登录状态机，不能回退邮箱 OTP 或注册探测。
            flow._env_overrides.update(
                {
                    "PROTOCOL_LOGIN_NO_SIGNUP": "1",
                    "OAUTH_REFRESH_ONLY": "0",
                    "OAUTH_CODEX_RT_BEFORE_CALLBACK": "0",
                    "OAUTH_CODEX_RT_EXCHANGE": "0",
                }
            )
            auth = flow.run_protocol_login(None, email, password)
            access_token = str(
                getattr(auth, "access_token", "")
                or getattr(flow.result, "access_token", "")
            ).strip()
            if not access_token:
                return TwoFactorBindResult(
                    error_message="旧 TOTP 登录完成，但会话没有返回 access_token"
                )
            workspace_account_id = _resolve_team_workspace_id(
                flow,
                access_token,
                account_id,
            )
            result = enroll_totp(
                flow,
                access_token,
                replace_existing=True,
                account_id=workspace_account_id,
            )
            result.workspace_account_id = workspace_account_id
            return _with_flow_credentials(result, flow.result)
        access_token, error = _login_for_access_token(flow, email, password, mail_provider)
        if error == _ALREADY_BOUND:
            return TwoFactorBindResult(already_bound=True)
        if error:
            return TwoFactorBindResult(error_message=error)
        workspace_account_id = _resolve_team_workspace_id(
            flow,
            access_token,
            account_id,
        )
        result = enroll_totp(
            flow,
            access_token,
            account_id=workspace_account_id,
        )
        result.workspace_account_id = workspace_account_id
        return _with_flow_credentials(result, flow.result)
    except LoginStateInvalidError:
        return TwoFactorBindResult(error_message="登录会话已失效（HTTP 409 invalid_state），请前往 ChatGPT 重新登录并手动绑定 2FA")
    except Exception as exc:  # noqa: BLE001
        return TwoFactorBindResult(error_message=f"重新登录绑定异常: {exc}")


# ── mfa 接口三步 ──


def _mfa_headers(
    flow: AuthFlow,
    url: str,
    token: str,
    *,
    json_body: bool = False,
    account_id: str = "",
) -> dict:
    headers = flow._common_headers(url)
    headers["Authorization"] = f"Bearer {token}"
    account_id = str(account_id or "").strip()
    if account_id:
        headers["ChatGPT-Account-ID"] = account_id
    if json_body:
        headers["Content-Type"] = "application/json"
    return headers


def _probe_existing_totp(
    flow: AuthFlow,
    token: str,
    *,
    account_id: str = "",
) -> tuple[bool, str]:
    """返回 ``(是否已绑 totp, 查不出来的原因)``。"""
    resp = flow.session.get(
        MFA_INFO_URL,
        headers=_mfa_headers(
            flow,
            MFA_INFO_URL,
            token,
            account_id=account_id,
        ),
        timeout=30,
    )
    if resp.status_code != 200:
        detail = ""
        try:
            payload = resp.json() or {}
            error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            inner = payload.get("detail") if isinstance(payload.get("detail"), dict) else {}
            detail = str(
                error.get("code") or error.get("message") or inner.get("code") or ""
            )
        except Exception:
            detail = ""
        return False, f"mfa_info {resp.status_code}" + (f" {detail}" if detail else "")
    try:
        info = resp.json() or {}
    except Exception:
        return False, "mfa_info 响应不是 JSON"
    factors = info.get("factors") if isinstance(info.get("factors"), dict) else {}
    return bool(info.get("mfa_enabled") and factors.get("totp")), ""


def _enroll(
    flow: AuthFlow,
    token: str,
    *,
    account_id: str = "",
) -> tuple[dict, str]:
    """POST enroll，返回 ``({secret, session_id, factor_id}, 失败原因)``。"""
    logger.info("[2fa] 申请 TOTP 密钥（服务端只下发这一次）...")
    resp = flow.session.post(
        MFA_ENROLL_URL,
        headers=_mfa_headers(
            flow,
            MFA_ENROLL_URL,
            token,
            json_body=True,
            account_id=account_id,
        ),
        json={"factor_type": "totp"},
        timeout=30,
    )
    # 这条响应体里就是明文密钥，不进 trace dump —— 那个文件是给人翻着看的
    if resp.status_code != 200:
        return {}, f"enroll {resp.status_code}: {describe_error(resp.text)}"
    try:
        payload = resp.json() or {}
    except Exception:
        return {}, "enroll 响应不是 JSON"

    secret = str(payload.get("secret") or "").strip()
    session_id = str(payload.get("session_id") or "").strip()
    factor = payload.get("factor") if isinstance(payload.get("factor"), dict) else {}
    if not secret or not session_id:
        return {}, "enroll 响应里没有 secret/session_id"
    return {"secret": secret, "session_id": session_id, "factor_id": str(factor.get("id") or "")}, ""


def _activate(
    flow: AuthFlow,
    token: str,
    code: str,
    session_id: str,
    *,
    require_success: bool = False,
    account_id: str = "",
) -> str:
    """POST activate_enrollment，成功返回空串。"""
    logger.info("[2fa] 提交动态码激活...")
    resp = flow.session.post(
        MFA_ACTIVATE_URL,
        headers=_mfa_headers(
            flow,
            MFA_ACTIVATE_URL,
            token,
            json_body=True,
            account_id=account_id,
        ),
        json={"code": code, "factor_type": "totp", "session_id": session_id},
        timeout=30,
    )
    flow._trace_http("mfa_activate_enrollment", resp)
    if resp.status_code == 200:
        try:
            payload = resp.json() or {}
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        success = payload.get("success")
        data = payload.get("data")
        if success is None and isinstance(data, dict):
            success = data.get("success")
        if require_success and success is not True:
            return "激活响应 HTTP 200，但未明确返回 success=true，无法确认新因子已生效"
        if success is False:
            return f"激活失败: {describe_error(resp.text)}"
        return ""
    hint = "（429 是提交太频繁，等一个 30 秒窗口换新码再试）" if resp.status_code == 429 else ""
    return f"激活失败 {resp.status_code}: {describe_error(resp.text)}{hint}"


def _confirm(
    flow: AuthFlow,
    token: str,
    *,
    account_id: str = "",
) -> str:
    time.sleep(2)
    try:
        enabled, reason = _probe_existing_totp(
            flow,
            token,
            account_id=account_id,
        )
    except Exception as exc:  # noqa: BLE001
        return f"TOTP 激活后无法复核（{type(exc).__name__}），已保留密钥"
    if enabled:
        logger.info("[2fa] 复核通过：mfa_enabled=true")
        return ""
    return f"TOTP 激活后未确认启用（{reason or '服务端未报告已启用'}），已保留密钥"


# ── 慢路径的登录链 ──


def _login_for_access_token(
    flow: AuthFlow,
    email: str,
    password: str,
    mail_provider: Optional[MailProvider],
) -> tuple[str, str]:
    """重走一遍登录正式链，返回 ``(access_token, 失败原因)``。

    水印在整条链开始前就打：服务端早在 oauth_init 阶段就可能把码发出去了，卡在
    authorize/continue 前一刻反而会把唯一那封带对码的信判成旧信。同一次 challenge
    内多封信的码是一样的，放宽窗口不会抓错。
    """
    chain_started_at = time.time()

    flow.check_proxy()
    if not flow.warmup():
        return "", "warmup 没拿到 oai-did cookie，登录链必然 409 invalid_state"

    # 这条链登录的必然是已有账号，发码要走 resend 复用同一个 challenge state
    flow._is_existing_account = True

    csrf = flow.get_csrf_token()
    auth_url = flow.get_auth_url(csrf, email=email)
    device_id = flow.auth_oauth_init(auth_url)
    flow.get_sentinel_token(device_id)

    step = flow.authorize_continue(
        email,
        flow._last_sentinel_token,
        screen_hint="login",
        referer="https://auth.openai.com/log-in",
        trace_step="bind_2fa",
    )
    page_type = flow._extract_page_type(step)
    continue_url = flow._normalize_continue_url(flow._extract_continue_url_from_step(step))

    if page_type == "login_password" or "/log-in/password" in continue_url:
        flow.session.get(
            f"https://auth.openai.com/log-in/password?email={urllib.parse.quote(email)}",
            headers=flow._common_headers("https://auth.openai.com/log-in/password"),
            timeout=30,
        )
        step = flow.login_password_verify(password)
        page_type = flow._extract_page_type(step)
        continue_url = flow._normalize_continue_url(flow._extract_continue_url_from_step(step))

    need_otp = (page_type == "email_otp_verification") or ("/email-verification" in (continue_url or ""))
    if need_otp:
        if mail_provider is None:
            return "", "服务端要求邮箱验证码，但没有可用的收件通道"
        otp_code = _obtain_otp(flow, mail_provider, email, chain_started_at)
        otp_resp = flow.verify_otp(otp_code)
        page_type = flow._extract_page_type(otp_resp)
        continue_url = flow._normalize_continue_url(flow._extract_continue_url_from_step(otp_resp))
        workspace_path = urllib.parse.urlsplit(continue_url or "").path.lower()
        if page_type == "workspace" or workspace_path == "/workspace":
            otp_resp = flow._select_workspace_if_needed(otp_resp)
            page_type = flow._extract_page_type(otp_resp)
            continue_url = flow._normalize_continue_url(
                flow._extract_continue_url_from_step(otp_resp)
            )

    if not continue_url:
        callback_url = flow._reauthorize_for_session(auth_url) or ""
    else:
        callback_url, final_url = flow.follow_redirect_chain(continue_url)
        if not callback_url and final_url and "/workspace" in final_url:
            normalized = flow._normalize_continue_url(final_url)
            if normalized and normalized != final_url:
                callback_url, final_url = flow.follow_redirect_chain(normalized)
        if not callback_url:
            callback_url = flow._reauthorize_for_session(auth_url) or ""

    if not callback_url:
        return "", f"登录链没给出可消费的回调地址（page={page_type or '未知'}）"
    if flow._is_mfa_challenge_state(page_type, continue_url):
        return "", _ALREADY_BOUND

    callback_ok = flow._consume_callback_for_session(callback_url)
    # callback helper 返回 false 时 cookie 也可能已经由中间跳转种下。成功标准必须是
    # /api/auth/session 是否实际返回 accessToken，不能只看单次跳转的布尔值。
    _session_token, access_token = flow.get_auth_session()
    if not access_token:
        if need_otp:
            return "", "邮箱验证码已通过，但登录会话仍未返回 access_token，请前往 ChatGPT 手动绑定 2FA"
        if not callback_ok:
            return "", "登录回调未建立会话，且会话接口未返回 access_token，请前往 ChatGPT 手动绑定 2FA"
        return "", "登录回调已完成，但会话接口未返回 access_token，请前往 ChatGPT 重新登录"
    return access_token, ""


def _obtain_otp(
    flow: AuthFlow,
    mail_provider: MailProvider,
    email: str,
    chain_started_at: float,
) -> str:
    """先瞄一眼信箱，没有再主动发码。

    走到这一步时服务端往往已经投了一两封码信（get_auth_url 带 login_hint 和
    authorize/continue 各触发一次），再 resend 一封纯属给风控送素材。绑定链的
    resend 只是把同一个 challenge 的码再投一遍、不改服务端状态，所以已投递的
    那封本来就有效，省掉无损。
    """
    try:
        peek = getattr(mail_provider, "peek_otp", None)
        if callable(peek):
            code = peek(email, issued_after=chain_started_at, wait=4)
            if code:
                return code
    except Exception as exc:  # noqa: BLE001
        logger.debug("[2fa] 预读验证码失败，改走主动发码: %s", exc)

    try:
        otp_timeout = max(10, int(flow._get_env("OTP_TIMEOUT", "60")))
    except Exception:
        otp_timeout = 60
    if not flow.kickoff_otp_delivery("existing_bind_2fa"):
        flow.send_otp(referer="https://auth.openai.com/email-verification")
    return mail_provider.wait_for_otp(email, timeout=otp_timeout, issued_after=chain_started_at)
