from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from fastapi.responses import StreamingResponse
from sqlmodel import Session, select, func
from pydantic import BaseModel, Field, PositiveInt
from core.db import AccountModel, get_session
from services.account_export import (
    DEFAULT_EXPORT_FORMAT,
    ExportFormatError,
    export_filename,
    list_export_formats,
    render_accounts,
)
from services.account_import import AccountImportError, parse_account_line
from services.chatgpt_account_selection import MAX_BATCH_ACCOUNTS, select_chatgpt_accounts
from services.chatgpt_account_state import (
    CLEANUP_DELETABLE_STATUSES,
    DELETED_ACCOUNT_STATUS,
    account_cleanup_delete_reason,
    account_cleanup_recommendation,
    account_sms_verified,
    filter_accounts_by_cleanup_status,
    filter_accounts_by_plus_status,
    filter_accounts_by_quality_status,
    filter_accounts_by_sms_verified,
    filter_accounts_by_two_factor_status,
    is_workspace_deactivated_message,
    QUALITY_MARK_STATUSES,
    set_account_sms_verification,
    split_filter_values,
)
from typing import Optional
from datetime import datetime, timezone
import io, csv, json, logging, re

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/accounts", tags=["accounts"])


class AccountCreate(BaseModel):
    platform: str
    email: str
    password: str
    status: str = "registered"
    token: str = ""
    cashier_url: str = ""


class AccountUpdate(BaseModel):
    status: Optional[str] = None
    token: Optional[str] = None
    cashier_url: Optional[str] = None
    sms_verified: Optional[bool] = None


class ImportRequest(BaseModel):
    platform: str
    lines: list[str]


class BatchDeleteRequest(BaseModel):
    ids: list[int]


class TeamInviteEmailsRequest(BaseModel):
    account_ids: list[PositiveInt] = Field(min_length=1, max_length=MAX_BATCH_ACCOUNTS)


class MarkUnrecoverableRequest(BaseModel):
    account_ids: list[int] = Field(default_factory=list)
    all_filtered: bool = False
    email: str = ""
    status: str = ""
    plus_status: str = ""
    sms_verified: str = ""
    two_factor_status: str = ""
    quality_status: str = ""
    cleanup_status: str = ""
    dry_run: bool = True


class QualityMarkRequest(BaseModel):
    account_ids: list[int] = Field(default_factory=list)
    all_filtered: bool = False
    mark_status: str
    note: str = ""
    email: str = ""
    status: str = ""
    plus_status: str = ""
    sms_verified: str = ""
    two_factor_status: str = ""
    quality_status: str = ""
    cleanup_status: str = ""


class SmsVerificationMarkRequest(BaseModel):
    account_ids: list[int] = Field(default_factory=list)
    all_filtered: bool = False
    verified: bool
    email: str = ""
    status: str = ""
    plus_status: str = ""
    sms_verified: str = ""
    two_factor_status: str = ""
    quality_status: str = ""
    cleanup_status: str = ""


class ExportTextRequest(BaseModel):
    """按格式导出：给了 ``account_ids`` 就只导这些，否则导当前筛选的全部。"""

    format: str = DEFAULT_EXPORT_FORMAT
    platform: str = ""
    account_ids: list[int] = []
    status: str = ""
    email: str = ""
    plus_status: str = ""
    sms_verified: str = ""
    two_factor_status: str = ""
    quality_status: str = ""
    cleanup_status: str = ""
    created_at_start: Optional[datetime] = None
    created_at_end: Optional[datetime] = None


def _filtered_accounts(
    session: Session,
    *,
    platform: str = "",
    status: str = "",
    email: str = "",
    plus_status: str = "",
    sms_verified: str = "",
    two_factor_status: str = "",
    quality_status: str = "",
    cleanup_status: str = "",
    created_at_start: Optional[datetime] = None,
    created_at_end: Optional[datetime] = None,
) -> list[AccountModel]:
    q = select(AccountModel)
    if platform:
        q = q.where(AccountModel.platform == platform)
    statuses = split_filter_values(status)
    if statuses:
        q = q.where(AccountModel.status.in_(statuses))
    if email:
        q = q.where(AccountModel.email.contains(email))
    if created_at_start:
        q = q.where(AccountModel.created_at >= created_at_start)
    if created_at_end:
        q = q.where(AccountModel.created_at <= created_at_end)
    rows = list(session.exec(q).all())
    if plus_status:
        rows = list(filter_accounts_by_plus_status(rows, plus_status))
    if sms_verified:
        rows = list(filter_accounts_by_sms_verified(rows, sms_verified))
    if two_factor_status:
        rows = list(filter_accounts_by_two_factor_status(rows, two_factor_status))
    if quality_status:
        rows = list(filter_accounts_by_quality_status(rows, quality_status))
    if cleanup_status:
        rows = list(filter_accounts_by_cleanup_status(rows, cleanup_status))
    return rows


def _account_list_item(account: AccountModel) -> dict:
    item = account.model_dump()
    cleanup_status, cleanup_reason = account_cleanup_recommendation(account)
    item["cleanup_status"] = cleanup_status
    item["cleanup_reason"] = cleanup_reason
    item["cleanup_deletable"] = cleanup_status in CLEANUP_DELETABLE_STATUSES
    return item


@router.get("")
def list_accounts(
    platform: Optional[str] = None,
    status: Optional[str] = None,
    email: Optional[str] = None,
    plus_status: Optional[str] = None,
    sms_verified: Optional[str] = None,
    two_factor_status: Optional[str] = None,
    quality_status: Optional[str] = None,
    cleanup_status: Optional[str] = None,
    created_at_start: Optional[datetime] = None,
    created_at_end: Optional[datetime] = None,
    page: int = 1,
    page_size: int = 20,
    session: Session = Depends(get_session),
):
    # Plus 试用状态存在 extra_json 里，SQL 筛不动，只能取出来再过一遍。
    # 反正这个接口本来就要把整个结果集读出来算 total。
    rows = _filtered_accounts(
        session,
        platform=platform or "",
        status=status or "",
        email=email or "",
        plus_status=plus_status or "",
        sms_verified=sms_verified or "",
        two_factor_status=two_factor_status or "",
        quality_status=quality_status or "",
        cleanup_status=cleanup_status or "",
        created_at_start=created_at_start,
        created_at_end=created_at_end,
    )
    total = len(rows)
    start = max(page - 1, 0) * page_size
    return {
        "total": total,
        "page": page,
        "items": [_account_list_item(row) for row in rows[start : start + page_size]],
    }


@router.post("")
def create_account(body: AccountCreate, session: Session = Depends(get_session)):
    acc = AccountModel(
        platform=body.platform,
        email=body.email,
        password=body.password,
        status=body.status,
        token=body.token,
        cashier_url=body.cashier_url,
    )
    session.add(acc)
    session.commit()
    session.refresh(acc)
    return acc


@router.get("/stats")
def get_stats(session: Session = Depends(get_session)):
    """统计各平台账号数量和状态分布"""
    accounts = session.exec(select(AccountModel)).all()
    platforms: dict = {}
    statuses: dict = {}
    for acc in accounts:
        platforms[acc.platform] = platforms.get(acc.platform, 0) + 1
        statuses[acc.status] = statuses.get(acc.status, 0) + 1
    return {"total": len(accounts), "by_platform": platforms, "by_status": statuses}


@router.get("/export")
def export_accounts(
    platform: Optional[str] = None,
    status: Optional[str] = None,
    session: Session = Depends(get_session),
):
    q = select(AccountModel)
    if platform:
        q = q.where(AccountModel.platform == platform)
    statuses = split_filter_values(status)
    if statuses:
        q = q.where(AccountModel.status.in_(statuses))
    accounts = session.exec(q).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["platform", "email", "password", "user_id", "region",
                     "status", "cashier_url", "created_at"])
    for acc in accounts:
        writer.writerow([acc.platform, acc.email, acc.password, acc.user_id,
                         acc.region, acc.status, acc.cashier_url,
                         acc.created_at.strftime("%Y-%m-%d %H:%M:%S")])
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=accounts.csv"}
    )


@router.get("/export-formats")
def get_export_formats():
    """导出格式清单。前端下拉框直接渲染这个列表，新增格式不用改前端。"""
    return {"formats": list_export_formats(), "default": DEFAULT_EXPORT_FORMAT}


@router.post("/team-invite-emails")
def get_team_invite_emails(body: TeamInviteEmailsRequest, session: Session = Depends(get_session)):
    accounts, missing_ids = select_chatgpt_accounts(session, account_ids=body.account_ids)
    if missing_ids:
        raise HTTPException(400, "所选账号中有不存在或不属于 ChatGPT 的账号")

    emails: list[str] = []
    seen_emails: set[str] = set()
    for account in accounts:
        if not account_sms_verified(account):
            raise HTTPException(400, f"账号 #{account.id} 没有已接码记录")
        email = str(account.get_extra().get("bound_email") or account.email).strip()
        if not re.fullmatch(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+", email):
            raise HTTPException(400, f"账号 #{account.id} 没有可用于邀请的邮箱地址")
        email_key = email.casefold()
        if email_key in seen_emails:
            raise HTTPException(400, f"账号 #{account.id} 与另一所选账号使用同一邀请邮箱")
        seen_emails.add(email_key)
        emails.append(email)
    return {"emails": emails}


@router.post("/{account_id}/email-code")
def get_latest_email_code(account_id: int, session: Session = Depends(get_session)):
    """读取账号绑定邮箱里已有的最新验证码，不触发发送新邮件。"""
    account = session.get(AccountModel, account_id)
    if account is None:
        raise HTTPException(404, "账号不存在")
    if account.platform != "chatgpt":
        raise HTTPException(400, "只有 ChatGPT 账号支持查询邮箱验证码")

    extra = account.get_extra()
    email_addr = str(extra.get("bound_email") or account.email or "").strip()
    if not re.fullmatch(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+", email_addr):
        raise HTTPException(400, "账号没有可用于收验证码的邮箱地址")

    from core.config_store import config_store
    from services.chatgpt_otp_mailbox import resolve_otp_mail_provider

    try:
        config = config_store.get_all() or {}
        provider, reason = resolve_otp_mail_provider(
            email_addr,
            account_extra=extra,
            config=config,
        )
    except Exception as exc:
        logger.warning("账号 #%s 解析收件通道失败: %s", account_id, exc)
        raise HTTPException(502, f"收件通道初始化失败: {exc}") from exc

    if provider is None:
        raise HTTPException(409, f"找不到可用的收件通道: {reason or '未配置'}")
    peek_otp = getattr(provider, "peek_otp", None)
    if not callable(peek_otp):
        raise HTTPException(409, "当前收件通道不支持直接查询验证码")

    checked_at = datetime.now(timezone.utc).isoformat()
    try:
        code = str(peek_otp(email_addr, wait=0.0) or "").strip()
    except Exception as exc:
        logger.warning("账号 #%s 查询邮箱验证码失败: %s", account_id, exc)
        raise HTTPException(502, f"查询邮箱验证码失败: {exc}") from exc

    if not code:
        raise HTTPException(404, "收件箱里暂未找到验证码，请先触发验证码邮件后重试")
    return {
        "ok": True,
        "code": code,
        "email": email_addr,
        "provider": str(getattr(provider, "display_name", "") or ""),
        "provider_kind": str(getattr(provider, "kind", "") or ""),
        "checked_at": checked_at,
    }


@router.post("/{account_id}/team-workspace")
def inspect_team_workspace(account_id: int, session: Session = Depends(get_session)):
    """Check the saved login state and Team invitation permission for one account."""

    account = session.get(AccountModel, account_id)
    if account is None:
        raise HTTPException(404, "账号不存在")
    if account.platform != "chatgpt":
        raise HTTPException(400, "只有 ChatGPT 账号支持 Team 工作区检测")

    from core.proxy_pool import proxy_pool
    from core.proxy_utils import normalize_proxy_url
    from services.chatgpt_team import (
        TeamProtocolError,
        apply_team_workspace_to_account,
        discover_team_workspace,
        mark_workspace_inactive,
        team_login_sources,
        team_role_can_invite,
    )

    proxy = normalize_proxy_url(proxy_pool.get_next())
    login_sources = team_login_sources(account)
    if not login_sources:
        raise HTTPException(
            409,
            "账号没有可用的 access_token、refresh_token 或 session_token"
            "（过期 access_token 不计），无法检测 Team 权限",
        )

    try:
        workspace = discover_team_workspace(account, proxy=proxy)
        apply_team_workspace_to_account(account, workspace, session=session)
    except TeamProtocolError as exc:
        if is_workspace_deactivated_message(exc.error_code):
            mark_workspace_inactive(account, exc.error_code)
            status_code = 409
        elif exc.error_code == "team_access_token_unavailable":
            status_code = 409
        else:
            status_code = exc.status_code if 400 <= exc.status_code < 500 else 502
        raise HTTPException(status_code, str(exc)) from exc
    except Exception as exc:
        logger.warning("账号 #%s Team 工作区检测失败: %s", account_id, exc)
        raise HTTPException(502, f"Team 工作区检测失败: {exc}") from exc
    finally:
        session.commit()

    role = str(workspace.get("role") or "")
    return {
        **workspace,
        "can_invite": team_role_can_invite(role),
        "login_sources": login_sources,
    }


@router.post("/export-text")
def export_accounts_text(body: ExportTextRequest, session: Session = Depends(get_session)):
    if body.account_ids:
        ids = [int(v) for v in body.account_ids if int(v) > 0]
        rows = list(session.exec(select(AccountModel).where(AccountModel.id.in_(ids))).all())
        # 按前端给的顺序回填，勾选顺序就是导出顺序
        row_map = {row.id: row for row in rows}
        accounts = [row_map[i] for i in dict.fromkeys(ids) if i in row_map]
    else:
        accounts = _filtered_accounts(
            session,
            platform=body.platform,
            status=body.status,
            email=body.email,
            plus_status=body.plus_status,
            sms_verified=body.sms_verified,
            two_factor_status=body.two_factor_status,
            quality_status=body.quality_status,
            cleanup_status=body.cleanup_status,
            created_at_start=body.created_at_start,
            created_at_end=body.created_at_end,
        )

    try:
        content = render_accounts(accounts, body.format)
    except KeyError:
        raise HTTPException(400, f"未知的导出格式: {body.format}")
    except ExportFormatError as exc:
        raise HTTPException(400, str(exc))

    return {
        "format": body.format,
        "total": len(accounts),
        "lines": len([line for line in content.split("\n") if line]) if content else 0,
        "content": content,
        "filename": export_filename(body.platform, body.format),
    }


@router.post("/import")
def import_accounts(
    body: ImportRequest,
    session: Session = Depends(get_session),
):
    """批量导入账号，每行支持以下格式。

    ``邮箱----密码``、``邮箱----密码 + TOTP``、带手机号或 Token 的导出格式，
    以及项目导出的五列完整格式和旧的空格分隔格式。ChatGPT 也支持每行一个
    JSON 对象，必填 ``email`` 和 ``password``。TOTP 可填 Base32 密钥或完整的
    ``otpauth://totp/...`` 链接。
    """
    created = 0
    skipped: list[dict] = []
    errors: list[dict] = []
    existing_emails = {
        str(email or "").strip().casefold()
        for email in session.exec(
            select(AccountModel.email).where(AccountModel.platform == body.platform)
        ).all()
        if str(email or "").strip()
    }
    seen_emails: set[str] = set()

    for line_number, line in enumerate(body.lines, start=1):
        if not str(line or "").strip():
            continue

        try:
            parsed = parse_account_line(line, platform=body.platform, line_number=line_number)
        except AccountImportError as exc:
            errors.append({"line": line_number, "message": str(exc)})
            continue

        email_key = parsed.email.strip().casefold()
        if email_key in existing_emails or email_key in seen_emails:
            skipped.append(
                {"line": line_number, "email": parsed.email, "message": "账号已存在"}
            )
            continue

        extra = dict(parsed.extra)
        if parsed.totp_secret:
            extra["totp_secret"] = parsed.totp_secret
            extra["chatgpt_2fa"] = {
                "bound": True,
                "message": "导入时已带 TOTP 密钥",
                "at": datetime.now(timezone.utc).isoformat(),
            }
        if parsed.access_token:
            extra["access_token"] = parsed.access_token
        if parsed.refresh_token:
            extra["refresh_token"] = parsed.refresh_token
        if parsed.id_token:
            extra["id_token"] = parsed.id_token
        if parsed.session_token:
            extra["session_token"] = parsed.session_token

        acc = AccountModel(
            platform=body.platform,
            email=parsed.email,
            password=parsed.password,
            user_id=parsed.user_id,
            token=parsed.access_token,
            cashier_url=parsed.cashier_url,
            extra_json=json.dumps(extra, ensure_ascii=False),
        )
        session.add(acc)
        seen_emails.add(email_key)
        created += 1

    try:
        session.commit()
    except Exception as exc:
        session.rollback()
        logger.exception("批量导入失败")
        raise HTTPException(500, f"批量导入失败: {exc}") from exc

    return {
        "created": created,
        "failed": len(errors),
        "errors": errors,
        "skipped": skipped,
    }


@router.post("/batch-delete")
def batch_delete_accounts(
    body: BatchDeleteRequest,
    session: Session = Depends(get_session)
):
    """批量删除账号"""
    if not body.ids:
        raise HTTPException(400, "账号 ID 列表不能为空")
    
    if len(body.ids) > 1000:
        raise HTTPException(400, "单次最多删除 1000 个账号")
    
    deleted_count = 0
    not_found_ids = []
    
    try:
        for account_id in body.ids:
            acc = session.get(AccountModel, account_id)
            if acc:
                session.delete(acc)
                deleted_count += 1
            else:
                not_found_ids.append(account_id)
        
        session.commit()
        logger.info(f"批量删除成功: {deleted_count} 个账号")
        
        return {
            "deleted": deleted_count,
            "not_found": not_found_ids,
            "total_requested": len(body.ids)
        }
    except Exception as e:
        session.rollback()
        logger.exception("批量删除失败")
        raise HTTPException(500, f"批量删除失败: {str(e)}")


@router.post("/mark-unrecoverable-deleted")
def mark_unrecoverable_accounts_deleted(
    body: MarkUnrecoverableRequest,
    session: Session = Depends(get_session),
):
    """Mark confirmed-deleted or unrecoverable accounts for cleanup."""

    if not body.account_ids and not body.all_filtered:
        raise HTTPException(400, "请选择账号，或指定按当前筛选范围处理")

    reasons: dict[int, str] = {}

    def _keep(account: AccountModel) -> bool:
        reason = account_cleanup_delete_reason(account)
        if not reason:
            return False
        reasons[int(account.id)] = reason
        return True

    try:
        accounts, missing_ids = select_chatgpt_accounts(
            session,
            account_ids=body.account_ids,
            all_filtered=body.all_filtered,
            email=body.email,
            status=body.status,
            plus_status=body.plus_status,
            sms_verified=body.sms_verified,
            two_factor_status=body.two_factor_status,
            quality_status=body.quality_status,
            cleanup_status=body.cleanup_status,
            keep=_keep,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    requested = len(set(int(value) for value in body.account_ids if int(value) > 0))
    items = []
    for account in accounts:
        login = account.get_extra().get("chatgpt_login")
        last_login_message = (
            str(login.get("message") or "") if isinstance(login, dict) else ""
        )
        items.append(
            {
                "id": int(account.id),
                "email": account.email,
                "status": account.status,
                "reason": reasons[int(account.id)],
                "cleanup_status": account_cleanup_recommendation(account)[0],
                "last_login_message": last_login_message,
            }
        )
    already_deleted = sum(
        1 for account in accounts if account.status == DELETED_ACCOUNT_STATUS
    )
    markable = [
        account for account in accounts if account.status != DELETED_ACCOUNT_STATUS
    ]

    if body.dry_run:
        return {
            "dry_run": True,
            "matched": len(markable),
            "already_deleted": already_deleted,
            "ignored": max(requested - len(accounts), 0) if requested else 0,
            "not_found": missing_ids,
            "items": items,
        }

    marked_at = datetime.now(timezone.utc).isoformat()
    for account in markable:
        extra = account.get_extra()
        extra["chatgpt_unrecoverable"] = {
            "reason": reasons[int(account.id)],
            "marked_at": marked_at,
        }
        account.set_extra(extra)
        account.status = DELETED_ACCOUNT_STATUS
        account.updated_at = datetime.now(timezone.utc)
        session.add(account)
    session.commit()

    logger.info("已将 %s 个不可恢复账号标记为 deleted", len(markable))
    return {
        "dry_run": False,
        "matched": len(markable),
        "marked": len(markable),
        "already_deleted": already_deleted,
        "ignored": max(requested - len(accounts), 0) if requested else 0,
        "not_found": missing_ids,
        "items": items,
    }


@router.post("/delete-unrecoverable")
def delete_unrecoverable_accounts(
    body: MarkUnrecoverableRequest,
    session: Session = Depends(get_session),
):
    """Delete only accounts with explicit deletion or unrecoverable-login evidence."""

    if not body.account_ids and not body.all_filtered:
        raise HTTPException(400, "请选择账号，或指定按当前筛选范围处理")

    reasons: dict[int, str] = {}

    def _keep(account: AccountModel) -> bool:
        reason = account_cleanup_delete_reason(account)
        if not reason:
            return False
        reasons[int(account.id)] = reason
        return True

    try:
        accounts, missing_ids = select_chatgpt_accounts(
            session,
            account_ids=body.account_ids,
            all_filtered=body.all_filtered,
            email=body.email,
            status=body.status,
            plus_status=body.plus_status,
            sms_verified=body.sms_verified,
            two_factor_status=body.two_factor_status,
            quality_status=body.quality_status,
            cleanup_status=body.cleanup_status,
            keep=_keep,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    items = [
        {
            "id": int(account.id),
            "email": account.email,
            "status": account.status,
            "reason": reasons[int(account.id)],
            "cleanup_status": account_cleanup_recommendation(account)[0],
        }
        for account in accounts
    ]
    if body.dry_run:
        return {
            "dry_run": True,
            "matched": len(accounts),
            "not_found": missing_ids,
            "items": items,
        }

    try:
        for account in accounts:
            session.delete(account)
        session.commit()
    except Exception as exc:
        session.rollback()
        logger.exception("批量清理不可恢复账号失败")
        raise HTTPException(500, f"批量清理失败: {exc}") from exc

    logger.info("已删除 %s 个不可恢复账号", len(accounts))
    return {
        "dry_run": False,
        "matched": len(accounts),
        "deleted": len(accounts),
        "not_found": missing_ids,
        "items": items,
    }


@router.post("/quality-mark")
def mark_account_quality(
    body: QualityMarkRequest,
    session: Session = Depends(get_session),
):
    """Set or clear the manual 降智/限流 mark for ChatGPT accounts."""

    mark_status = str(body.mark_status or "").strip().lower()
    if mark_status not in QUALITY_MARK_STATUSES | {"unmarked"}:
        raise HTTPException(400, "无效的质量标记状态")
    if not body.account_ids and not body.all_filtered:
        raise HTTPException(400, "请选择账号，或指定按当前筛选范围处理")

    try:
        accounts, missing_ids = select_chatgpt_accounts(
            session,
            account_ids=body.account_ids,
            all_filtered=body.all_filtered,
            email=body.email,
            status=body.status,
            plus_status=body.plus_status,
            sms_verified=body.sms_verified,
            two_factor_status=body.two_factor_status,
            quality_status=body.quality_status,
            cleanup_status=body.cleanup_status,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    marked_at = datetime.now(timezone.utc).isoformat()
    note = str(body.note or "").strip()
    items = []
    for account in accounts:
        extra = account.get_extra()
        if mark_status == "unmarked":
            extra.pop("chatgpt_quality_mark", None)
        else:
            mark = {"status": mark_status, "marked_at": marked_at}
            if note:
                mark["note"] = note
            extra["chatgpt_quality_mark"] = mark
        account.set_extra(extra)
        account.updated_at = datetime.now(timezone.utc)
        session.add(account)
        items.append(
            {
                "id": int(account.id),
                "email": account.email,
                "quality_status": "" if mark_status == "unmarked" else mark_status,
            }
        )
    session.commit()

    logger.info("已更新 %s 个账号的质量标记为 %s", len(accounts), mark_status)
    return {
        "mark_status": mark_status,
        "matched": len(accounts),
        "updated": len(accounts),
        "not_found": missing_ids,
        "items": items,
    }


@router.post("/sms-verification-mark")
def mark_account_sms_verification(
    body: SmsVerificationMarkRequest,
    session: Session = Depends(get_session),
):
    """Manually set or clear SMS verification records for ChatGPT accounts."""

    if not body.account_ids and not body.all_filtered:
        raise HTTPException(400, "请选择账号，或指定按当前筛选范围处理")

    try:
        accounts, missing_ids = select_chatgpt_accounts(
            session,
            account_ids=body.account_ids,
            all_filtered=body.all_filtered,
            email=body.email,
            status=body.status,
            plus_status=body.plus_status,
            sms_verified=body.sms_verified,
            two_factor_status=body.two_factor_status,
            quality_status=body.quality_status,
            cleanup_status=body.cleanup_status,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    marked_at = datetime.now(timezone.utc).isoformat()
    updated_at = datetime.now(timezone.utc)
    updated = 0
    unchanged = 0
    items = []
    for account in accounts:
        changed = set_account_sms_verification(
            account,
            body.verified,
            marked_at=marked_at,
        )
        if changed:
            account.updated_at = updated_at
            session.add(account)
            updated += 1
        else:
            unchanged += 1
        items.append(
            {
                "id": int(account.id),
                "email": account.email,
                "sms_verified": bool(body.verified),
                "changed": changed,
            }
        )
    if updated:
        session.commit()

    logger.info("已将 %s 个账号的接码记录设置为 %s", updated, body.verified)
    return {
        "verified": bool(body.verified),
        "matched": len(accounts),
        "updated": updated,
        "unchanged": unchanged,
        "not_found": missing_ids,
        "items": items,
    }


@router.post("/check-all")
def check_all_accounts(platform: Optional[str] = None,
                       background_tasks: BackgroundTasks = None):
    from core.scheduler import scheduler
    background_tasks.add_task(scheduler.check_accounts_valid, platform)
    return {"message": "批量检测任务已启动"}


@router.get("/{account_id}")
def get_account(account_id: int, session: Session = Depends(get_session)):
    acc = session.get(AccountModel, account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    return acc


@router.patch("/{account_id}")
def update_account(account_id: int, body: AccountUpdate,
                   session: Session = Depends(get_session)):
    acc = session.get(AccountModel, account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if body.sms_verified is not None and acc.platform != "chatgpt":
        raise HTTPException(400, "仅 ChatGPT 账号支持设置接码记录")
    if body.status is not None:
        acc.status = body.status
    if body.token is not None:
        acc.token = body.token
    if body.cashier_url is not None:
        acc.cashier_url = body.cashier_url
    if body.sms_verified is not None:
        set_account_sms_verification(
            acc,
            body.sms_verified,
            marked_at=datetime.now(timezone.utc).isoformat(),
        )
    acc.updated_at = datetime.now(timezone.utc)
    session.add(acc)
    session.commit()
    session.refresh(acc)
    return acc


@router.delete("/{account_id}")
def delete_account(account_id: int, session: Session = Depends(get_session)):
    acc = session.get(AccountModel, account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    session.delete(acc)
    session.commit()
    return {"ok": True}


@router.post("/{account_id}/check")
def check_account(account_id: int, background_tasks: BackgroundTasks,
                  session: Session = Depends(get_session)):
    acc = session.get(AccountModel, account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    background_tasks.add_task(_do_check, account_id)
    return {"message": "检测任务已启动"}


def _do_check(account_id: int):
    from core.db import engine
    from sqlmodel import Session
    with Session(engine) as s:
        acc = s.get(AccountModel, account_id)
    if acc:
        from core.base_platform import Account, RegisterConfig
        from core.registry import get
        try:
            PlatformCls = get(acc.platform)
            plugin = PlatformCls(config=RegisterConfig())
            obj = Account(platform=acc.platform, email=acc.email,
                         password=acc.password, user_id=acc.user_id,
                         region=acc.region, token=acc.token,
                         extra=json.loads(acc.extra_json or "{}"))
            valid = plugin.check_valid(obj)
            with Session(engine) as s:
                a = s.get(AccountModel, account_id)
                if a:
                    if a.platform != "chatgpt":
                        a.status = a.status if valid else "invalid"
                    a.updated_at = datetime.now(timezone.utc)
                    s.add(a)
                    s.commit()
        except Exception:
            logger.exception("检测账号 %s 时出错", account_id)
