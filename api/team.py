"""Team workspace views backed by the shared ChatGPT account pool."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session, select

from core.db import AccountModel, get_session
from services.chatgpt_account_state import (
    CLEANUP_DELETABLE_STATUSES,
    account_cleanup_recommendation,
    account_plus_status,
    account_quality_status,
    account_sms_verified,
    account_two_factor_state,
    is_workspace_deactivated_message,
)
from services.chatgpt_team import (
    TeamProtocolError,
    apply_team_membership_to_account,
    apply_team_workspace_to_account,
    clear_team_membership_from_account,
    decline_team_workspace_invite,
    discover_team_workspace,
    get_team_workspace_capacity,
    leave_team_workspace,
    list_team_workspace_invites,
    list_team_workspace_members,
    mark_workspace_inactive,
    refresh_team_workspace_snapshot,
    remove_team_workspace_member,
    resolve_team_workspace,
    save_team_workspace_snapshot,
    team_login_sources,
    team_role_can_invite,
    team_role_is_owner,
    update_team_workspace_member_role,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/team", tags=["team"])

CACHE_TTL_SECONDS = 300


class TeamMemberRoleUpdate(BaseModel):
    role: str


class TeamInviteDecline(BaseModel):
    account_id: int
    workspace_id: str
    invite_id: str


class TeamMembersLeave(BaseModel):
    account_ids: list[int] = []


def _parse_utc(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _account_team_mark_time(account: AccountModel) -> datetime | None:
    extra = _account_extra(account)
    team = (
        extra.get("chatgpt_team")
        if isinstance(extra.get("chatgpt_team"), dict)
        else {}
    )
    plus_check = (
        extra.get("plus_check")
        if isinstance(extra.get("plus_check"), dict)
        else {}
    )
    marks = [
        parsed
        for parsed in (
            _parse_utc(team.get("checked_at")),
            _parse_utc(plus_check.get("checked_at")),
        )
        if parsed is not None
    ]
    return max(marks) if marks else None


def _account_extra(account: AccountModel) -> dict[str, Any]:
    try:
        value = account.get_extra()
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def _account_email(account: AccountModel) -> str:
    extra = _account_extra(account)
    return str(extra.get("bound_email") or account.email or "").strip()


def _plan_label(account: AccountModel) -> str:
    extra = _account_extra(account)
    plus_check = (
        extra.get("plus_check")
        if isinstance(extra.get("plus_check"), dict)
        else {}
    )
    team = (
        extra.get("chatgpt_team")
        if isinstance(extra.get("chatgpt_team"), dict)
        else {}
    )
    team_status = str(team.get("status") or "").strip().casefold()
    team_plan = str(team.get("plan") or team.get("plan_type") or "").strip().casefold()
    team_workspace_id = str(team.get("workspace_id") or "").strip()
    if account_plus_status(account) == "team_inactive":
        plan = team_plan or str(plus_check.get("plan") or plus_check.get("workspace_plan_type") or "").casefold()
        return "Enterprise 已停用" if plan == "enterprise" else "Team 已停用"
    if team_workspace_id:
        if team_plan == "enterprise":
            return "Enterprise"
        if team_status == "active" or team_plan in {
            "team",
            "business",
            "chatgptbusinessplan",
        }:
            return "Team"

    plus_workspace_id = str(
        plus_check.get("workspace_account_id")
        or plus_check.get("workspace_id")
        or ""
    ).strip()
    plus_workspace_plan = str(
        plus_check.get("workspace_plan_type")
        or plus_check.get("workspace_plan")
        or plus_check.get("workspace_kind")
        or ""
    ).strip().casefold()
    if plus_workspace_id:
        if plus_workspace_plan == "enterprise":
            return "Enterprise"
        if plus_workspace_plan in {
            "team",
            "business",
            "chatgptbusinessplan",
            "edu",
            "k12",
        }:
            return "Team"

    status = str(plus_check.get("status") or "").strip().casefold()
    if status == "team_active":
        return "Team"
    if status == "plus_active":
        return "Plus"
    if status in {"free", "trial_eligible"}:
        return "Free"

    local = (
        extra.get("chatgpt_local")
        if isinstance(extra.get("chatgpt_local"), dict)
        else {}
    )
    subscription = (
        local.get("subscription")
        if isinstance(local.get("subscription"), dict)
        else {}
    )
    plan = str(
        subscription.get("plan")
        or team.get("plan")
        or extra.get("plan_type")
        or ""
    ).strip().casefold()
    if plan in {"team", "business", "chatgptbusinessplan"}:
        return "Team"
    if plan == "enterprise":
        return "Enterprise"
    if plan == "plus":
        return "Plus"
    if plan == "free":
        return "Free"
    return "未检测"


def _account_ref(account: AccountModel) -> dict[str, Any]:
    extra = _account_extra(account)
    team = (
        extra.get("chatgpt_team")
        if isinstance(extra.get("chatgpt_team"), dict)
        else {}
    )
    plus_check = (
        extra.get("plus_check")
        if isinstance(extra.get("plus_check"), dict)
        else {}
    )
    local = (
        extra.get("chatgpt_local")
        if isinstance(extra.get("chatgpt_local"), dict)
        else {}
    )
    subscription = (
        local.get("subscription")
        if isinstance(local.get("subscription"), dict)
        else {}
    )
    cache = extra.get("team_workspace_cache")
    workspace = (
        cache.get("workspace")
        if isinstance(cache, dict) and isinstance(cache.get("workspace"), dict)
        else {}
    )
    login_sources = team_login_sources(account)
    email = _account_email(account)
    quality_mark = (
        extra.get("chatgpt_quality_mark")
        if isinstance(extra.get("chatgpt_quality_mark"), dict)
        else {}
    )
    cleanup_status, cleanup_reason = account_cleanup_recommendation(account)
    return {
        "account_id": account.id,
        "email": email,
        "status": account.status,
        "plan": _plan_label(account),
        "two_factor": account_two_factor_state(account),
        "sms_verified": account_sms_verified(account),
        "quality_status": account_quality_status(account),
        "quality_note": str(quality_mark.get("note") or "").strip(),
        "quality_marked_at": str(quality_mark.get("marked_at") or "").strip(),
        "cleanup_status": cleanup_status,
        "cleanup_reason": cleanup_reason,
        "cleanup_deletable": cleanup_status in CLEANUP_DELETABLE_STATUSES,
        "role": str(
            team.get("role")
            or workspace.get("role")
            or plus_check.get("role")
            or plus_check.get("inactive_role")
            or plus_check.get("workspace_role")
            or subscription.get("role")
            or subscription.get("workspace_role")
            or ""
        ).strip(),
        "workspace_id": str(
            team.get("workspace_id")
            or workspace.get("workspace_id")
            or plus_check.get("workspace_id")
            or plus_check.get("inactive_workspace_id")
            or plus_check.get("workspace_account_id")
            or subscription.get("workspace_account_id")
            or extra.get("workspace_account_id")
            or extra.get("workspace_id")
            or ""
        ).strip(),
        "workspace_name": str(
            team.get("workspace_name")
            or workspace.get("workspace_name")
            or plus_check.get("workspace_name")
            or subscription.get("workspace_name")
            or extra.get("workspace_name")
            or ""
        ).strip(),
        "login_sources": login_sources,
        "has_refresh_token": "refresh_token" in login_sources,
        "can_password_login": bool(
            email and str(getattr(account, "password", "") or "").strip()
        ),
    }


def _cached_snapshot(account: AccountModel) -> dict[str, Any]:
    cache = _account_extra(account).get("team_workspace_cache")
    return cache if isinstance(cache, dict) else {}


def _snapshot_member_emails(snapshot: dict[str, Any]) -> list[str]:
    members = snapshot.get("members") if isinstance(snapshot, dict) else None
    if not isinstance(members, list):
        return []
    emails = {
        str(member.get("email") or "").strip().casefold()
        for member in members
        if isinstance(member, dict)
    }
    return sorted(email for email in emails if email)


def _workspace_from_account(account: AccountModel) -> dict[str, Any]:
    extra = _account_extra(account)
    team = (
        extra.get("chatgpt_team")
        if isinstance(extra.get("chatgpt_team"), dict)
        else {}
    )
    snapshot = _cached_snapshot(account)
    workspace = (
        snapshot.get("workspace")
        if isinstance(snapshot.get("workspace"), dict)
        else {}
    )
    plus_check = (
        extra.get("plus_check")
        if isinstance(extra.get("plus_check"), dict)
        else {}
    )
    local = (
        extra.get("chatgpt_local")
        if isinstance(extra.get("chatgpt_local"), dict)
        else {}
    )
    subscription = (
        local.get("subscription")
        if isinstance(local.get("subscription"), dict)
        else {}
    )
    workspace_id = str(
        workspace.get("workspace_id")
        or team.get("workspace_id")
        or plus_check.get("workspace_id")
        or plus_check.get("inactive_workspace_id")
        or plus_check.get("workspace_account_id")
        or subscription.get("workspace_account_id")
        or extra.get("workspace_id")
        or extra.get("workspace_account_id")
        or ""
    ).strip()
    if not workspace_id:
        return {}
    record_id = team.get("workspace_id") or plus_check.get("inactive_workspace_id")
    inactive = account_plus_status(account) == "team_inactive" and (not record_id or record_id == workspace_id)
    plan = str(workspace.get("plan") or team.get("plan") or team.get("plan_type") or "team")
    return {
        **workspace,
        "status": "inactive" if inactive else "active",
        "reason": str(team.get("reason") or plus_check.get("reason") or "") if inactive else "",
        "workspace_id": workspace_id,
        "workspace_name": str(
            workspace.get("workspace_name")
            or team.get("workspace_name")
            or plus_check.get("workspace_name")
            or subscription.get("workspace_name")
            or extra.get("workspace_name")
            or ""
        ).strip(),
        "plan": plan,
        "plan_type": str(
            workspace.get("plan_type")
            or team.get("plan_type")
            or plus_check.get("workspace_plan_type")
            or ("Enterprise" if plan.casefold() == "enterprise" else "Team")
        ).strip(),
        "role": str(
            workspace.get("role")
            or team.get("role")
            or plus_check.get("role")
            or plus_check.get("inactive_role")
            or plus_check.get("workspace_role")
            or subscription.get("role")
            or subscription.get("workspace_role")
            or ""
        ).strip(),
    }


def _is_team_hint(account: AccountModel) -> bool:
    extra = _account_extra(account)
    plus_check = (
        extra.get("plus_check")
        if isinstance(extra.get("plus_check"), dict)
        else {}
    )
    team = (
        extra.get("chatgpt_team")
        if isinstance(extra.get("chatgpt_team"), dict)
        else {}
    )
    return bool(
        str(plus_check.get("status") or "").casefold() == "team_active"
        or plus_check.get("workspace_account_id")
        or plus_check.get("inactive_workspace_id")
        or team.get("workspace_id")
        or extra.get("workspace_id")
        or extra.get("workspace_account_id")
        or _plan_label(account) in {"Team", "Enterprise"}
    )


def _chatgpt_accounts(session: Session) -> list[AccountModel]:
    return list(
        session.exec(
            select(AccountModel).where(AccountModel.platform == "chatgpt")
        ).all()
    )


def _workspace_capacity(snapshot: dict[str, Any]) -> dict[str, Any]:
    raw = snapshot.get("capacity")
    if not isinstance(raw, dict):
        raw = {}

    def count(key: str) -> int | None:
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    total = count("total_seats")
    used = count("used_seats")
    available = count("available_seats")
    known = (
        raw.get("status") == "known"
        and total is not None
        and used is not None
        and available is not None
    )
    invites = snapshot.get("invites")
    invite_items = [
        item
        for item in (invites if isinstance(invites, list) else [])
        if isinstance(item, dict)
    ]
    pending_default_invites = sum(
        1
        for item in invite_items
        if str(item.get("seat_type") or "").strip().casefold()
        in {"", "default"}
    )
    invites_complete = snapshot.get("invites_complete")
    if not isinstance(invites_complete, bool):
        warnings = snapshot.get("warnings")
        warnings = warnings if isinstance(warnings, list) else []
        invites_complete = not any(
            "待邀请列表读取失败" in str(item)
            for item in warnings
        )
    invitable = (
        max(0, available - pending_default_invites)
        if known and invites_complete and available is not None
        else None
    )
    return {
        "status": "known" if known else "unavailable",
        "total_seats": total if known else None,
        "used_seats": used if known else None,
        "available_seats": available if known else None,
        "pending_invites": len(invite_items),
        "pending_seat_reservations": pending_default_invites,
        "invitable_seats": invitable,
        "invites_complete": invites_complete,
        "is_full": bool(invitable <= 0) if invitable is not None else None,
        "plan_type": str(raw.get("plan_type") or "").strip() if known else "",
        "active_until": str(raw.get("active_until") or "").strip() if known else "",
        "seat_capacity": (
            raw.get("seat_capacity")
            if known and isinstance(raw.get("seat_capacity"), list)
            else []
        ),
        "assigned": (
            raw.get("assigned")
            if known and isinstance(raw.get("assigned"), dict)
            else {}
        ),
        "checked_at": str(raw.get("checked_at") or "").strip() if known else "",
    }


def build_workspace_overview(
    accounts: list[AccountModel],
    *,
    include_candidates: bool = True,
) -> dict[str, Any]:
    grouped: dict[str, dict[str, Any]] = {}
    status_times: dict[str, datetime] = {}
    candidates: list[dict[str, Any]] = []

    for account in accounts:
        ref = _account_ref(account)
        if include_candidates and (ref["login_sources"] or ref["can_password_login"]):
            candidates.append(
                {
                    **ref,
                    "team_hint": _is_team_hint(account),
                    "owner_hint": team_role_can_invite(ref["role"]),
                }
            )

        workspace = _workspace_from_account(account)
        if not workspace or not team_role_can_invite(workspace.get("role")):
            continue

        workspace_id = str(workspace["workspace_id"])
        snapshot = _cached_snapshot(account)
        checked_at = str(snapshot.get("checked_at") or "").strip()
        status_time = _account_team_mark_time(account) or _parse_utc(checked_at) or datetime.min.replace(tzinfo=timezone.utc)
        current = grouped.get(workspace_id)
        if current is None:
            status_times[workspace_id] = status_time
            grouped[workspace_id] = {
                "workspace_id": workspace_id,
                "status": workspace["status"],
                "reason": workspace["reason"],
                "workspace_name": str(
                    workspace.get("workspace_name") or ""
                ).strip(),
                "plan": str(workspace.get("plan") or "team"),
                "plan_type": str(
                    workspace.get("plan_type") or "Team"
                ).strip(),
                "role": str(workspace.get("role") or "").strip(),
                "owner_account_id": account.id,
                "owner_email": ref["email"],
                "owners": [ref],
                "member_count": len(
                    snapshot.get("members")
                    if isinstance(snapshot.get("members"), list)
                    else []
                ),
                "pending_count": len(
                    snapshot.get("invites")
                    if isinstance(snapshot.get("invites"), list)
                    else []
                ),
                "capacity": _workspace_capacity(snapshot),
                "member_emails": _snapshot_member_emails(snapshot),
                "checked_at": checked_at,
                "has_cache": bool(snapshot),
            }
            continue

        current["owners"].append(ref)
        if status_time > status_times[workspace_id]:
            current.update(status=workspace["status"], reason=workspace["reason"])
            status_times[workspace_id] = status_time
        current_checked_at = str(current.get("checked_at") or "")
        if checked_at and checked_at > current_checked_at:
            current.update(
                {
                    "workspace_name": str(
                        workspace.get("workspace_name") or ""
                    ).strip(),
                    "plan": str(workspace.get("plan") or "team"),
                    "plan_type": str(
                        workspace.get("plan_type") or "Team"
                    ).strip(),
                    "role": str(workspace.get("role") or "").strip(),
                    "owner_account_id": account.id,
                    "owner_email": ref["email"],
                    "member_count": len(
                        snapshot.get("members")
                        if isinstance(snapshot.get("members"), list)
                        else []
                    ),
                    "pending_count": len(
                        snapshot.get("invites")
                        if isinstance(snapshot.get("invites"), list)
                        else []
                    ),
                    "capacity": _workspace_capacity(snapshot),
                    "member_emails": _snapshot_member_emails(snapshot),
                    "checked_at": checked_at,
                    "has_cache": True,
                }
            )

    candidates.sort(
        key=lambda item: (
            not bool(item.get("owner_hint")),
            not bool(item.get("team_hint")),
            str(item.get("plan") or "") != "Team",
            str(item.get("email") or "").casefold(),
        )
    )
    workspaces = list(grouped.values())
    workspaces.sort(
        key=lambda item: (
            str(item.get("checked_at") or ""),
            str(item.get("workspace_name") or "").casefold(),
        ),
        reverse=True,
    )
    return {
        "workspaces": workspaces,
        "candidates": candidates,
        "workspace_count": len(workspaces),
        "candidate_count": len(candidates),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def _pool_email_map(
    accounts: list[AccountModel],
) -> dict[str, AccountModel]:
    result: dict[str, AccountModel] = {}
    for account in accounts:
        email = _account_email(account).casefold()
        if email:
            result.setdefault(email, account)
    return result


def _apply_remote_members_to_pool(
    accounts: list[AccountModel],
    workspace: dict[str, Any],
    members: list[dict[str, Any]],
    *,
    session: Session,
) -> None:
    account_by_email = _pool_email_map(accounts)
    for member in members:
        email = str(member.get("email") or "").strip().casefold()
        local = account_by_email.get(email)
        if local is None:
            continue
        member_workspace = {
            **workspace,
            "role": str(member.get("role") or "standard-user").strip(),
        }
        apply_team_membership_to_account(
            local,
            {"workspace": member_workspace},
            session=session,
        )


def _enrich_remote_item(
    item: dict[str, Any],
    account_by_email: dict[str, AccountModel],
) -> dict[str, Any]:
    email = str(item.get("email") or "").strip().casefold()
    local = account_by_email.get(email)
    return {
        **item,
        "local_account": _account_ref(local) if local is not None else None,
    }


def _workspace_view(
    owner: AccountModel,
    accounts: list[AccountModel],
) -> dict[str, Any]:
    snapshot = _cached_snapshot(owner)
    workspace = _workspace_from_account(owner)
    if not snapshot or not workspace:
        raise HTTPException(404, "该主号还没有 Team 同步记录")

    members = (
        snapshot.get("members")
        if isinstance(snapshot.get("members"), list)
        else []
    )
    invites = (
        snapshot.get("invites")
        if isinstance(snapshot.get("invites"), list)
        else []
    )
    account_by_email = _pool_email_map(accounts)
    enriched_members = [
        _enrich_remote_item(item, account_by_email)
        for item in members
        if isinstance(item, dict)
    ]
    enriched_invites = [
        _enrich_remote_item(item, account_by_email)
        for item in invites
        if isinstance(item, dict)
    ]
    remote_emails = {
        str(item.get("email") or "").strip().casefold()
        for item in enriched_members
    }
    workspace_id = str(workspace.get("workspace_id") or "").strip()
    local_only_members: list[dict[str, Any]] = []
    latest_local_mark: datetime | None = None
    for account in accounts:
        if account.id == owner.id:
            continue
        account_workspace = _workspace_from_account(account)
        if str(account_workspace.get("workspace_id") or "") != workspace_id:
            continue
        mark_time = _account_team_mark_time(account)
        if mark_time is not None and (
            latest_local_mark is None or mark_time > latest_local_mark
        ):
            latest_local_mark = mark_time
        email = _account_email(account).casefold()
        if email and email not in remote_emails:
            local_only_members.append(_account_ref(account))

    checked_at = str(snapshot.get("checked_at") or "")
    snapshot_time = _parse_utc(checked_at)
    now = datetime.now(timezone.utc)
    cache_age_seconds = (
        max(0, int((now - snapshot_time).total_seconds()))
        if snapshot_time is not None
        else None
    )
    cache_stale = bool(
        snapshot_time is None
        or (
            cache_age_seconds is not None
            and cache_age_seconds > CACHE_TTL_SECONDS
        )
        or (
            latest_local_mark is not None
            and latest_local_mark > snapshot_time
        )
    )

    return {
        "owner": _account_ref(owner),
        "workspace": workspace,
        "checked_at": checked_at,
        "cache_stale": cache_stale,
        "cache_age_seconds": cache_age_seconds,
        "capacity": _workspace_capacity(snapshot),
        "local_mark_checked_at": (
            latest_local_mark.isoformat() if latest_local_mark else ""
        ),
        "warnings": (
            snapshot.get("warnings")
            if isinstance(snapshot.get("warnings"), list)
            else []
        ),
        "members": enriched_members,
        "invites": enriched_invites,
        "local_only_members": local_only_members,
        "counts": {
            "members": len(enriched_members),
            "pending_invites": len(enriched_invites),
            "pool_members": sum(
                1
                for item in enriched_members
                if item.get("local_account")
            ),
            "external_members": sum(
                1
                for item in enriched_members
                if not item.get("local_account")
            ),
            "local_only_members": len(local_only_members),
        },
    }


def _team_error_status(exc: TeamProtocolError) -> int:
    if is_workspace_deactivated_message(exc.error_code) or exc.error_code in {
        "team_access_token_unavailable",
        "team_invite_permission_denied",
    }:
        return 409
    if 400 <= exc.status_code < 500:
        return exc.status_code
    return 502


def _owner_workspace_id(owner: AccountModel) -> str:
    snapshot = _cached_snapshot(owner)
    workspace = (
        snapshot.get("workspace")
        if isinstance(snapshot.get("workspace"), dict)
        else {}
    )
    workspace_id = str(workspace.get("workspace_id") or "").strip()
    if workspace_id:
        return workspace_id
    return str(_workspace_from_account(owner).get("workspace_id") or "").strip()


def _account_team_workspace_id(account: AccountModel) -> str:
    team = _account_extra(account).get("chatgpt_team")
    if isinstance(team, dict):
        workspace_id = str(team.get("workspace_id") or "").strip()
        if workspace_id:
            return workspace_id
    return str(_workspace_from_account(account).get("workspace_id") or "").strip()


def _workspace_bound_accounts(
    accounts: list[AccountModel],
    workspace_id: str,
    *,
    exclude_id: int | None = None,
    member_emails: set[str] | None = None,
) -> list[AccountModel]:
    target_emails = {
        str(email or "").strip().casefold()
        for email in (member_emails or set())
    } - {""}
    result: list[AccountModel] = []
    for account in accounts:
        if exclude_id is not None and account.id == exclude_id:
            continue
        if _account_team_workspace_id(account) == workspace_id:
            result.append(account)
            continue
        email = _account_email(account).casefold()
        if email and email in target_emails:
            result.append(account)
    return result


@router.get("/workspaces")
def list_team_workspaces(session: Session = Depends(get_session)):
    return build_workspace_overview(_chatgpt_accounts(session))


@router.get("/admins")
def list_team_admin_accounts(session: Session = Depends(get_session)):
    """Return only accounts confirmed as Team owner/admin."""

    items: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for account in _chatgpt_accounts(session):
        ref = _account_ref(account)
        if not team_role_can_invite(ref.get("role")):
            continue
        account_id = int(ref["account_id"])
        email = str(ref.get("email") or "").strip()
        key = (account_id, email.casefold())
        if key in seen:
            continue
        seen.add(key)
        items.append(
            {
                key_name: ref.get(key_name)
                for key_name in (
                    "account_id",
                    "email",
                    "status",
                    "plan",
                    "role",
                    "workspace_id",
                    "workspace_name",
                )
            }
        )

    items.sort(
        key=lambda item: (
            not bool(item.get("workspace_id")),
            str(item.get("workspace_name") or "").casefold(),
            str(item.get("email") or "").casefold(),
        )
    )
    return {"items": items, "total": len(items)}


@router.get("/workspaces/{admin_account_id}")
def get_team_workspace(
    admin_account_id: int,
    session: Session = Depends(get_session),
):
    owner = session.get(AccountModel, admin_account_id)
    if owner is None or owner.platform != "chatgpt":
        raise HTTPException(404, "Team 主号不存在或不是 ChatGPT 账号")
    return _workspace_view(owner, _chatgpt_accounts(session))


@router.post("/workspaces/{admin_account_id}/sync")
def sync_team_workspace(
    admin_account_id: int,
    workspace_id: str = "",
    session: Session = Depends(get_session),
):
    from core.proxy_pool import proxy_pool
    from core.proxy_utils import normalize_proxy_url

    owner = session.get(AccountModel, admin_account_id)
    if owner is None or owner.platform != "chatgpt":
        raise HTTPException(404, "Team 主号不存在或不是 ChatGPT 账号")
    if not team_login_sources(owner):
        raise HTTPException(
            409,
            "该账号没有可用的 access_token、refresh_token 或 session_token"
            "（过期 access_token 不计）",
        )

    proxy = normalize_proxy_url(proxy_pool.get_next())
    try:
        requested_workspace_id = str(workspace_id or "").strip()
        workspace = (
            resolve_team_workspace(
                owner,
                requested_workspace_id,
                proxy=proxy,
            )
            if requested_workspace_id
            else discover_team_workspace(owner, proxy=proxy)
        )
        if not team_role_can_invite(workspace.get("role")):
            raise TeamProtocolError(
                f"账号 {_account_email(owner)} 在当前工作区的角色是 "
                f"{workspace.get('role') or 'unknown'}，不能作为 Team 主号",
                error_code="team_invite_permission_denied",
            )

        apply_team_workspace_to_account(owner, workspace, session=session)
        workspace_id = str(workspace.get("workspace_id") or "").strip()
        warnings: list[str] = []
        invites_complete = True
        try:
            capacity = get_team_workspace_capacity(
                owner,
                workspace_id,
                proxy=proxy,
            )
        except TeamProtocolError as exc:
            capacity = {}
            warnings.append(f"席位容量读取失败：{exc}")
        try:
            members = list_team_workspace_members(
                owner,
                workspace_id,
                proxy=proxy,
            )
        except TeamProtocolError:
            # Never replace a good member snapshot with an empty list just
            # because this one request failed; the caller shows the error and
            # keeps the previous remote view.
            raise
        try:
            invites = list_team_workspace_invites(
                owner,
                workspace_id,
                proxy=proxy,
            )
        except TeamProtocolError as exc:
            invites = []
            invites_complete = False
            warnings.append(f"待邀请列表读取失败：{exc}")

        accounts = _chatgpt_accounts(session)
        _apply_remote_members_to_pool(
            accounts,
            workspace,
            members,
            session=session,
        )

        save_team_workspace_snapshot(
            owner,
            workspace,
            members,
            invites,
            capacity=capacity,
            invites_complete=invites_complete,
            warnings=warnings,
            session=session,
        )
        session.commit()
        session.refresh(owner)
        return _workspace_view(owner, _chatgpt_accounts(session))
    except TeamProtocolError as exc:
        if is_workspace_deactivated_message(exc.error_code):
            mark_workspace_inactive(owner, exc.error_code, workspace_id)
            session.commit()
        raise HTTPException(
            _team_error_status(exc),
            str(exc),
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Team 工作区同步失败: account=%s", admin_account_id)
        raise HTTPException(502, f"Team 工作区同步失败：{exc}") from exc
    finally:
        # Token refresh helpers may have updated the owner even when a later
        # remote request failed.
        try:
            session.add(owner)
            session.commit()
        except Exception:
            session.rollback()


@router.patch("/workspaces/{admin_account_id}/members/{member_user_id}/role")
def update_team_workspace_member_role_endpoint(
    admin_account_id: int,
    member_user_id: str,
    req: TeamMemberRoleUpdate,
    session: Session = Depends(get_session),
):
    from core.proxy_pool import proxy_pool
    from core.proxy_utils import normalize_proxy_url

    owner = session.get(AccountModel, admin_account_id)
    if owner is None or owner.platform != "chatgpt":
        raise HTTPException(404, "Team 主号不存在或不是 ChatGPT 账号")
    if not team_login_sources(owner):
        raise HTTPException(
            409,
            "该账号没有可用的 access_token、refresh_token 或 session_token"
            "（过期 access_token 不计）",
        )

    requested_role = str(req.role or "").strip().casefold().replace("_", "-")
    if requested_role in {"owner", "account-owner", "workspace-owner"}:
        target_role = "owner"
    elif requested_role in {"member", "standard-user", "user"}:
        target_role = "member"
    else:
        raise HTTPException(400, "只支持将成员设置为 Team 所有者或普通成员")
    target_label = "所有者" if target_role == "owner" else "成员"
    local_role = "account-owner" if target_role == "owner" else "standard-user"

    snapshot = _cached_snapshot(owner)
    workspace = (
        snapshot.get("workspace")
        if isinstance(snapshot.get("workspace"), dict)
        else {}
    )
    if not workspace:
        workspace = _workspace_from_account(owner)
    workspace_id = str(workspace.get("workspace_id") or "").strip()
    if not workspace_id:
        raise HTTPException(404, "该主号还没有 Team 同步记录，请先同步")

    actor_role = str(
        workspace.get("role") or _account_ref(owner).get("role") or ""
    ).strip()
    if not team_role_is_owner(actor_role):
        raise HTTPException(
            403,
            f"当前主号角色是 {actor_role or 'unknown'}，只有 Team 所有者可以修改成员角色",
        )

    members = (
        snapshot.get("members")
        if isinstance(snapshot.get("members"), list)
        else []
    )
    member = next(
        (
            item
            for item in members
            if isinstance(item, dict)
            and str(item.get("user_id") or "").strip() == member_user_id
        ),
        None,
    )
    if member is None:
        raise HTTPException(404, "远端成员不存在或快照已过期，请先同步后再操作")

    member_email = str(member.get("email") or "").strip()
    if (
        member_email
        and member_email.casefold() == _account_email(owner).casefold()
    ):
        raise HTTPException(400, "不能修改当前操作主号自己的角色")

    member_role = str(member.get("role") or "").strip().casefold().replace("_", "-")
    if target_role == "owner" and team_role_is_owner(member_role):
        return _workspace_view(owner, _chatgpt_accounts(session))
    if target_role == "member" and member_role in {"member", "standard-user", "user"}:
        return _workspace_view(owner, _chatgpt_accounts(session))

    proxy = normalize_proxy_url(proxy_pool.get_next())
    try:
        update_team_workspace_member_role(
            owner,
            workspace_id,
            member_user_id,
            target_role,
            proxy=proxy,
        )
    except TeamProtocolError as exc:
        raise HTTPException(_team_error_status(exc), str(exc)) from exc
    except Exception as exc:
        logger.exception(
            "Team 设置成员角色失败: account=%s member=%s role=%s",
            admin_account_id,
            member_user_id,
            target_role,
        )
        raise HTTPException(502, f"设置{target_label}失败：{exc}") from exc
    finally:
        # Token refresh can happen before a failed PATCH. Persist that
        # credential update without committing an unconfirmed role change.
        try:
            session.add(owner)
            session.commit()
        except Exception:
            session.rollback()

    accounts = _chatgpt_accounts(session)
    try:
        refreshed = refresh_team_workspace_snapshot(
            owner,
            workspace=workspace,
            proxy=proxy,
            session=session,
        )
    except Exception as exc:
        # The remote role change already succeeded. Keep the cached view
        # truthful instead of reporting the whole action as failed.
        logger.warning(
            "Team 成员角色已设置但刷新列表失败: account=%s member=%s role=%s",
            admin_account_id,
            member_user_id,
            target_role,
            exc_info=True,
        )
        cached = _cached_snapshot(owner)
        cached_members = (
            cached.get("members")
            if isinstance(cached.get("members"), list)
            else []
        )
        updated_members: list[dict[str, Any]] = []
        matched = False
        for item in cached_members:
            if not isinstance(item, dict):
                continue
            updated = dict(item)
            if str(updated.get("user_id") or "").strip() == member_user_id:
                updated["role"] = local_role
                matched = True
            updated_members.append(updated)
        if not matched:
            updated_members.append(
                {
                    "user_id": member_user_id,
                    "email": member_email,
                    "role": local_role,
                    "status": "active",
                }
            )
        cached_invites = (
            cached.get("invites")
            if isinstance(cached.get("invites"), list)
            else []
        )
        save_team_workspace_snapshot(
            owner,
            workspace,
            updated_members,
            cached_invites,
            warnings=[f"{target_label}已设置，但刷新列表失败：{exc}"],
            session=session,
        )
        if member_email:
            local = _pool_email_map(accounts).get(member_email.casefold())
            if local is not None:
                apply_team_membership_to_account(
                    local,
                    {
                        "workspace": {
                            **workspace,
                            "role": local_role,
                        }
                    },
                    session=session,
                )
    else:
        _apply_remote_members_to_pool(
            accounts,
            workspace,
            refreshed["members"],
            session=session,
        )

    try:
        session.commit()
        session.refresh(owner)
        return _workspace_view(owner, _chatgpt_accounts(session))
    except Exception as exc:
        session.rollback()
        logger.exception(
            "Team 成员角色已设置但本地状态保存失败: account=%s member=%s role=%s",
            admin_account_id,
            member_user_id,
            target_role,
        )
        raise HTTPException(
            502,
            f"已设置远端{target_label}，但本地状态保存失败：{exc}",
        ) from exc


@router.delete("/workspaces/{admin_account_id}/members/{member_user_id}")
def delete_team_workspace_member(
    admin_account_id: int,
    member_user_id: str,
    session: Session = Depends(get_session),
):
    from core.proxy_pool import proxy_pool
    from core.proxy_utils import normalize_proxy_url

    owner = session.get(AccountModel, admin_account_id)
    if owner is None or owner.platform != "chatgpt":
        raise HTTPException(404, "Team 主号不存在或不是 ChatGPT 账号")
    if not team_login_sources(owner):
        raise HTTPException(
            409,
            "该账号没有可用的 access_token、refresh_token 或 session_token"
            "（过期 access_token 不计）",
        )

    snapshot = _cached_snapshot(owner)
    workspace = (
        snapshot.get("workspace")
        if isinstance(snapshot.get("workspace"), dict)
        else {}
    )
    if not workspace:
        workspace = _workspace_from_account(owner)
    workspace_id = str(workspace.get("workspace_id") or "").strip()
    if not workspace_id:
        raise HTTPException(404, "该主号还没有 Team 同步记录，请先同步")

    role = str(
        workspace.get("role") or _account_ref(owner).get("role") or ""
    ).strip()
    if not team_role_can_invite(role):
        raise HTTPException(
            409,
            f"该主号在当前工作区的角色是 {role or 'unknown'}，不能移除成员",
        )

    members = (
        snapshot.get("members")
        if isinstance(snapshot.get("members"), list)
        else []
    )
    member = next(
        (
            item
            for item in members
            if isinstance(item, dict)
            and str(item.get("user_id") or "").strip() == member_user_id
        ),
        None,
    )
    if member is None:
        raise HTTPException(404, "远端成员不存在或快照已过期，请先同步后再操作")

    member_email = str(member.get("email") or "").strip()
    owner_email = _account_email(owner)
    if (
        member_email
        and owner_email
        and member_email.casefold() == owner_email.casefold()
    ):
        raise HTTPException(400, "不能移除 Team 主号本人")
    if team_role_is_owner(member.get("role")):
        raise HTTPException(400, "不能移除 Team 所有者")

    proxy = normalize_proxy_url(proxy_pool.get_next())
    try:
        remove_team_workspace_member(
            owner,
            workspace_id,
            member_user_id,
            proxy=proxy,
        )
    except TeamProtocolError as exc:
        raise HTTPException(_team_error_status(exc), str(exc)) from exc
    except Exception as exc:
        logger.exception(
            "Team 成员移除失败: account=%s member=%s",
            admin_account_id,
            member_user_id,
        )
        raise HTTPException(502, f"踢出成员失败：{exc}") from exc
    finally:
        # A token refresh can happen before a failed DELETE. Persist that
        # credential update without committing the later membership changes.
        try:
            session.add(owner)
            session.commit()
        except Exception:
            session.rollback()

    accounts = _chatgpt_accounts(session)
    if member_email:
        local = _pool_email_map(accounts).get(member_email.casefold())
        if local is not None and local.id != owner.id:
            clear_team_membership_from_account(
                local,
                workspace_id,
                session=session,
            )

    try:
        refresh_team_workspace_snapshot(
            owner,
            workspace=workspace,
            proxy=proxy,
            session=session,
        )
    except Exception as exc:
        # The remote deletion already succeeded. Keep the local snapshot
        # truthful instead of failing the whole action on a follow-up refresh.
        logger.warning(
            "Team 成员已移除但刷新列表失败: account=%s member=%s",
            admin_account_id,
            member_user_id,
            exc_info=True,
        )
        cached = _cached_snapshot(owner)
        remaining_members = [
            item
            for item in (
                cached.get("members")
                if isinstance(cached.get("members"), list)
                else []
            )
            if isinstance(item, dict)
            and str(item.get("user_id") or "").strip() != member_user_id
        ]
        cached_invites = (
            cached.get("invites")
            if isinstance(cached.get("invites"), list)
            else []
        )
        save_team_workspace_snapshot(
            owner,
            workspace,
            remaining_members,
            cached_invites,
            warnings=[f"远端成员已移除，但刷新列表失败：{exc}"],
            session=session,
        )

    try:
        session.commit()
        session.refresh(owner)
        return _workspace_view(owner, _chatgpt_accounts(session))
    except Exception as exc:
        session.rollback()
        logger.exception(
            "Team 成员已移除但本地状态保存失败: account=%s member=%s",
            admin_account_id,
            member_user_id,
        )
        raise HTTPException(
            502,
            f"成员已从远端移除，但本地状态保存失败：{exc}",
        ) from exc


@router.post("/invites/decline")
def decline_team_invite(
    body: TeamInviteDecline,
    session: Session = Depends(get_session),
):
    from core.proxy_pool import proxy_pool
    from core.proxy_utils import normalize_proxy_url

    account = session.get(AccountModel, body.account_id)
    if account is None or account.platform != "chatgpt":
        raise HTTPException(404, "账号不存在或不是 ChatGPT 账号")
    if not team_login_sources(account):
        raise HTTPException(
            409,
            "该账号没有可用的 access_token、refresh_token 或 session_token"
            "（过期 access_token 不计）",
        )

    proxy = normalize_proxy_url(proxy_pool.get_next())
    try:
        result = decline_team_workspace_invite(
            account,
            body.workspace_id,
            body.invite_id,
            proxy=proxy,
        )
    except TeamProtocolError as exc:
        raise HTTPException(_team_error_status(exc), str(exc)) from exc
    except Exception as exc:
        logger.exception(
            "Team 邀请拒绝失败: account=%s invite=%s",
            body.account_id,
            body.invite_id,
        )
        raise HTTPException(502, f"拒绝邀请失败：{exc}") from exc
    finally:
        try:
            session.add(account)
            session.commit()
        except Exception:
            session.rollback()
    return result


@router.post("/workspaces/{admin_account_id}/leave-members")
def leave_team_members(
    admin_account_id: int,
    body: TeamMembersLeave,
    session: Session = Depends(get_session),
):
    """Clear the local Team binding for the selected pool accounts."""

    owner = session.get(AccountModel, admin_account_id)
    if owner is None or owner.platform != "chatgpt":
        raise HTTPException(404, "Team 主号不存在或不是 ChatGPT 账号")
    workspace_id = _owner_workspace_id(owner)
    if not workspace_id:
        raise HTTPException(404, "该主号还没有可用的 Team 工作区")

    items: list[dict[str, Any]] = []
    for account_id in dict.fromkeys(int(value) for value in body.account_ids):
        account = session.get(AccountModel, account_id)
        if account is None or account.platform != "chatgpt":
            continue
        cleared = bool(
            clear_team_membership_from_account(account, workspace_id)["cleared"]
        )
        session.add(account)
        items.append(
            {
                "account_id": account.id,
                "email": _account_email(account),
                "cleared": cleared,
            }
        )
    session.commit()
    return {
        "workspace_id": workspace_id,
        "items": items,
        "total": len(items),
        "cleared": sum(1 for item in items if item["cleared"]),
    }


@router.post("/workspaces/{admin_account_id}/delete")
def delete_team_workspace(
    admin_account_id: int,
    session: Session = Depends(get_session),
):
    """Delete a workspace from local state and clear every bound account."""

    owner = session.get(AccountModel, admin_account_id)
    if owner is None or owner.platform != "chatgpt":
        raise HTTPException(404, "Team 主号不存在或不是 ChatGPT 账号")
    workspace_id = _owner_workspace_id(owner)
    if not workspace_id:
        raise HTTPException(404, "该主号还没有可用的 Team 工作区")

    accounts = _chatgpt_accounts(session)
    snapshot = _cached_snapshot(owner)
    member_emails = {
        str(member.get("email") or "").strip().casefold()
        for member in (snapshot.get("members") or [])
        if isinstance(member, dict)
    } - {""}
    targets = _workspace_bound_accounts(
        accounts,
        workspace_id,
        exclude_id=owner.id,
        member_emails=member_emails,
    )

    cleared = 0
    items: list[dict[str, Any]] = []
    for account in [*targets, owner]:
        account_cleared = bool(
            clear_team_membership_from_account(account, workspace_id)["cleared"]
        )
        if account_cleared:
            cleared += 1
        session.add(account)
        items.append(
            {
                "account_id": account.id,
                "email": _account_email(account),
                "cleared": account_cleared,
            }
        )
    session.commit()
    return {
        "workspace_id": workspace_id,
        "deleted": True,
        "items": items,
        "total": len(items),
        "cleared": cleared,
    }
