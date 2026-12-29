"""ChatGPT 账号状态判定辅助逻辑。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


INVALID_ACCOUNT_STATUS = "invalid"
REGISTERED_ACCOUNT_STATUS = "registered"
# 账号被 OpenAI 删除/停用时单独成档：和"凭证过期"这类可恢复的失效分开，
# 免得运营再拿这些号去补 RT、重登、刷 CPA。
DELETED_ACCOUNT_STATUS = "deleted"

# 判定为"已删除/已停用"的结论值。只有明确读到 OpenAI 的删除/停用措辞才算，
# 401、relogin_required、泛泛的 403 仍按普通失效处理。
_DELETED_REASONS = frozenset({"auth_deactivated", "codex_deactivated", "remote_deactivated"})


def _lower_text(value: Any) -> str:
    return str(value or "").strip().lower()


def split_filter_values(value: Any) -> list[str]:
    """Normalize a single value or comma-separated/list of values."""
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [str(item) for item in value]
    else:
        items = str(value or "").split(",")
    return [item.strip().lower() for item in items if item.strip()]


WORKSPACE_ERRORS = ("deactivated_workspace", "team_workspace_not_found", "team_workspace_inactive")


def is_workspace_deactivated_message(error_code: Any = "", message: Any = "") -> bool:
    text = _lower_text(message)
    return _lower_text(error_code) in WORKSPACE_ERRORS or any(code in text for code in WORKSPACE_ERRORS)


def is_account_deactivated_message(error_code: Any = "", message: Any = "") -> bool:
    code = _lower_text(error_code)
    text = _lower_text(message)
    if code in {"account_deactivated", "account_deleted"}:
        return True
    if is_workspace_deactivated_message(code, text):
        return False
    markers = (
        "deleted or deactivated",
        "account has been deleted or deactivated",
        "you do not have an account because it has been deleted or deactivated",
        "已被删除或停用",
        "账号已被删除",
        "账号已被停用",
    )
    return any(marker in text for marker in markers)


# 401/403 的响应体里 OpenAI 说封号的措辞不止一种，全部小写后按子串匹配。
# 比 is_account_deactivated_message 宽：那个只认"已删除/已停用"，这里连
# 违规、滥用、封禁一起认，用在"凭证被吊销到底是过期还是封号"这种场合。
_BANNED_BODY_MARKERS = (
    "account_deactivated",
    "accountdeactivated",
    "deactivated",
    "disabled",
    "suspended",
    "banned",
    "violat",
    "potential abuse",
    "terminated",
)


def looks_like_banned_response(body_text: Any) -> bool:
    """凭证被拒的响应体读起来像不像封号。"""
    text = _lower_text(body_text)
    return any(marker in text for marker in _BANNED_BODY_MARKERS)


PLUS_STATUS_UNCHECKED = "unchecked"
PLUS_STATUS_TEAM_ACTIVE = "team_active"
PLUS_STATUS_TEAM_INACTIVE = "team_inactive"
INACTIVE_TEAM_STATUSES = {"inactive", "cancelled", "expired", "deleted"}
PLUS_STATUS_PLUS_ACTIVE = "plus_active"
PLUS_STATUS_FREE = "free"
TEAM_PLAN_VALUES = {
    "team",
    "business",
    "chatgptbusinessplan",
    "enterprise",
    "edu",
    "k12",
}

TWO_FACTOR_STATUS_UNBOUND = "unbound"
TWO_FACTOR_STATUS_PENDING = "pending"
TWO_FACTOR_STATUS_BOUND = "bound"


def _account_extra(account: Any) -> dict:
    getter = getattr(account, "get_extra", None)
    if callable(getter):
        extra = getter() or {}
        return extra if isinstance(extra, dict) else {}
    extra = getattr(account, "extra", {}) or {}
    return extra if isinstance(extra, dict) else {}


def _parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _plus_plan_kind(value: str) -> str:
    if value in TEAM_PLAN_VALUES or value == PLUS_STATUS_TEAM_ACTIVE:
        return PLUS_STATUS_TEAM_ACTIVE
    if value in {"plus", PLUS_STATUS_PLUS_ACTIVE}:
        return PLUS_STATUS_PLUS_ACTIVE
    if value == PLUS_STATUS_FREE:
        return PLUS_STATUS_FREE
    return ""


def account_plus_status(account: Any) -> str:
    """账号上记录的 Plus 试用结论，没查过算 unchecked。"""
    extra = _account_extra(account)
    team = extra.get("chatgpt_team")
    team_status = _lower_text(team.get("status")) if isinstance(team, dict) else ""
    check = extra.get("plus_check")
    check = check if isinstance(check, dict) else {}
    check_status = _lower_text(check.get("status"))
    team_workspace_id = str(team.get("workspace_id") or "").strip() if isinstance(team, dict) else ""
    team_is_explicitly_active = bool(team_workspace_id and team_status == "active")
    if team_status in INACTIVE_TEAM_STATUSES or (check_status == PLUS_STATUS_TEAM_INACTIVE and not team_is_explicitly_active):
        return PLUS_STATUS_TEAM_INACTIVE
    team_plan = (
        _lower_text(team.get("plan") or team.get("plan_type"))
        if isinstance(team, dict)
        else ""
    )
    if (
        isinstance(team, dict)
        and str(team.get("workspace_id") or "").strip()
        and (
            team_status == "active"
            or team_plan in TEAM_PLAN_VALUES
        )
    ):
        return PLUS_STATUS_TEAM_ACTIVE

    workspace_id = str(check.get("workspace_account_id") or check.get("workspace_id") or "").strip()
    workspace_plan = _lower_text(
        check.get("workspace_plan_type")
        or check.get("workspace_plan")
        or check.get("workspace_kind")
    )
    if workspace_id and workspace_plan in TEAM_PLAN_VALUES:
        return PLUS_STATUS_TEAM_ACTIVE

    if check_status in {"banned", "token_invalid", "error", "no_access_token"}:
        return check_status
    check_kind = _plus_plan_kind(check_status)

    local = extra.get("chatgpt_local")
    subscription = local.get("subscription") if isinstance(local, dict) else None
    subscription = subscription if isinstance(subscription, dict) else {}
    local_plan = _lower_text(subscription.get("plan"))
    local_kind = _plus_plan_kind(local_plan)

    kind = ""
    if check_kind and local_kind:
        check_time = _parse_iso(check.get("checked_at"))
        local_time = _parse_iso(subscription.get("checked_at"))
        if local_time and (check_time is None or local_time > check_time):
            kind = local_kind
        else:
            kind = check_kind
    else:
        kind = check_kind or local_kind
    if kind:
        return kind

    if check_status in {
        "banned",
        "token_invalid",
        "error",
        "no_access_token",
        "trial_eligible",
    }:
        return check_status
    if local_plan and local_plan != "unknown":
        return local_plan
    return check_status or PLUS_STATUS_UNCHECKED


def filter_accounts_by_plus_status(accounts: Any, plus_status: Any) -> list:
    wanted = set(split_filter_values(plus_status))
    if not wanted:
        return list(accounts)
    return [account for account in accounts if account_plus_status(account) in wanted]


def account_sms_verified(account: Any) -> bool:
    """Return whether the account has a confirmed or manually marked SMS record."""
    verification = _account_extra(account).get("sms_verification")
    if not isinstance(verification, dict):
        return False
    value = verification.get("verified")
    if isinstance(value, bool):
        return value
    return _lower_text(value) in {"1", "true", "yes", "y", "verified"}


def set_account_sms_verification(
    account: Any,
    verified: bool,
    *,
    marked_at: str = "",
) -> bool:
    """Persist a manual SMS verification state; return whether anything changed."""
    wanted = bool(verified)
    if account_sms_verified(account) == wanted:
        return False

    extra = dict(_account_extra(account))
    if not wanted:
        extra.pop("sms_verification", None)
    else:
        existing = extra.get("sms_verification")
        record = dict(existing) if isinstance(existing, dict) else {}
        record["used"] = True
        record["verified"] = True
        record["manual"] = True
        record["source"] = "manual"
        if marked_at:
            record["at"] = marked_at
        extra["sms_verification"] = record

    setter = getattr(account, "set_extra", None)
    if callable(setter):
        setter(extra)
    else:
        account.extra = extra
    return True


def filter_accounts_by_sms_verified(accounts: Any, sms_verified: Any) -> list:
    """Filter accounts by whether an SMS verification (real or manual) exists."""
    wanted = {value for value in split_filter_values(sms_verified) if value in {"true", "false"}}
    if not wanted:
        return list(accounts)
    return [
        account
        for account in accounts
        if ("true" if account_sms_verified(account) else "false") in wanted
    ]


def account_two_factor_state(account: Any) -> str:
    """Return the persisted 2FA state without making a network request."""
    extra = _account_extra(account)
    secret = str(extra.get("totp_secret") or "").strip()
    record = extra.get("chatgpt_2fa")
    bound = record.get("bound") if isinstance(record, dict) else None

    if bound is True:
        return TWO_FACTOR_STATUS_BOUND
    if not secret:
        return TWO_FACTOR_STATUS_UNBOUND
    if bound is False:
        return TWO_FACTOR_STATUS_PENDING
    return TWO_FACTOR_STATUS_BOUND


def filter_accounts_by_two_factor_status(accounts: Any, two_factor_status: Any) -> list:
    wanted = {
        value
        for value in split_filter_values(two_factor_status)
        if value
        in {
            TWO_FACTOR_STATUS_UNBOUND,
            TWO_FACTOR_STATUS_PENDING,
            TWO_FACTOR_STATUS_BOUND,
        }
    }
    if not wanted:
        return list(accounts)
    return [account for account in accounts if account_two_factor_state(account) in wanted]


QUALITY_STATUS_NORMAL = "normal"
QUALITY_STATUS_DEGRADED = "degraded"
QUALITY_STATUS_RATE_LIMITED = "rate_limited"
QUALITY_STATUS_BOTH = "both"
QUALITY_MARK_STATUSES = frozenset(
    {
        QUALITY_STATUS_NORMAL,
        QUALITY_STATUS_DEGRADED,
        QUALITY_STATUS_RATE_LIMITED,
        QUALITY_STATUS_BOTH,
    }
)


def account_quality_status(account: Any) -> str:
    """Return the manual 降智/限流 mark, or an empty string when unmarked."""

    mark = _account_extra(account).get("chatgpt_quality_mark")
    if not isinstance(mark, dict):
        return ""
    status = _lower_text(mark.get("status"))
    return status if status in QUALITY_MARK_STATUSES else ""


def _account_matches_quality(account: Any, wanted: str) -> bool:
    status = account_quality_status(account)
    if wanted == "unmarked":
        return not status
    if wanted == "marked":
        return bool(status)
    if wanted == QUALITY_STATUS_DEGRADED:
        return status in {QUALITY_STATUS_DEGRADED, QUALITY_STATUS_BOTH}
    if wanted == QUALITY_STATUS_RATE_LIMITED:
        return status in {QUALITY_STATUS_RATE_LIMITED, QUALITY_STATUS_BOTH}
    return status == wanted


def filter_accounts_by_quality_status(accounts: Any, quality_status: Any) -> list:
    wanted = {
        value
        for value in split_filter_values(quality_status)
        if value in QUALITY_MARK_STATUSES or value in {"marked", "unmarked"}
    }
    if not wanted:
        return list(accounts)
    return [
        account
        for account in accounts
        if any(_account_matches_quality(account, value) for value in wanted)
    ]


_MAILBOX_OAUTH_EXPIRED_MARKERS = (
    "oauth 授权已过期",
    "oauth授权已过期",
    "请重新授权",
    "grant is expired",
    "refresh token has expired",
    "token has expired",
)


def _latest_login_record(extra: dict) -> dict | None:
    """取最近一次登录/补 RT 留痕，避免旧的失败盖过新的成功。"""
    records = [
        record
        for record in (extra.get("chatgpt_login"), extra.get("chatgpt_rt_backfill"))
        if isinstance(record, dict)
    ]
    timed = [record for record in records if str(record.get("at") or "").strip()]
    if timed:
        return max(timed, key=lambda record: str(record.get("at")))
    return records[0] if records else None


def account_explicit_deletion_reason(account: Any) -> str:
    """Return evidence that OpenAI explicitly deleted/deactivated the account."""

    if _lower_text(getattr(account, "platform", "")) != "chatgpt":
        return ""
    extra = _account_extra(account)
    record = _latest_login_record(extra)
    if record is not None and record.get("ok") is False:
        messages = [str(record.get("message") or "")]
        attempts = record.get("attempts")
        if isinstance(attempts, list):
            messages.extend(
                str(item.get("message") or "")
                for item in attempts
                if isinstance(item, dict)
            )
        if any(is_account_deactivated_message("", message) for message in messages):
            return "OpenAI 明确返回账号已删除/停用"

    probe = extra.get("chatgpt_local")
    # A successful login without a probe cannot establish probe ordering.
    if record and record.get("ok") is True and not isinstance(probe, dict):
        return ""
    if not isinstance(probe, dict):
        return ""
    if record and record.get("ok") is True:
        login_at = _parse_iso(record.get("at"))
        probe_at = _parse_iso(probe.get("checked_at"))
        if not probe_at or (login_at and login_at >= probe_at):
            return ""
    for key in ("auth", "codex"):
        section = probe.get(key)
        if isinstance(section, dict) and _section_deactivated(section):
            return "OpenAI 明确返回账号已删除/停用"
    return ""


def account_login_unrecoverable_reason(account: Any) -> str:
    """Return why the latest login left an account unrecoverable, or an empty string.

    Only mailbox expiry is considered here. Generic 401/403, proxy errors and
    ``409 invalid_state`` are transient and must stay retryable.
    """

    if _lower_text(getattr(account, "platform", "")) != "chatgpt":
        return ""
    extra = _account_extra(account)
    if str(extra.get("totp_secret") or "").strip():
        return ""

    record = _latest_login_record(extra)
    if record is None or record.get("ok") is not False:
        return ""

    messages = [str(record.get("message") or "")]
    attempts = record.get("attempts")
    if isinstance(attempts, list):
        messages.extend(
            str(item.get("message") or "")
            for item in attempts
            if isinstance(item, dict)
        )

    text = _lower_text(" ".join(messages))
    if not text:
        return ""
    if any(marker in text for marker in _MAILBOX_OAUTH_EXPIRED_MARKERS):
        return "邮箱授权失效，且账号没有 2FA 可用于重新登录"
    return ""


CLEANUP_STATUS_OPENAI_DELETED = "openai_deleted"
CLEANUP_STATUS_MAILBOX_LOCKED = "mailbox_locked"
CLEANUP_STATUS_MARKED = "marked"
CLEANUP_STATUS_RECOVERABLE = "recoverable"
CLEANUP_STATUS_REVIEW = "review"
CLEANUP_STATUS_UNKNOWN = "unknown"
CLEANUP_DELETABLE_STATUSES = frozenset(
    {
        CLEANUP_STATUS_OPENAI_DELETED,
        CLEANUP_STATUS_MAILBOX_LOCKED,
        CLEANUP_STATUS_MARKED,
    }
)
CLEANUP_FILTER_STATUSES = CLEANUP_DELETABLE_STATUSES | {"deletable"} | {
    CLEANUP_STATUS_RECOVERABLE,
    CLEANUP_STATUS_REVIEW,
    CLEANUP_STATUS_UNKNOWN,
}


def account_cleanup_recommendation(account: Any) -> tuple[str, str]:
    """Return a list-friendly cleanup decision and the evidence behind it.

    ``deletable`` decisions require explicit evidence. Generic 401s, timeouts and
    other transient login errors remain ``review`` so they are never swept up by
    a bulk delete operation.
    """

    if _lower_text(getattr(account, "platform", "")) != "chatgpt":
        return CLEANUP_STATUS_UNKNOWN, ""
    extra = _account_extra(account)

    deletion_reason = account_explicit_deletion_reason(account)
    if deletion_reason:
        return CLEANUP_STATUS_OPENAI_DELETED, deletion_reason

    unrecoverable_reason = account_login_unrecoverable_reason(account)
    if unrecoverable_reason:
        return CLEANUP_STATUS_MAILBOX_LOCKED, unrecoverable_reason

    marker = extra.get("chatgpt_unrecoverable")
    if isinstance(marker, dict) and marker:
        return CLEANUP_STATUS_MARKED, str(marker.get("reason") or "已手动标记为不可恢复")

    if _lower_text(getattr(account, "status", "")) == DELETED_ACCOUNT_STATUS:
        return CLEANUP_STATUS_MARKED, "账号状态已设为已删除/停用"

    if str(extra.get("totp_secret") or "").strip():
        return CLEANUP_STATUS_RECOVERABLE, "已有 TOTP，可走密码 + 2FA 重新登录"

    record = _latest_login_record(extra)
    if isinstance(record, dict) and record.get("ok") is True:
        return CLEANUP_STATUS_RECOVERABLE, "最近一次登录/补 RT 已成功"

    probe = extra.get("chatgpt_local")
    if isinstance(probe, dict):
        auth = probe.get("auth") if isinstance(probe.get("auth"), dict) else {}
        if (
            _lower_text(auth.get("state")) == "access_token_valid"
            and int(auth.get("http_status") or 0) == 200
        ):
            return CLEANUP_STATUS_RECOVERABLE, "本地探测确认当前凭证仍可用"

    if isinstance(record, dict) and record.get("ok") is False:
        return CLEANUP_STATUS_REVIEW, "最近一次登录为临时/其他失败，需复查"
    if _lower_text(getattr(account, "status", "")) == INVALID_ACCOUNT_STATUS:
        return CLEANUP_STATUS_REVIEW, "账号已失效，但没有足够的删除证据"
    return CLEANUP_STATUS_UNKNOWN, "还没有足够的登录或探测记录"


def account_cleanup_delete_reason(account: Any) -> str:
    """Return a reason only when the account is safe to include in bulk delete."""

    status, reason = account_cleanup_recommendation(account)
    return reason if status in CLEANUP_DELETABLE_STATUSES else ""


def _account_matches_cleanup(account: Any, wanted: str) -> bool:
    if wanted == "deletable":
        return account_cleanup_recommendation(account)[0] in CLEANUP_DELETABLE_STATUSES
    return account_cleanup_recommendation(account)[0] == wanted


def filter_accounts_by_cleanup_status(accounts: Any, cleanup_status: Any) -> list:
    wanted = [
        value
        for value in split_filter_values(cleanup_status)
        if value in CLEANUP_FILTER_STATUSES
    ]
    if not wanted:
        return list(accounts)
    return [
        account
        for account in accounts
        if any(_account_matches_cleanup(account, value) for value in wanted)
    ]


def _section_deactivated(section: dict[str, Any]) -> bool:
    code, message = section.get("error_code"), section.get("message")
    if is_workspace_deactivated_message(code, message):
        return False
    return _lower_text(section.get("state")) == "account_deactivated" or is_account_deactivated_message(code, message)


def classify_local_probe_state(probe: dict[str, Any] | None) -> str:
    if not isinstance(probe, dict):
        return ""

    auth = probe.get("auth") if isinstance(probe.get("auth"), dict) else {}
    codex = probe.get("codex") if isinstance(probe.get("codex"), dict) else {}

    auth_state = _lower_text(auth.get("state"))
    auth_status = int(auth.get("http_status") or 0)
    if _section_deactivated(auth):
        return "auth_deactivated"
    if _section_deactivated(codex):
        return "codex_deactivated"
    if auth_status == 401 or auth_state in {"access_token_invalidated", "unauthorized"}:
        return "auth_401"
    if auth_status == 403 and auth_state == "banned_like":
        return "auth_403"

    codex_state = _lower_text(codex.get("state"))
    codex_status = int(codex.get("http_status") or 0)

    if codex_status == 401 or codex_state in {"access_token_invalidated", "unauthorized"}:
        return "codex_401"
    if codex_status == 403 and codex_state == "banned_like":
        return "codex_403"

    return ""


def classify_remote_sync_state(sync: dict[str, Any] | None) -> str:
    if not isinstance(sync, dict):
        return ""

    remote_state = _lower_text(sync.get("remote_state"))
    status_code = int(sync.get("last_probe_status_code") or 0)
    error_code = sync.get("last_probe_error_code")
    message = sync.get("last_probe_message") or sync.get("status_message") or sync.get("message")

    if is_workspace_deactivated_message(error_code, message):
        return ""
    if remote_state == "account_deactivated" or is_account_deactivated_message(error_code, message):
        return "remote_deactivated"
    if status_code == 401 or remote_state in {"access_token_invalidated", "unauthorized"}:
        return "remote_401"
    if remote_state == "relogin_required":
        return "remote_relogin_required"
    if status_code == 403 and remote_state == "banned_like":
        return "remote_403"

    return ""


def apply_chatgpt_status_policy(
    account: Any,
    *,
    local_probe: dict[str, Any] | None = None,
    remote_sync: dict[str, Any] | None = None,
) -> str:
    # 登录/补 RT 已经明确读到“账号已删除或停用”时，后续普通 401 探测不能把
    # deleted 覆盖回 invalid，否则运营会误以为这个号还值得恢复。
    if account_explicit_deletion_reason(account):
        setattr(account, "status", DELETED_ACCOUNT_STATUS)
        return "login_deactivated"

    reason = classify_local_probe_state(local_probe) or classify_remote_sync_state(remote_sync)
    if reason:
        # 备注：删除/停用单独记 deleted，其余（401、relogin_required、泛 403）统一 invalid。
        status = DELETED_ACCOUNT_STATUS if reason in _DELETED_REASONS else INVALID_ACCOUNT_STATUS
        extra = _account_extra(account)
        if (
            status == INVALID_ACCOUNT_STATUS
            and _lower_text(getattr(account, "status", "")) == DELETED_ACCOUNT_STATUS
            and isinstance(extra.get("chatgpt_unrecoverable"), dict)
        ):
            status = DELETED_ACCOUNT_STATUS
        setattr(account, "status", status)
        return reason

    local_auth = local_probe.get("auth") if isinstance(local_probe, dict) else {}
    local_auth = local_auth if isinstance(local_auth, dict) else {}
    local_valid = (
        _lower_text(local_auth.get("state")) == "access_token_valid"
        and int(local_auth.get("http_status") or 0) == 200
    )
    remote_valid = (
        isinstance(remote_sync, dict)
        and _lower_text(remote_sync.get("remote_state")) == "usable"
        and int(remote_sync.get("last_probe_status_code") or 0) == 200
    )
    # 备注：只有明确的 200 成功结果才洗掉历史 invalid/deleted；超时、未探测等状态一律不猜。
    if _lower_text(getattr(account, "status", "")) in {
        INVALID_ACCOUNT_STATUS,
        DELETED_ACCOUNT_STATUS,
    }:
        if local_valid:
            setattr(account, "status", REGISTERED_ACCOUNT_STATUS)
            return "local_valid"
        if remote_valid:
            setattr(account, "status", REGISTERED_ACCOUNT_STATUS)
            return "remote_valid"
    return ""


def apply_chatgpt_status_upgrade(
    account: Any,
    *,
    local_probe: dict[str, Any] | None = None,
) -> str:
    local_auth = local_probe.get("auth") if isinstance(local_probe, dict) else {}
    local_auth = local_auth if isinstance(local_auth, dict) else {}
    local_valid = (
        _lower_text(local_auth.get("state")) == "access_token_valid"
        and int(local_auth.get("http_status") or 0) == 200
    )
    if not local_valid:
        return ""
    if _lower_text(getattr(account, "status", "")) in {
        INVALID_ACCOUNT_STATUS,
        DELETED_ACCOUNT_STATUS,
    }:
        setattr(account, "status", REGISTERED_ACCOUNT_STATUS)
        return "local_valid"
    return ""


# ── RT 账号就绪判定 ──
# 库存与补库的统一口径：账号主状态正常、持有 refresh_token、且没有被明确判定为
# 失效／停用。短信验证是独立事实，不再是“可用 RT 账号”的必要条件。
NORMAL_ACCOUNT_STATUSES = frozenset({"registered", "trial", "subscribed"})

# 这些分类代表凭证已明确不可用，既不计入库存，也不再作为日常恢复候选。
_UNUSABLE_REASONS = frozenset(
    {"auth_401", "auth_deactivated", "auth_403", "codex_401", "codex_deactivated", "codex_403"}
)


def _account_extra(account: Any) -> dict:
    getter = getattr(account, "get_extra", None)
    if callable(getter):
        try:
            extra = getter() or {}
        except Exception:
            extra = {}
    else:
        extra = getattr(account, "extra", {}) or {}
    return extra if isinstance(extra, dict) else {}


def account_refresh_token(account: Any) -> str:
    """读取账号真正持有的 RT，兼容历史 camelCase 写法。"""
    extra = _account_extra(account)
    return str(extra.get("refresh_token") or extra.get("refreshToken") or "").strip()


def account_probe_state(account: Any) -> str:
    """把本地测活快照归成可判断的粗粒度状态。"""
    probe = _account_extra(account).get("chatgpt_local")
    probe = probe if isinstance(probe, dict) else {}
    auth = probe.get("auth") if isinstance(probe.get("auth"), dict) else {}
    codex = probe.get("codex") if isinstance(probe.get("codex"), dict) else {}
    auth_state = _lower_text(auth.get("state"))
    codex_state = _lower_text(codex.get("state"))
    reason = classify_local_probe_state(probe)
    if reason in {"auth_deactivated", "codex_deactivated"}:
        return "deactivated"
    if reason in {"auth_401", "auth_403", "codex_401", "codex_403"}:
        return "invalid"
    if auth_state == "access_token_valid":
        if codex_state == "usable":
            return "usable"
        if codex_state in {"payment_required", "quota_exhausted", "workspace_deactivated"}:
            return "restricted"
        return "auth_ok"
    if auth_state == "account_deactivated":
        return "deactivated"
    if auth_state in {"unauthorized", "access_token_invalidated", "missing_access_token"}:
        return "invalid"
    return ""


def account_rt_ready(account: Any) -> bool:
    """是否属于“可用 RT 账号”：正常状态 + 有 RT + 无明确不可用证据。"""
    if _lower_text(getattr(account, "status", "")) not in NORMAL_ACCOUNT_STATUSES:
        return False
    if not account_refresh_token(account):
        return False
    return classify_local_probe_state(_account_extra(account).get("chatgpt_local")) not in _UNUSABLE_REASONS


def account_rt_recovery_pending(account: Any) -> bool:
    """是否值得作为补 RT 候选：尚未就绪、但仍有可尝试的凭证或密码。"""
    status = _lower_text(getattr(account, "status", ""))
    if status in {"deleted", "banned", "expired"}:
        return False
    if account_rt_ready(account):
        return False
    reason = classify_local_probe_state(_account_extra(account).get("chatgpt_local"))
    # 明确停用/封禁的号不再自动恢复，避免把死号反复拖进队列。
    if reason in {"auth_deactivated", "codex_deactivated", "auth_403", "codex_403"}:
        return False
    extra = _account_extra(account)
    return bool(
        account_refresh_token(account)
        or extra.get("access_token")
        or extra.get("session_token")
        or getattr(account, "token", "")
        or getattr(account, "password", "")
    )
