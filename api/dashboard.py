"""Aggregated, read-only dashboard summary."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends
from sqlmodel import Session, func, select

from api.tasks import _list_persisted_tasks
from api.team import build_workspace_overview
from core.db import AccountModel, TaskRunModel, get_session
from services.chatgpt_account_state import (
    CLEANUP_STATUS_RECOVERABLE,
    CLEANUP_STATUS_REVIEW,
    CLEANUP_STATUS_UNKNOWN,
    CLEANUP_DELETABLE_STATUSES,
    NORMAL_ACCOUNT_STATUSES,
    account_cleanup_recommendation,
    account_plus_status,
    account_quality_status,
    account_rt_ready,
    account_rt_recovery_pending,
    account_sms_verified,
    account_two_factor_state,
)

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

SHANGHAI_TZ = timezone(timedelta(hours=8))
ABNORMAL_ACCOUNT_STATUSES = frozenset({"expired", "invalid", "deleted", "banned"})
ACTIVE_TASK_STATUSES = frozenset({"pending", "running"})
QUALITY_KEYS = ("normal", "degraded", "rate_limited", "both", "unmarked")
TWO_FACTOR_KEYS = ("bound", "pending", "unbound")


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _account_summary(accounts: list[AccountModel]) -> dict[str, Any]:
    now_local = datetime.now(SHANGHAI_TZ)
    today_start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start_local = today_start_local - timedelta(days=6)
    today_start_utc = today_start_local.astimezone(timezone.utc)
    week_start_utc = week_start_local.astimezone(timezone.utc)

    by_platform: Counter[str] = Counter()
    by_status: Counter[str] = Counter()
    quality = Counter({key: 0 for key in QUALITY_KEYS})
    two_factor = {key: 0 for key in TWO_FACTOR_KEYS}
    plus_status: Counter[str] = Counter()
    cleanup = {"deletable": 0, "recoverable": 0, "review": 0, "unknown": 0}
    cleanup_by_state: Counter[str] = Counter()

    chatgpt_total = 0
    today_new = 0
    last_7d_new = 0
    healthy = 0
    expired_or_invalid = 0
    rt_ready = 0
    rt_recovery_pending = 0
    sms_verified = 0
    sms_unverified = 0

    for account in accounts:
        platform = str(account.platform or "unknown").strip().lower() or "unknown"
        status = str(account.status or "unknown").strip().lower() or "unknown"
        by_platform[platform] += 1
        by_status[status] += 1

        if status in NORMAL_ACCOUNT_STATUSES:
            healthy += 1
        if status in ABNORMAL_ACCOUNT_STATUSES:
            expired_or_invalid += 1

        if account.created_at is not None:
            created_at = _as_utc(account.created_at)
            if created_at >= today_start_utc:
                today_new += 1
            if created_at >= week_start_utc:
                last_7d_new += 1

        if platform != "chatgpt":
            continue

        chatgpt_total += 1
        if account_rt_ready(account):
            rt_ready += 1
        if account_rt_recovery_pending(account):
            rt_recovery_pending += 1
        if account_sms_verified(account):
            sms_verified += 1
        else:
            sms_unverified += 1

        factor_state = account_two_factor_state(account)
        if factor_state in two_factor:
            two_factor[factor_state] += 1

        quality_state = account_quality_status(account)
        quality[quality_state if quality_state in QUALITY_KEYS else "unmarked"] += 1

        plus_status[account_plus_status(account) or "unchecked"] += 1

        cleanup_state, _ = account_cleanup_recommendation(account)
        cleanup_by_state[cleanup_state] += 1
        if cleanup_state in CLEANUP_DELETABLE_STATUSES:
            cleanup["deletable"] += 1
        elif cleanup_state == CLEANUP_STATUS_RECOVERABLE:
            cleanup["recoverable"] += 1
        elif cleanup_state == CLEANUP_STATUS_REVIEW:
            cleanup["review"] += 1
        else:
            cleanup["unknown"] += 1

    return {
        "total": len(accounts),
        "chatgpt_total": chatgpt_total,
        "healthy": healthy,
        "expired_or_invalid": expired_or_invalid,
        "today_new": today_new,
        "last_7d_new": last_7d_new,
        "rt_ready": rt_ready,
        "rt_recovery_pending": rt_recovery_pending,
        "sms_verified": sms_verified,
        "sms_unverified": sms_unverified,
        "two_factor": two_factor,
        "quality": dict(quality),
        "plus_status": dict(sorted(plus_status.items())),
        "cleanup": {**cleanup, "by_state": dict(sorted(cleanup_by_state.items()))},
        "by_platform": dict(sorted(by_platform.items())),
        "by_status": dict(sorted(by_status.items())),
    }


def _team_summary(accounts: list[AccountModel]) -> dict[str, Any]:
    chatgpt_accounts = [
        account
        for account in accounts
        if str(account.platform or "").strip().lower() == "chatgpt"
    ]
    overview = build_workspace_overview(chatgpt_accounts, include_candidates=False)
    workspaces = overview.get("workspaces") or []
    known_capacity = [
        workspace
        for workspace in workspaces
        if (workspace.get("capacity") or {}).get("status") == "known"
    ]
    unknown_capacity_count = len(workspaces) - len(known_capacity)

    def known_total(field: str) -> int | None:
        if not known_capacity:
            return None
        values = [(workspace.get("capacity") or {}).get(field) for workspace in known_capacity]
        if any(not isinstance(value, int) or value < 0 for value in values):
            return None
        return sum(values)

    pending_invites = sum(int(workspace.get("pending_count") or 0) for workspace in workspaces)
    pending_reservations = sum(
        int((workspace.get("capacity") or {}).get("pending_seat_reservations") or 0)
        for workspace in known_capacity
    )
    synced_count = sum(
        1
        for workspace in workspaces
        if str(workspace.get("checked_at") or "").strip() or workspace.get("has_cache")
    )
    full_count = sum(
        1
        for workspace in known_capacity
        if (workspace.get("capacity") or {}).get("is_full") is True
    )
    member_count = sum(int(workspace.get("member_count") or 0) for workspace in workspaces)

    workspace_items = []
    for workspace in workspaces[:6]:
        capacity = workspace.get("capacity") or {}
        workspace_items.append(
            {
                "workspace_id": workspace.get("workspace_id") or "",
                "workspace_name": workspace.get("workspace_name") or "",
                "plan": workspace.get("plan") or "",
                "plan_type": workspace.get("plan_type") or "",
                "owner_email": workspace.get("owner_email") or "",
                "member_count": int(workspace.get("member_count") or 0),
                "pending_count": int(workspace.get("pending_count") or 0),
                "checked_at": workspace.get("checked_at") or "",
                "capacity": {
                    "status": capacity.get("status") or "unavailable",
                    "total_seats": capacity.get("total_seats"),
                    "used_seats": capacity.get("used_seats"),
                    "available_seats": capacity.get("available_seats"),
                    "invitable_seats": capacity.get("invitable_seats"),
                    "pending_invites": int(capacity.get("pending_invites") or 0),
                    "is_full": capacity.get("is_full"),
                },
            }
        )

    return {
        "workspace_count": len(workspaces),
        "synced_workspace_count": synced_count,
        "unsynced_workspace_count": max(0, len(workspaces) - synced_count),
        "unknown_capacity_workspace_count": unknown_capacity_count,
        "full_workspace_count": full_count,
        "member_count": member_count,
        "pending_invites": pending_invites,
        "pending_seat_reservations": pending_reservations,
        "total_seats": known_total("total_seats"),
        "used_seats": known_total("used_seats"),
        "available_seats": known_total("available_seats"),
        "invitable_seats": known_total("invitable_seats"),
        "workspaces": workspace_items,
    }


def _public_task(task: dict[str, Any]) -> dict[str, Any]:
    meta = task.get("meta") if isinstance(task.get("meta"), dict) else {}
    return {
        "id": task.get("id") or "",
        "platform": task.get("platform") or "",
        "source": task.get("source") or "",
        "kind": meta.get("kind") or "",
        "status": task.get("status") or "",
        "total": task.get("total"),
        "progress": task.get("progress") or "",
        "success": task.get("success"),
        "registered": task.get("registered"),
        "skipped": task.get("skipped"),
        "error_count": task.get("error_count"),
        "created_at": task.get("created_at"),
        "updated_at": task.get("updated_at"),
    }


def _task_summary(session: Session) -> dict[str, Any]:
    now_local = datetime.now(SHANGHAI_TZ)
    today_start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    window_start_local = today_start_local - timedelta(days=6)
    window_start_utc = window_start_local.astimezone(timezone.utc)
    day_keys = [
        (today_start_local - timedelta(days=offset)).date().isoformat()
        for offset in range(6, -1, -1)
    ]
    daily = {
        key: {
            "date": key,
            "task_count": 0,
            "success": 0,
            "skipped": 0,
            "errors": 0,
            "registered": 0,
        }
        for key in day_keys
    }
    status_counts: Counter[str] = Counter()

    rows = session.exec(
        select(
            TaskRunModel.created_at,
            TaskRunModel.status,
            TaskRunModel.success,
            TaskRunModel.skipped,
            TaskRunModel.error_count,
            TaskRunModel.registered,
        ).where(TaskRunModel.created_at >= window_start_utc)
    ).all()
    for created_at, status, success, skipped, error_count, registered in rows:
        day_key = _as_utc(created_at).astimezone(SHANGHAI_TZ).date().isoformat()
        bucket = daily.get(day_key)
        if bucket is None:
            continue
        bucket["task_count"] += 1
        bucket["success"] += int(success or 0)
        bucket["skipped"] += int(skipped or 0)
        bucket["errors"] += int(error_count or 0)
        bucket["registered"] += int(registered or 0)
        status_counts[str(status or "unknown")] += 1

    daily_items = list(daily.values())
    success_7d = sum(item["success"] for item in daily_items)
    skipped_7d = sum(item["skipped"] for item in daily_items)
    errors_7d = sum(item["errors"] for item in daily_items)
    processed_7d = success_7d + skipped_7d + errors_7d

    active_count = int(
        session.exec(
            select(func.count())
            .select_from(TaskRunModel)
            .where(TaskRunModel.status.in_(ACTIVE_TASK_STATUSES))
        ).one()
    )
    recent_all = _list_persisted_tasks(limit=60)
    recent_items = sorted(
        recent_all,
        key=lambda item: float(item.get("created_at") or 0),
        reverse=True,
    )[:6]
    active_items = [
        item for item in recent_all if item.get("status") in ACTIVE_TASK_STATUSES
    ][:5]
    recent_failures = [
        item
        for item in recent_all
        if item.get("status") == "failed" or int(item.get("error_count") or 0) > 0
    ][:5]

    return {
        "active_count": active_count,
        "task_count_7d": sum(item["task_count"] for item in daily_items),
        "success_7d": success_7d,
        "skipped_7d": skipped_7d,
        "errors_7d": errors_7d,
        "registered_7d": sum(item["registered"] for item in daily_items),
        "processed_7d": processed_7d,
        "success_rate_7d": (
            round(success_7d / processed_7d * 100, 1) if processed_7d > 0 else None
        ),
        "daily_7d": daily_items,
        "by_status_7d": dict(sorted(status_counts.items())),
        "active_items": [_public_task(item) for item in active_items],
        "recent_items": [_public_task(item) for item in recent_items],
        "recent_failures": [_public_task(item) for item in recent_failures],
    }


@router.get("/overview")
def get_dashboard_overview(session: Session = Depends(get_session)):
    accounts = list(session.exec(select(AccountModel)).all())
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "timezone": "Asia/Shanghai",
        "accounts": _account_summary(accounts),
        "team": _team_summary(accounts),
        "tasks": _task_summary(session),
    }
