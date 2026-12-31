from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlmodel import Session, select
from typing import Any, Callable, Optional
from copy import deepcopy
from datetime import datetime, timezone
from core.db import TaskLog, TaskRunModel, TaskRunLogModel, engine, retry_sqlite_locked
from core.proxy_utils import redact_log_values, redact_proxy_url as _mask_proxy_url, redact_url_credentials
from sqlalchemy import func, case, delete, update
from collections import deque
from contextlib import ExitStack
import os
import re
from core.resource_limits import account_slot, bounded_as_completed, task_worker_count
from core.task_runtime import (
    AttemptOutcome,
    AttemptResult,
    FatalPoolRegisterError,
    NonRetryableRegisterError,
    RegisterTaskStore,
    SkipCurrentAttemptRequested,
    StopTaskRequested,
)
import time, json, asyncio, threading, logging

router = APIRouter(prefix="/tasks", tags=["tasks"])
logger = logging.getLogger(__name__)
# 接码补库与用户任务共用入队锁，避免检查空闲与创建任务之间的竞态。
chatgpt_enqueue_lock = threading.RLock()
_task_admission_closed = False


def ensure_no_sms_stock_task() -> None:
    if _task_store.has_active(platform="chatgpt", source="sms_stock"):
        raise HTTPException(409, "接码自动补库正在运行，请先停止补库任务")
    if _task_store.has_active(platform="chatgpt", source="chatgpt_web_pool"):
        raise HTTPException(409, "Web 号池巡检补号正在运行，请先停止该任务")

MAX_FINISHED_TASKS = 20
CLEANUP_THRESHOLD = 40
# LuckMail 的项目编码与本项目平台标识不完全一致，需要显式映射。
LUCKMAIL_PROJECT_CODES = {"chatgpt": "openai"}
_task_store = RegisterTaskStore(
    max_finished_tasks=MAX_FINISHED_TASKS,
    cleanup_threshold=CLEANUP_THRESHOLD,
)


MAX_REGISTER_RETRY_TIMES = 10
DEFAULT_REGISTER_RETRY_TIMES = 1
# 「重开也是同样结局」的失败最多连着出现几轮就收手。
#
# 手机注册里这类失败（账号已建好、接码平台一条短信都没收到）以前是一票否决：
# 第一轮撞上就把用户填的重试轮数整个作废，看上去就是「我写了没反应」。可一轮
# 只用了一个号，凭它断定整个号源都被静默拦码证据太薄 —— 再开一轮确认一下，
# 连着两轮同样结局才是真的号源问题，那时候继续只会多几个孤号。
MAX_DEAD_END_ROUNDS = 2


def normalize_register_retry_times(value) -> int:
    """空值按默认算，越界夹回去 —— 这个数字来自表单和配置项，什么都可能填。"""
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_REGISTER_RETRY_TIMES
    return max(0, min(parsed, MAX_REGISTER_RETRY_TIMES))


class RegisterTaskRequest(BaseModel):
    platform: str
    email: Optional[str] = None
    password: Optional[str] = None
    count: int = Field(default=1, ge=1, le=1000)
    concurrency: int = Field(default=1, ge=1, le=20)
    # 整条注册流程失败后再开几轮（每轮都是全新的邮箱/号码/会话）。
    # 0 = 不重试；一次网络抖动、一个二手号就判 FAIL 太浪费。
    register_retry_times: int = DEFAULT_REGISTER_RETRY_TIMES
    register_delay_seconds: float = Field(default=0, ge=0, le=3600, allow_inf_nan=False)
    proxy: Optional[str] = None
    executor_type: str = "protocol"
    captcha_solver: str = "yescaptcha"
    extra: dict = Field(default_factory=dict)


class TaskLogBatchDeleteRequest(BaseModel):
    ids: list[int]


class BackfillRtTaskRequest(BaseModel):
    """批量补 RT 的任务参数。

    默认串行 + 每个号之间隔几秒：补 RT 会对同一批号连续打 OpenAI 的授权链，
    并发拉满等于主动送风控素材，宁可慢点。
    """

    account_ids: list[int] = Field(default_factory=list)
    all_filtered: bool = False
    email: str = ""
    status: str = ""
    plus_status: str = ""
    sms_verified: str = ""
    two_factor_status: str = ""
    quality_status: str = ""
    cleanup_status: str = ""
    only_missing_rt: bool = True
    allow_login: bool = True
    concurrency: int = Field(default=1, ge=1, le=20)
    delay_seconds: float = Field(default=5, ge=0, le=3600, allow_inf_nan=False)
    proxy: Optional[str] = None


class Bind2faTaskRequest(BaseModel):
    """批量绑 2FA 的任务参数。

    和补 RT 一样默认串行 + 间隔几秒：绑定链要连着打 OpenAI 的登录/enroll 接口，
    并发拉满只会更快撞上风控。
    """

    account_ids: list[int] = Field(default_factory=list)
    all_filtered: bool = False
    email: str = ""
    status: str = ""
    plus_status: str = ""
    sms_verified: str = ""
    two_factor_status: str = ""
    quality_status: str = ""
    cleanup_status: str = ""
    only_missing_2fa: bool = True
    replace_existing: bool = False
    allow_login: bool = True
    concurrency: int = Field(default=1, ge=1, le=20)
    delay_seconds: float = Field(default=5, ge=0, le=3600, allow_inf_nan=False)
    proxy: Optional[str] = None


class CcfpCheckTaskRequest(BaseModel):
    """用 ccfingerprint 逐账号做降智检测，可选自动写质量标记。"""

    account_ids: list[int] = Field(default_factory=list)
    all_filtered: bool = False
    email: str = ""
    status: str = ""
    plus_status: str = ""
    sms_verified: str = ""
    two_factor_status: str = ""
    quality_status: str = ""
    cleanup_status: str = ""
    model: str = "gpt-5.5"
    level: str = "quick"
    concurrency: int = Field(default=1, ge=1, le=4)
    delay_seconds: float = Field(default=0, ge=0, le=3600, allow_inf_nan=False)
    proxy: Optional[str] = None
    auto_mark_questionable: bool = False


class ChatGPTLoginTaskRequest(BaseModel):
    """用邮箱 + 密码 + TOTP 登录已有 ChatGPT 账号并回填凭证。"""

    account_ids: list[int] = Field(default_factory=list)
    all_filtered: bool = False
    email: str = ""
    status: str = ""
    plus_status: str = ""
    sms_verified: str = ""
    two_factor_status: str = ""
    quality_status: str = ""
    cleanup_status: str = ""
    only_missing_login: bool = True
    concurrency: int = Field(default=1, ge=1, le=20)
    delay_seconds: float = Field(default=5, ge=0, le=3600, allow_inf_nan=False)
    proxy: Optional[str] = None


class TeamInviteTaskRequest(BaseModel):
    """Invite pool accounts or arbitrary email addresses into an active Team."""

    admin_account_id: int = Field(gt=0)
    workspace_id: str = Field(min_length=1)
    account_ids: list[int] = Field(default_factory=list, max_length=1000)
    emails: list[str] = Field(default_factory=list, max_length=1000)
    role: str = "standard-user"
    seat_type: str = "default"
    resend_emails: bool = True
    login_missing_credentials: bool = True
    force_login_members: bool = False
    accept_only: bool = False
    accept_attempts: int = Field(default=3, ge=1, le=10)
    accept_delay_seconds: float = Field(default=2, ge=0, le=60, allow_inf_nan=False)
    proxy: Optional[str] = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _json_dumps(value, fallback):
    try:
        return json.dumps(redact_log_values(value), ensure_ascii=False)
    except Exception:
        return json.dumps(fallback, ensure_ascii=False)


def _json_loads(raw: str, fallback):
    try:
        return json.loads(raw or "")
    except (TypeError, ValueError):
        return fallback


def _to_epoch_seconds(value) -> float:
    if isinstance(value, datetime):
        return value.timestamp()
    try:
        return float(value or 0)
    except Exception:
        return 0.0


def _to_datetime(value) -> datetime:
    try:
        ts = float(value or 0)
        if ts > 1_000_000_000_000:
            ts /= 1000
        if ts <= 0:
            return _utcnow()
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except Exception:
        return _utcnow()


def _normalize_snapshot(snapshot: dict) -> dict:
    return {
        "id": str(snapshot.get("id") or ""),
        "status": str(snapshot.get("status") or "pending"),
        "platform": str(snapshot.get("platform") or ""),
        "source": str(snapshot.get("source") or "manual"),
        "meta": snapshot.get("meta") if isinstance(snapshot.get("meta"), dict) else {},
        "total": int(snapshot.get("total") or 0),
        "progress": str(snapshot.get("progress") or "0/0"),
        "logs": snapshot.get("logs") if isinstance(snapshot.get("logs"), list) else [],
        "log_count": int(snapshot.get("log_count") or len(snapshot.get("logs") or [])),
        "log_offset": int(snapshot.get("log_offset") or 0),
        "error_count": int(snapshot.get("error_count") or len(snapshot.get("errors") or [])),
        "success": int(snapshot.get("success") or 0),
        "registered": int(snapshot.get("registered") or 0),
        "skipped": int(snapshot.get("skipped") or 0),
        "errors": snapshot.get("errors") if isinstance(snapshot.get("errors"), list) else [],
        "control": snapshot.get("control") if isinstance(snapshot.get("control"), dict) else {},
        "cashier_urls": snapshot.get("cashier_urls") if isinstance(snapshot.get("cashier_urls"), list) else [],
        "error": str(snapshot.get("error") or ""),
        "created_at": _to_epoch_seconds(snapshot.get("created_at")),
        "updated_at": _to_epoch_seconds(snapshot.get("updated_at")),
    }


def _task_run_to_snapshot(row: TaskRunModel) -> dict:
    return _normalize_snapshot(
        {
            "id": row.id,
            "status": row.status,
            "platform": row.platform,
            "source": row.source,
            "meta": redact_log_values(_json_loads(row.meta_json, {})),
            "total": row.total,
            "progress": row.progress,
            "logs": redact_log_values(_json_loads(row.logs_json, [])) if row.logs_version == 0 else [],
            "log_count": row.log_count,
            "error_count": row.error_count,
            "success": row.success,
            "registered": row.registered,
            "skipped": row.skipped,
            "errors": redact_log_values(_json_loads(row.errors_json, [])),
            "control": _json_loads(row.control_json, {}),
            "cashier_urls": _json_loads(row.cashier_urls_json, []),
            "error": redact_url_credentials(row.error),
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
    )


def _upsert_task_run(snapshot: dict) -> None:
    normalized = _normalize_snapshot(snapshot)
    if not normalized["id"]:
        return
    with Session(engine) as s:
        row = s.get(TaskRunModel, normalized["id"])
        if row is None:
            row = TaskRunModel(
                id=normalized["id"],
                platform=normalized["platform"],
                source=normalized["source"],
                status=normalized["status"],
                total=normalized["total"],
                progress=normalized["progress"],
                success=normalized["success"],
                registered=normalized["registered"],
                skipped=normalized["skipped"],
                error=normalized["error"],
                meta_json=_json_dumps(normalized["meta"], {}),
                logs_json="[]",
                logs_version=1,
                log_count=normalized["log_count"],
                error_count=normalized["error_count"],
                errors_json=_json_dumps(normalized["errors"], []),
                cashier_urls_json=_json_dumps(normalized["cashier_urls"], []),
                control_json=_json_dumps(normalized["control"], {}),
                created_at=_to_datetime(normalized["created_at"]),
                updated_at=_to_datetime(normalized["updated_at"]),
            )
            s.add(row)
        else:
            row.platform = normalized["platform"]
            row.source = normalized["source"]
            row.status = normalized["status"]
            row.total = normalized["total"]
            row.progress = normalized["progress"]
            row.success = normalized["success"]
            row.registered = normalized["registered"]
            row.skipped = normalized["skipped"]
            row.error = normalized["error"]
            row.meta_json = _json_dumps(normalized["meta"], {})
            # Preserve legacy JSON unchanged; new logs append to a separate table.
            row.log_count = max(row.log_count, normalized["log_count"])
            row.error_count = normalized["error_count"]
            row.errors_json = _json_dumps(normalized["errors"], [])
            row.cashier_urls_json = _json_dumps(normalized["cashier_urls"], [])
            row.control_json = _json_dumps(normalized["control"], {})
            if row.created_at is None:
                row.created_at = _to_datetime(normalized["created_at"])
            row.updated_at = _to_datetime(normalized["updated_at"])
            s.add(row)
        s.commit()


# One bounded append buffer, never a thread per log line. In tests/CLI mode
# (writer not started) writes remain synchronous and deterministic.
_log_io_lock = threading.RLock()
_log_write_lock = threading.RLock()
_pending_log_lines: deque = deque()
_dirty_task_ids: set[str] = set()
_log_pending_bytes = 0
_MAX_PENDING_LINES = 256
_MAX_PENDING_BYTES = 1048576
_log_writer_stop = threading.Event()
_log_writer_thread: threading.Thread | None = None
_log_writer_running = False


def _flush_task_logs() -> None:
    """Serialize commits while readers can still see the pending prefix until it is durable."""
    global _log_pending_bytes
    with _log_write_lock:
        with _log_io_lock:
            if not _pending_log_lines:
                return
            batch = tuple(_pending_log_lines)
            batch_bytes = _log_pending_bytes
        with Session(engine) as session:
            counts: dict[str, int] = {}
            for task_id, sequence, entry in batch:
                session.add(TaskRunLogModel(task_id=task_id, sequence=sequence, line=entry))
                counts[task_id] = max(counts.get(task_id, 0), sequence + 1)
            # Advance durable cursors in the same transaction as the new lines.
            for task_id, count in counts.items():
                session.execute(update(TaskRunModel).where(
                    TaskRunModel.id == task_id, TaskRunModel.log_count < count
                ).values(log_count=count))
            session.commit()
        with _log_io_lock:
            for _ in batch:
                _pending_log_lines.popleft()
            _log_pending_bytes -= batch_bytes


def _persist_task_snapshot(task_id: str) -> None:
    with _log_write_lock:
        with _log_io_lock:
            if not _task_store.exists(task_id):
                _dirty_task_ids.discard(task_id)
                return
            snapshot = _task_store.snapshot(task_id, include_logs=False)
        # Flush append records first. A persisted cursor never claims log lines
        # that are still only in memory; final states are durable before return.
        _flush_task_logs()
        _upsert_task_run(snapshot)
        with _log_io_lock:
            if _task_store.exists(task_id) and _task_store.snapshot(task_id, include_logs=False) == snapshot:
                _dirty_task_ids.discard(task_id)


def _persist_batch_progress(task_id: str) -> None:
    with _log_io_lock:
        _dirty_task_ids.add(task_id)
    try:
        retry_sqlite_locked(_persist_task_snapshot, task_id)
    except Exception as exc:
        _log(task_id, f"[WARN] 任务进度暂未写入，已保留快照等待重试（{type(exc).__name__}）")


def cleanup_finished_tasks() -> None:
    with _log_io_lock:
        _task_store.cleanup(keep=_dirty_task_ids)


def flush_task_persistence() -> None:
    _flush_task_logs()
    with _log_io_lock:
        dirty = list(_dirty_task_ids)
    for task_id in dirty:
        _persist_task_snapshot(task_id)


def start_task_persistence() -> None:
    global _log_writer_thread, _log_writer_running, _task_admission_closed
    _task_admission_closed = False
    if _log_writer_running:
        return
    _log_writer_running = True
    _log_writer_stop.clear()
    def worker():
        while not _log_writer_stop.wait(1.0):
            try:
                flush_task_persistence()
            except Exception as exc:
                logger.warning("[WARN] 任务日志批量写入失败，将保留缓冲并重试（%s）", type(exc).__name__)
    _log_writer_thread = threading.Thread(target=worker, name="task-log-writer", daemon=True)
    _log_writer_thread.start()


def stop_task_persistence() -> None:
    global _log_writer_running, _log_writer_thread
    _log_writer_running = False
    _log_writer_stop.set()
    if _log_writer_thread is not None:
        _log_writer_thread.join(timeout=10)
    flush_task_persistence()
    _log_writer_thread = None


def stop_task_producers(timeout: float = 90.0) -> bool:
    """Close admission and let accepted workers preserve credentials before exit."""
    global _task_admission_closed
    with chatgpt_enqueue_lock:
        _task_admission_closed = True
        for item in _task_store.list_snapshots():
            if item["status"] in {"pending", "running"}:
                _task_store.request_stop(item["id"])
    deadline = time.monotonic() + timeout
    while _task_store.has_active():
        if time.monotonic() >= deadline:
            logger.error("任务停止超时；尚有网络请求未退出，保持关键写入通道可用")
            return False
        _log_writer_stop.wait(0.1)
    return True


def _get_persisted_task(task_id: str) -> Optional[dict]:
    with Session(engine) as s:
        row = s.get(TaskRunModel, task_id)
        if row is None:
            return None
        snapshot = _task_run_to_snapshot(row)
        if row.logs_version:
            logs = s.exec(select(TaskRunLogModel.sequence, TaskRunLogModel.line)
                          .where(TaskRunLogModel.task_id == task_id)
                          .order_by(TaskRunLogModel.sequence.desc()).limit(2000)).all()
            logs.reverse()
            snapshot["logs"] = [redact_url_credentials(entry[1]) for entry in logs]
            snapshot["log_offset"] = logs[0][0] if logs else row.log_count
            snapshot["log_count"] = max(row.log_count, logs[-1][0] + 1 if logs else 0)
        snapshot["next_since"] = snapshot["log_offset"] + len(snapshot["logs"])
        return snapshot


def _task_summary_query(*, source: str | None = None, status: str | None = None):
    fields = (TaskRunModel.id, TaskRunModel.platform, TaskRunModel.source, TaskRunModel.status,
              TaskRunModel.total, TaskRunModel.progress, TaskRunModel.success, TaskRunModel.registered,
              TaskRunModel.skipped, TaskRunModel.error, TaskRunModel.meta_json,
              TaskRunModel.control_json, TaskRunModel.log_count, TaskRunModel.error_count,
              TaskRunModel.created_at, TaskRunModel.updated_at)
    query = select(*fields)
    if source:
        query = query.where(TaskRunModel.source == source)
    if status == "active":
        query = query.where(TaskRunModel.status.in_(["running", "pending"]))
    elif status == "finished":
        query = query.where(TaskRunModel.status.in_(["done", "failed", "stopped"]))
    elif status:
        query = query.where(TaskRunModel.status == status)
    return query


def _list_persisted_tasks(*, source: str | None = None, status: str | None = None,
                          limit: int = 100, offset: int = 0) -> list[dict]:
    # SQL projects summaries only; historical log/error bodies never enter RAM.
    query = _task_summary_query(source=source, status=status)
    order = case((TaskRunModel.status == "running", 0), (TaskRunModel.status == "pending", 1), else_=2)
    with Session(engine) as session:
        rows = session.exec(query.order_by(order, TaskRunModel.created_at.desc(), TaskRunModel.id.desc())
                            .offset(max(0, offset)).limit(max(1, min(500, limit)))).all()
    snapshots = []
    for row in rows:
        data = dict(row._mapping)
        data["meta"] = redact_log_values(_json_loads(data.pop("meta_json"), {}))
        data["control"] = _json_loads(data.pop("control_json"), {})
        data["logs"] = []
        data["errors"] = []
        data["error"] = redact_url_credentials(data["error"])
        data["created_at"] = _to_epoch_seconds(data["created_at"])
        data["updated_at"] = _to_epoch_seconds(data["updated_at"])
        if _task_store.exists(data["id"]):
            live = _task_store.snapshot(data["id"], include_logs=False)
            live["meta"] = redact_log_values(live["meta"])
            live["error_count"] = max(int(live.get("error_count") or 0), len(live.get("errors") or []))
            live["errors"] = []
            data.update(live)
        snapshots.append(data)
    return snapshots


def _count_task_summaries(*, source=None, status=None) -> int:
    with Session(engine) as session:
        return int(session.exec(select(func.count()).select_from(
            _task_summary_query(source=source, status=status).subquery())).one())


def _finalize_orphan_tasks() -> None:
    with Session(engine) as s:
        rows = s.exec(
            select(TaskRunModel).where(TaskRunModel.status.in_(["pending", "running"]))
        ).all()
        if not rows:
            return
        changed = False
        for row in rows:
            if _task_store.exists(row.id):
                continue
            row.status = "stopped"
            row.error = row.error or "任务因服务重启中断"
            tip = "[SYSTEM] 任务因服务重启中断，已自动标记为已停止"
            ts = datetime.now().strftime("%H:%M:%S")
            if row.logs_version:
                last = s.exec(select(func.max(TaskRunLogModel.sequence)).where(TaskRunLogModel.task_id == row.id)).one()
                sequence = max(row.log_count, int(last) + 1 if last is not None else 0)
                s.add(TaskRunLogModel(task_id=row.id, sequence=sequence, line=f"[{ts}] {tip}"))
                row.log_count = sequence + 1
            else:
                logs = _json_loads(row.logs_json, [])
                if not any(tip in line for line in logs):
                    logs.append(f"[{ts}] {tip}")
                row.logs_json = _json_dumps(logs, [])
                row.log_count = len(logs)
            row.updated_at = _utcnow()
            s.add(row)
            changed = True
        if changed:
            s.commit()


def _ensure_task_exists(task_id: str) -> None:
    if _task_store.exists(task_id):
        return
    with Session(engine) as session:
        found = session.exec(select(TaskRunModel.id).where(TaskRunModel.id == task_id)).first()
    if found is None:
        raise HTTPException(404, "任务不存在")


def _ensure_task_mutable(task_id: str) -> None:
    _ensure_task_exists(task_id)
    if _task_store.exists(task_id):
        snapshot = _task_store.snapshot(task_id)
    else:
        snapshot = _get_persisted_task(task_id) or {}
    if snapshot.get("status") in {"done", "failed", "stopped"}:
        raise HTTPException(409, "任务已结束，无法再执行控制操作")


def _get_task_snapshot(task_id: str) -> dict:
    # GET is strictly read-only: live state comes from memory, not a forced save.
    if _task_store.exists(task_id):
        snapshot = _normalize_snapshot(_task_store.snapshot(task_id))
        snapshot["meta"] = redact_log_values(snapshot["meta"])
        snapshot["next_since"] = snapshot["log_offset"] + len(snapshot["logs"])
        return snapshot
    snapshot = _get_persisted_task(task_id)
    if snapshot is None:
        raise HTTPException(404, "任务不存在")
    return snapshot


def _prepare_register_request(req: RegisterTaskRequest) -> RegisterTaskRequest:
    from core.config_store import config_store
    from core.registry import is_platform_enabled

    req_data = req.model_dump()
    req_data["extra"] = deepcopy(req_data.get("extra") or {})
    prepared = RegisterTaskRequest(**req_data)
    prepared.platform = str(prepared.platform or "").strip().lower()

    if not is_platform_enabled(prepared.platform):
        raise HTTPException(400, f"{prepared.platform} 平台已下线，不再支持注册")

    mail_provider = prepared.extra.get("mail_provider") or config_store.get(
        "mail_provider", ""
    )
    if mail_provider == "luckmail":
        prepared.extra["luckmail_project_code"] = LUCKMAIL_PROJECT_CODES.get(
            prepared.platform, prepared.platform
        )

    return prepared


def ensure_task_capacity() -> None:
    if _task_admission_closed:
        raise HTTPException(503, "服务正在维护退出，暂不接受新任务")
    try:
        maximum = max(1, min(32, int(os.getenv("APP_MAX_ACTIVE_TASKS", "4"))))
    except ValueError:
        maximum = 4
    active = sum(item["status"] in {"pending", "running"} and not item.get("meta", {}).get("parent_task_id")
                 for item in _task_store.list_snapshots())
    if active >= maximum:
        raise HTTPException(429, "后台任务队列已满，请等待现有任务完成；不会丢弃已接收任务")


def _create_task_record(
    task_id: str, req: RegisterTaskRequest, source: str, meta: dict | None = None
):
    if not (meta or {}).get("parent_task_id"):
        ensure_task_capacity()
    _task_store.create(
        task_id,
        platform=req.platform,
        total=req.count,
        source=source,
        meta=meta,
    )
    _persist_new_task(task_id)


def _persist_new_task(task_id: str) -> None:
    try:
        retry_sqlite_locked(_persist_task_snapshot, task_id)
    except Exception:
        _task_store.finish(task_id, status="failed", success=0, skipped=0, errors=["初始任务持久化失败，未启动任务"])
        with _log_io_lock:
            _dirty_task_ids.add(task_id)
        raise


def enqueue_register_task(
    req: RegisterTaskRequest,
    *,
    background_tasks: BackgroundTasks | None = None,
    source: str = "manual",
    meta: dict | None = None,
) -> str:
    prepared = _prepare_register_request(req)
    with chatgpt_enqueue_lock:
        if prepared.platform == "chatgpt":
            ensure_no_sms_stock_task()
        task_id = f"task_{int(time.time() * 1000)}"
        _create_task_record(task_id, prepared, source, meta)
    if background_tasks is None:
        thread = threading.Thread(
            target=_run_register, args=(task_id, prepared), daemon=True
        )
        thread.start()
    else:
        background_tasks.add_task(_run_register, task_id, prepared)
    return task_id


def has_active_register_task(
    *, platform: str | None = None, source: str | None = None
) -> bool:
    return _task_store.has_active(platform=platform, source=source)


def _log_buffer_full() -> bool:
    return len(_pending_log_lines) >= _MAX_PENDING_LINES or _log_pending_bytes >= _MAX_PENDING_BYTES


def _log(task_id: str, msg: str):
    """Append once; periodic bounded batches replace whole-history JSON rewrites."""
    global _log_pending_bytes
    entry = f"[{time.strftime('%H:%M:%S')}] {redact_url_credentials(msg)}"
    summary = str(msg).lstrip().startswith(("[OK]", "[FAIL]", "[WARN]", "[STOP]", "[SKIP]", "[ERROR]", "致命错误"))
    while True:
        with _log_io_lock:
            if not _log_buffer_full():
                parent_id = _task_store.parent_task_id(task_id, summary=summary)
                targets = [task_id, parent_id] if parent_id and parent_id != task_id else [task_id]
                for target in targets:
                    sequence = _task_store.append_log(target, entry)
                    if sequence is not None:
                        _pending_log_lines.append((target, sequence, entry))
                        _log_pending_bytes += len(entry.encode("utf-8"))
                        _dirty_task_ids.add(target)
                flush = not _log_writer_running or _log_buffer_full()
                break
        try:
            retry_sqlite_locked(_flush_task_logs)
        except Exception as exc:
            logger.warning("[WARN] 日志缓冲已满，本条仅输出到控制台（%s） %s", type(exc).__name__, entry)
            return
    if flush:
        try:
            retry_sqlite_locked(flush_task_persistence)
        except Exception as exc:
            logger.warning("[WARN] 任务日志写入失败，保留缓冲等待重试（%s）", type(exc).__name__)
    print(entry)


def _save_task_log(
    platform: str, email: str, status: str, error: str = "", detail: dict = None
):
    """Write a TaskLog record to the database (fire-and-forget, non-blocking)."""
    def _write():
        with Session(engine) as s:
            log = TaskLog(
                platform=platform,
                email=email,
                status=status,
                error=redact_url_credentials(error),
                detail_json=json.dumps(redact_log_values(detail or {}), ensure_ascii=False),
            )
            s.add(log)
            s.commit()
    from services.background_jobs import submit_task_log
    if _task_admission_closed:
        retry_sqlite_locked(_write)
    else:
        return submit_task_log(retry_sqlite_locked, _write)


def _record_attempt(task_id: str, platform: str, email: str, status: str, **fields) -> None:
    def warn(error):
        _log(task_id, f"[WARN] 任务历史写入失败（{type(error).__name__}）")

    def on_done(future):
        if future.cancelled():
            _log(task_id, "[WARN] 任务历史写入已取消")
            return
        error = future.exception()
        if error is not None:
            warn(error)

    try:
        pending = _save_task_log(platform, email, status, **fields)
        if pending is not None:
            pending.add_done_callback(on_done)
    except Exception as exc:
        warn(exc)


def _report_proxy(task_id: str, url: str, *, success: bool) -> None:
    from core.proxy_pool import proxy_pool

    report = proxy_pool.report_success if success else proxy_pool.report_fail
    try:
        retry_sqlite_locked(report, url)
    except Exception as exc:
        _log(task_id, f"[WARN] 代理统计写入失败（{type(exc).__name__}）")


def _auto_upload_integrations(task_id: str, account):
    """注册成功后经有界后台队列导入外部系统。"""
    if _task_admission_closed:
        _log(task_id, "[上传] 维护退出中，新账号已保留本地，未发起新的外部同步")
        return
    def _run():
        try:
            from services.external_sync import sync_account

            for result in sync_account(account):
                name = result.get("name", "Auto Upload")
                ok = bool(result.get("ok"))
                msg = result.get("msg", "")
                _log(task_id, f"  [{name}] {'[OK] ' + msg if ok else '[FAIL] ' + msg}")
        except Exception as e:
            _log(task_id, f"  [Auto Upload] 自动导入异常: {e}")
    from services.background_jobs import submit_upload
    submit_upload(_run)


def _run_register(task_id: str, req: RegisterTaskRequest, *, task_control=None):
    from core.registry import get
    from core.base_platform import RegisterConfig
    from core.db import save_account
    from core.base_mailbox import OutlookMailbox, create_mailbox
    from core.proxy_utils import normalize_proxy_url

    if task_control is not None:
        _task_store.bind_control(task_id, task_control)
    control = _task_store.control_for(task_id)
    _task_store.mark_running(task_id)
    _persist_batch_progress(task_id)
    success = 0
    skipped = 0
    errors = []
    start_gate_lock = threading.Lock()
    next_start_time = time.time()

    def _sleep_with_control(
        wait_seconds: float,
        *,
        attempt_id: int | None = None,
    ) -> None:
        remaining = max(float(wait_seconds or 0), 0.0)
        while remaining > 0:
            control.checkpoint(attempt_id=attempt_id)
            chunk = min(0.25, remaining)
            time.sleep(chunk)
            remaining -= chunk

    try:
        PlatformCls = get(req.platform)

        # 预先计算 merged_extra，所有线程共享只读副本，避免每线程重复调用 config_store
        from core.config_store import config_store as _cs
        _base_extra = _cs.get_all().copy()
        _base_extra.update(
            {k: v for k, v in req.extra.items() if v is not None and v != ""}
        )
        # 专用 Web 任务是请求级策略，不能由全局设置开启或被全局接码/RT开关覆盖。
        web_only = req.platform == "chatgpt" and str(req.extra.get("chatgpt_web_only", "")).lower() in {"1", "true"}
        _base_extra["chatgpt_web_only"] = "1" if web_only else "0"
        if web_only:
            bind_2fa = req.extra.get("chatgpt_bind_2fa", "1")
            if bind_2fa is None or str(bind_2fa).strip() == "":
                bind_2fa = "1"
            _base_extra.update({
                "chatgpt_register_flow": "email",
                "chatgpt_registration_mode": "access_token_only",
                "chatgpt_bind_2fa": bind_2fa,
                "chatgpt_require_rt_ready": "0",
                "chatgpt_require_sms_verified": "0",
                "sms_enabled": "0",
            })

        # 批量预取代理（无固定代理时），减少每线程单独查 DB
        from core.proxy_pool import proxy_pool as _proxy_pool
        _prefetched_proxies: list[str] = []
        _prefetch_lock = threading.Lock()
        if not req.proxy and req.count > 1:
            with Session(engine) as _s:
                from core.db import ProxyModel
                from sqlmodel import select as _sel
                _active = _s.exec(
                    _sel(ProxyModel).where(ProxyModel.is_active == True)
                ).all()
                _prefetched_proxies = [p.url for p in _active if p.url]

        def _get_proxy() -> Optional[str]:
            if req.proxy:
                return req.proxy
            if _prefetched_proxies:
                with _prefetch_lock:
                    if _prefetched_proxies:
                        import random
                        return random.choice(_prefetched_proxies)
            return _proxy_pool.get_next()

        def _build_mailbox(proxy: Optional[str]):
            return create_mailbox(
                provider=_base_extra.get("mail_provider", "luckmail"),
                extra=_base_extra,
                proxy=proxy,
            )

        retry_times = normalize_register_retry_times(req.register_retry_times)
        total_rounds = 1 + retry_times
        if total_rounds > 1:
            _log(
                task_id,
                f"失败重试轮数 {retry_times}：每个账号失败后最多重开 {retry_times} 轮，"
                f"连同首轮共 {total_rounds} 轮（每轮都是全新的代理/邮箱/号码/会话）",
            )

        def _is_dead_end(result: AttemptResult) -> bool:
            return result.outcome == AttemptOutcome.FAILED and not result.retryable

        def _do_one(i: int):
            """一个序号的完整交付：失败就整流程重开一轮，直到轮次用尽。

            重开的是整条链（新代理、新邮箱/号码、新会话），不是接码层的换号 ——
            半路建出来的号已经被占了，拿它死磕只会一直撞同一堵墙。
            """
            result = _do_one_round(i, 1, total_rounds)
            dead_end_rounds = 1 if _is_dead_end(result) else 0
            for round_no in range(2, total_rounds + 1):
                if result.outcome != AttemptOutcome.FAILED or result.fatal_pool_error or (web_only and not result.retryable):
                    break
                if control.is_stop_requested():
                    break
                if dead_end_rounds >= MAX_DEAD_END_ROUNDS:
                    _log(
                        task_id,
                        f"[RETRY] 第 {i + 1} 个账号连续 {dead_end_rounds} 轮都栽在"
                        f"「重开也是同样结局」的失败上，剩下 "
                        f"{total_rounds - round_no + 1} 轮不再重开"
                        f"（再开只会多几个没人认领的号）: {result.message}",
                    )
                    break
                _log(
                    task_id,
                    f"[RETRY] 第 {i + 1} 个账号第 {round_no - 1}/{total_rounds} 轮失败，"
                    f"开始第 {round_no}/{total_rounds} 轮重试（全新会话）: {result.message}",
                )
                result = _do_one_round(i, round_no, total_rounds)
                dead_end_rounds = dead_end_rounds + 1 if _is_dead_end(result) else 0
            if result.outcome == AttemptOutcome.FAILED:
                # 注册记录按"一个序号一条结果"记，所以只有跑完所有轮次才落一条
                # failed；否则重试成功了还会在统计里留下一条失败
                _record_attempt(task_id, req.platform, result.email, "failed", error=result.message)
            return result

        def _do_one_round(i: int, round_no: int, rounds: int):
            nonlocal next_start_time
            _proxy = None
            current_email = req.email or ""
            attempt_id: int | None = None
            round_suffix = f"（第 {round_no}/{rounds} 轮）" if rounds > 1 else ""
            _mailbox = None
            mailbox_consumed = False
            resources = ExitStack()
            try:
                control.checkpoint()
                attempt_id = control.start_attempt()
                resources.enter_context(account_slot(control, attempt_id))
                control.checkpoint(attempt_id=attempt_id)
                _proxy = normalize_proxy_url(_get_proxy())
                if req.register_delay_seconds > 0:
                    with start_gate_lock:
                        control.checkpoint(attempt_id=attempt_id)
                        now = time.time()
                        wait_seconds = max(0.0, next_start_time - now)
                        if wait_seconds > 0:
                            _log(
                                task_id,
                                f"第 {i + 1} 个账号启动前延迟 {wait_seconds:g} 秒",
                            )
                            _sleep_with_control(
                                wait_seconds,
                                attempt_id=attempt_id,
                            )
                        next_start_time = time.time() + req.register_delay_seconds
                control.checkpoint(attempt_id=attempt_id)

                merged_extra = _base_extra

                _config = RegisterConfig(
                    executor_type=req.executor_type,
                    captcha_solver=req.captcha_solver,
                    proxy=_proxy,
                    extra=merged_extra,
                )
                _mailbox = _build_mailbox(_proxy)
                _platform = PlatformCls(config=_config, mailbox=_mailbox)
                _platform._task_attempt_token = attempt_id
                _platform._log_fn = lambda msg: _log(task_id, msg)
                _platform.bind_task_control(control)
                if getattr(_platform, "mailbox", None) is not None:
                    _platform.mailbox._task_attempt_token = attempt_id
                    _platform.mailbox._log_fn = _platform._log_fn
                _task_store.set_progress(task_id, f"{i + 1}/{req.count}")
                _persist_batch_progress(task_id)
                _log(task_id, f"开始注册第 {i + 1}/{req.count} 个账号{round_suffix}")
                if _proxy:
                    _log(task_id, f"使用代理: {_mask_proxy_url(_proxy)}")
                account = _platform.register(
                    email=req.email or None,
                    password=req.password,
                )
                current_email = account.email or current_email
                # 备注：微软邮箱池取号后会移出池子，成功注册必须把凭据快照绑定到账号。
                mailbox_snapshot = getattr(_mailbox, "_last_account", None)
                if mailbox_snapshot is not None and isinstance(account.extra, dict):
                    snapshot_extra = dict(getattr(mailbox_snapshot, "extra", None) or {})
                    account.extra.setdefault("mailbox_account_id", getattr(mailbox_snapshot, "account_id", ""))
                    account.extra.setdefault("mailbox_email", getattr(mailbox_snapshot, "email", ""))
                    for key in ("password", "client_id", "refresh_token", "account_type", "mailapi_url"):
                        if snapshot_extra.get(key):
                            account.extra.setdefault(f"outlook_{key}", snapshot_extra[key])
                # 手机号注册且没绑上邮箱时，account.email 存的是号码，没有域名可校验
                if (
                    str(merged_extra.get("mail_provider", "")).strip() == "cfworker"
                    and "@" in (account.email or "")
                ):
                    from core.email_domain_policy import validate_email_domain_policy

                    validate_email_domain_policy(
                        account.email,
                        {
                            "email_domain_rule_enabled": merged_extra.get(
                                "email_domain_rule_enabled", "0"
                            ),
                            "email_domain_level_count": merged_extra.get(
                                "email_domain_level_count", "2"
                            ),
                        },
                    )
                if isinstance(account.extra, dict):
                    mail_provider = merged_extra.get("mail_provider", "")
                    if mail_provider:
                        account.extra.setdefault("mail_provider", mail_provider)
                    if mail_provider == "luckmail" and req.platform == "chatgpt":
                        mailbox_token = getattr(_mailbox, "_token", "") or ""
                        if mailbox_token:
                            account.extra.setdefault("mailbox_token", mailbox_token)
                        if merged_extra.get("luckmail_project_code"):
                            account.extra.setdefault(
                                "luckmail_project_code",
                                merged_extra.get("luckmail_project_code"),
                            )
                        if merged_extra.get("luckmail_email_type"):
                            account.extra.setdefault(
                                "luckmail_email_type",
                                merged_extra.get("luckmail_email_type"),
                            )
                        if merged_extra.get("luckmail_domain"):
                            account.extra.setdefault(
                                "luckmail_domain", merged_extra.get("luckmail_domain")
                            )
                        if merged_extra.get("luckmail_base_url"):
                            account.extra.setdefault(
                                "luckmail_base_url",
                                merged_extra.get("luckmail_base_url"),
                            )
                if web_only:
                    from services.chatgpt_account_purpose import WEB_POOL_PURPOSE

                    account.extra = dict(account.extra or {})
                    account.extra.update({"account_purpose": WEB_POOL_PURPOSE, "chatgpt_web_only": True})
                    # 目标指纹不含密钥，用来避免更换服务器后把旧凭证自动发送到新地址。
                    account.extra["chatgpt_web_pool_target"] = str(req.extra.get("chatgpt_web_pool_target") or "")
                saved_account = retry_sqlite_locked(save_account, account)
                mailbox_consumed = True
                if saved_account is not None and getattr(saved_account, "id", None) is not None:
                    _task_store.append_meta_list(task_id, "account_ids", int(saved_account.id))
                    _persist_batch_progress(task_id)
                # 自动补库交付的是“可用 RT 账号”：有 refresh_token、账态正常即可，
                # 短信验证是独立事实，不再是成功的前置条件。半成品仍保存在账号表，
                # 下一轮可优先恢复，不丢失已注册身份。
                if req.platform == "chatgpt" and str(merged_extra.get("chatgpt_require_rt_ready", "")).lower() in {"1", "true"}:
                    from services.chatgpt_account_state import account_rt_ready

                    if not account_rt_ready(saved_account or account):
                        raise NonRetryableRegisterError("账号已保存，但未取得有效 RT，不计入库存")
                if _proxy:
                    _report_proxy(task_id, _proxy, success=True)
                _log(task_id, f"[OK] 注册成功: {account.email}")
                _record_attempt(task_id, req.platform, account.email, "success")
                if not web_only:
                    try:
                        _auto_upload_integrations(task_id, saved_account or account)
                    except Exception as exc:
                        _log(task_id, f"[WARN] 账号已保存，自动上传提交失败（{type(exc).__name__}）")
                cashier_url = (account.extra or {}).get("cashier_url", "")
                if cashier_url:
                    _log(task_id, f"  [升级链接] {cashier_url}")
                    _task_store.add_cashier_url(task_id, cashier_url)
                    _persist_batch_progress(task_id)
                return AttemptResult.success()
            except SkipCurrentAttemptRequested as e:
                _log(task_id, f"[SKIP] 已跳过当前账号: {e}")
                _record_attempt(
                    task_id,
                    req.platform,
                    current_email,
                    "skipped",
                    error=str(e),
                )
                return AttemptResult.skipped(str(e))
            except StopTaskRequested as e:
                _log(task_id, f"[STOP] {e}")
                return AttemptResult.stopped(str(e))
            except Exception as e:
                fatal_pool_error = isinstance(e, FatalPoolRegisterError)
                if _proxy and not fatal_pool_error:
                    _report_proxy(task_id, _proxy, success=False)
                if web_only and isinstance(e, NonRetryableRegisterError) and not fatal_pool_error:
                    mailbox_consumed = True
                _log(task_id, f"[FAIL] 注册失败{round_suffix}: {e}")
                return AttemptResult.failed(
                    str(e),
                    retryable=not isinstance(e, NonRetryableRegisterError),
                    fatal_pool_error=fatal_pool_error,
                    email=current_email,
                )
            finally:
                reserved = getattr(_mailbox, "_last_account", None)
                if reserved is not None:
                    try:
                        # Outlook 在下一轮取号前隔离已确认的授权过期；其余失败/跳过照常回池。
                        if isinstance(_mailbox, OutlookMailbox):
                            _mailbox.finalize_account_attempt(reserved, succeeded=mailbox_consumed)
                        elif not mailbox_consumed:
                            _mailbox.requeue_account(reserved)
                    except Exception as recycle_error:
                        _log(task_id, f"[WARN] 邮箱回收失败: {recycle_error}")
                resources.close()
                control.finish_attempt(attempt_id)

        from concurrent.futures import CancelledError, ThreadPoolExecutor

        max_workers = task_worker_count(req.concurrency, req.count)
        stopped = False
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for f in bounded_as_completed(pool, _do_one, range(req.count), workers=max_workers, control=control):
                try:
                    result = f.result()
                except CancelledError:
                    continue
                except Exception as e:
                    _log(task_id, f"[ERROR] 任务线程异常: {e}")
                    errors.append(str(e))
                    continue
                if result.outcome == AttemptOutcome.SUCCESS:
                    success += 1
                elif result.outcome == AttemptOutcome.SKIPPED:
                    skipped += 1
                elif result.outcome == AttemptOutcome.STOPPED:
                    stopped = True
                else:
                    errors.append(result.message)
                    if result.fatal_pool_error:
                        _task_store.update_meta(task_id, {"non_retryable": True, "fatal_reason": result.message})
                _task_store.update_counters(
                    task_id,
                    success=success,
                    registered=success + skipped + len(errors),
                )
                _persist_batch_progress(task_id)
                if stopped or control.is_stop_requested():
                    stopped = True
    except Exception as e:
        _log(task_id, f"致命错误: {e}")
        _task_store.finish(
            task_id,
            status="failed",
            success=success,
            registered=success + skipped + len(errors),
            skipped=skipped,
            errors=errors,
            error=str(e),
        )
        _persist_batch_progress(task_id)
        cleanup_finished_tasks()
        return

    final_status = "stopped" if control.is_stop_requested() or stopped else "done"
    if final_status == "stopped":
        summary = (
            f"任务已停止: 成功 {success} 个, 跳过 {skipped} 个, 失败 {len(errors)} 个"
        )
    else:
        summary = f"完成: 成功 {success} 个, 跳过 {skipped} 个, 失败 {len(errors)} 个"
    _log(task_id, summary)
    _task_store.finish(
        task_id,
        status=final_status,
        success=success,
        registered=success + skipped + len(errors),
        skipped=skipped,
        errors=errors,
    )
    _persist_batch_progress(task_id)
    cleanup_finished_tasks()


def _load_account_fields(account_id: int) -> Optional[dict]:
    """把一行账号读成纯数据。

    后面那几十秒网络请求期间不能占着数据库连接不放：连接池就那么几条，攥在手里
    会把面板其它请求一起拖住。
    """
    from core.db import AccountModel

    with Session(engine) as s:
        account = s.get(AccountModel, account_id)
        if account is None or account.platform != "chatgpt":
            return None
        return {
            "email": account.email,
            "password": account.password,
            "user_id": account.user_id,
            "extra": account.get_extra(),
            "token": account.token,
        }


def _run_account_batch_task(
    task_id: str,
    account_ids: list[int],
    *,
    label: str,
    concurrency: int = 1,
    delay_seconds: float = 0,
    proxy: Optional[str] = None,
    handle_account: Callable[..., AttemptResult],
) -> None:
    """「逐个号跑一遍」这类后台任务的调度骨架（补 RT、绑 2FA 都走这里）。

    排队限速、可停可跳、计数收尾这些每个批量任务都一样，只有每个号具体做什么
    不同 —— 那部分由 ``handle_account`` 提供，进度和日志复用注册任务那套。
    """
    from core.proxy_pool import proxy_pool
    from core.proxy_utils import normalize_proxy_url

    control = _task_store.control_for(task_id)
    _task_store.mark_running(task_id)
    _persist_batch_progress(task_id)

    total = len(account_ids)
    success = 0
    skipped = 0
    errors: list[str] = []
    stopped = False
    start_gate = threading.Lock()
    next_start_time = time.time()

    def _resolve_proxy() -> Optional[str]:
        if proxy:
            return normalize_proxy_url(proxy)
        return normalize_proxy_url(proxy_pool.get_next())

    def _wait_turn(attempt_id: int | None) -> None:
        nonlocal next_start_time
        if delay_seconds <= 0:
            return
        with start_gate:
            control.checkpoint(attempt_id=attempt_id)
            remaining = max(0.0, next_start_time - time.time())
            while remaining > 0:
                control.checkpoint(attempt_id=attempt_id)
                chunk = min(0.25, remaining)
                time.sleep(chunk)
                remaining -= chunk
            next_start_time = time.time() + delay_seconds

    def _do_one(index: int, account_id: int) -> AttemptResult:
        attempt_id: int | None = None
        resources = ExitStack()
        try:
            control.checkpoint()
            attempt_id = control.start_attempt()
            _wait_turn(attempt_id)
            resources.enter_context(account_slot(control, attempt_id))
            control.checkpoint(attempt_id=attempt_id)

            account_proxy = _resolve_proxy()
            fields = _load_account_fields(account_id)
            if fields is None:
                _log(task_id, f"[SKIP] 账号 #{account_id} 不存在")
                return AttemptResult.skipped("账号不存在")

            _task_store.set_progress(task_id, f"{index + 1}/{total}")
            _log(task_id, f"开始{label} {index + 1}/{total}: {fields['email']}")
            if account_proxy:
                _log(task_id, f"使用代理: {_mask_proxy_url(account_proxy)}")

            result = handle_account(
                account_id=account_id,
                fields=fields,
                proxy=account_proxy,
                control=control,
                attempt_id=attempt_id,
            )
            if account_proxy and result.outcome in (AttemptOutcome.SUCCESS, AttemptOutcome.FAILED):
                _report_proxy(task_id, account_proxy, success=result.outcome == AttemptOutcome.SUCCESS)
            return result
        except SkipCurrentAttemptRequested as e:
            _log(task_id, f"[SKIP] 已跳过当前账号: {e}")
            return AttemptResult.skipped(str(e))
        except StopTaskRequested as e:
            _log(task_id, f"[STOP] {e}")
            return AttemptResult.stopped(str(e))
        except Exception as e:
            _log(task_id, f"[FAIL] 账号 #{account_id} {label}异常: {e}")
            return AttemptResult.failed(str(e))
        finally:
            resources.close()
            control.finish_attempt(attempt_id)

    try:
        from concurrent.futures import CancelledError, ThreadPoolExecutor

        max_workers = task_worker_count(concurrency, total)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for f in bounded_as_completed(pool, lambda item: _do_one(*item), enumerate(account_ids),
                                          workers=max_workers, control=control):
                try:
                    result = f.result()
                except CancelledError:
                    continue
                except Exception as e:
                    _log(task_id, f"[ERROR] 任务线程异常: {e}")
                    errors.append(str(e))
                    continue
                if result.outcome == AttemptOutcome.SUCCESS:
                    success += 1
                elif result.outcome == AttemptOutcome.SKIPPED:
                    skipped += 1
                elif result.outcome == AttemptOutcome.STOPPED:
                    stopped = True
                else:
                    errors.append(result.message)
                _task_store.update_counters(
                    task_id,
                    success=success,
                    registered=success + skipped + len(errors),
                )
                _persist_batch_progress(task_id)
                if stopped or control.is_stop_requested():
                    stopped = True
    except Exception as e:
        _log(task_id, f"致命错误: {e}")
        _task_store.finish(
            task_id,
            status="failed",
            success=success,
            registered=success + skipped + len(errors),
            skipped=skipped,
            errors=errors,
            error=str(e),
        )
        _persist_batch_progress(task_id)
        cleanup_finished_tasks()
        return

    final_status = "stopped" if control.is_stop_requested() or stopped else "done"
    prefix = f"{label}已停止" if final_status == "stopped" else f"{label}完成"
    _log(task_id, f"{prefix}: 成功 {success} 个, 跳过 {skipped} 个, 失败 {len(errors)} 个")
    _task_store.finish(
        task_id,
        status=final_status,
        success=success,
        registered=success + skipped + len(errors),
        skipped=skipped,
        errors=errors,
    )
    _persist_batch_progress(task_id)
    cleanup_finished_tasks()


def _probe_after_backfill(account_id: int, proxy: Optional[str], control, attempt_id: int) -> None:
    from core.db import AccountModel
    from platforms.chatgpt.status_probe import probe_local_chatgpt_status
    from services.chatgpt_sync import build_chatgpt_sync_account, update_account_model_local_probe

    def read_snapshot():
        with Session(engine) as session:
            account = session.get(AccountModel, account_id)
            if account is None:
                raise LookupError("账号不存在")
            return build_chatgpt_sync_account(account)

    snapshot = retry_sqlite_locked(read_snapshot)
    credentials = (snapshot.access_token, snapshot.refresh_token)
    control.checkpoint(attempt_id=attempt_id)
    probe = probe_local_chatgpt_status(snapshot, proxy=proxy)

    def write_probe():
        with Session(engine) as session:
            account = session.get(AccountModel, account_id)
            if account is None:
                raise LookupError("账号不存在")
            current = build_chatgpt_sync_account(account)
            if (current.access_token, current.refresh_token) != credentials:
                raise RuntimeError("测活期间凭证已变更")
            update_account_model_local_probe(account, probe, session=session, commit=False, credential_source=snapshot)
            session.commit()

    retry_sqlite_locked(write_probe)


def _run_backfill_rt(task_id: str, account_ids: list[int], req: BackfillRtTaskRequest):
    """批量补 RT。逐号跑，可停可跳，进度和日志复用注册任务那套。"""
    from core.config_store import config_store
    from core.db import AccountModel
    from services.chatgpt_rt_backfill import apply_backfill_result, backfill_account_data

    base_config = config_store.get_all() or {}

    def _handle(*, account_id, fields, proxy, control, attempt_id) -> AttemptResult:
        from services.account_locks import get_account_lock

        with get_account_lock(account_id):
            email = fields["email"]
            result = backfill_account_data(
                email=email,
                password=fields["password"],
                extra=fields["extra"],
                token=fields["token"],
                config=base_config,
                proxy=proxy,
                allow_login=req.allow_login,
                log_fn=lambda msg: _log(task_id, f"  {msg}"),
                task_control=control,
                attempt_id=attempt_id,
            )

            def save_result():
                with Session(engine) as session:
                    account = session.get(AccountModel, account_id)
                    if account is None:
                        raise LookupError(f"账号 #{account_id} 不存在，无法保存补 RT 结果")
                    apply_backfill_result(account, result, session=session, commit=True)

            retry_sqlite_locked(save_result)
            if result.success:
                if not result.account_deleted:
                    try:
                        _probe_after_backfill(account_id, proxy, control, attempt_id)
                    except (SkipCurrentAttemptRequested, StopTaskRequested):
                        _log(task_id, f"账号 #{account_id} 已保存补 RT 结果，跳过后置测活")
                    except Exception as exc:
                        _log(task_id, f"[WARN] 账号 #{account_id} 已保存 RT，后置测活失败（{type(exc).__name__}）")
                _log(task_id, f"[OK] {email} {result.summary()}")
                _record_attempt(task_id, "chatgpt", email, "success", detail={"action": "backfill_rt"})
                return AttemptResult.success()

            _log(task_id, f"[FAIL] {email} {result.summary()}")
            _record_attempt(
                task_id,
                "chatgpt",
                email,
                "failed",
                error=result.summary(),
                detail={"action": "backfill_rt"},
            )
            return AttemptResult.failed(f"{email}: {result.summary()}")

    _run_account_batch_task(
        task_id,
        account_ids,
        label="补 RT",
        concurrency=req.concurrency,
        delay_seconds=req.delay_seconds,
        proxy=req.proxy,
        handle_account=_handle,
    )


def _run_ccfp_check(task_id: str, account_ids: list[int], req: CcfpCheckTaskRequest):
    """逐账号跑 ccfingerprint 题单，成功评分后才按结论写降智/正常标记。"""
    from core.config_store import config_store
    from core.db import AccountModel
    from services import ccfingerprint_check as ccfp

    seed = ccfp.new_seed()
    try:
        sheet = ccfp.build_sheet(seed, req.level)
    except ccfp.CcfpError as exc:
        _log(task_id, f"[FAIL] 生成 ccfingerprint 题单失败: {exc}")
        _task_store.finish(
            task_id,
            status="failed",
            success=0,
            registered=len(account_ids),
            skipped=0,
            errors=[str(exc)],
            error=str(exc),
        )
        _persist_batch_progress(task_id)
        cleanup_finished_tasks()
        return

    sheet_text = str(sheet.get("text") or "")
    task_count = int(sheet.get("tasks") or 0)
    if not sheet_text or task_count <= 0:
        _log(task_id, "[FAIL] ccfingerprint 题单为空")
        _task_store.finish(
            task_id,
            status="failed",
            success=0,
            registered=len(account_ids),
            skipped=0,
            errors=["题单为空"],
            error="题单为空",
        )
        _persist_batch_progress(task_id)
        cleanup_finished_tasks()
        return

    config = config_store.get_all() or {}
    min_answered_ratio = 0.5
    try:
        min_answered_ratio = float(config.get("ccfp_min_answered_ratio") or 0.5)
    except (TypeError, ValueError):
        pass
    min_answered_ratio = max(0.1, min(1.0, min_answered_ratio))
    timeout_seconds = 300
    try:
        timeout_seconds = int(config.get("ccfp_timeout_seconds") or 300)
    except (TypeError, ValueError):
        pass
    timeout_seconds = max(60, min(1800, timeout_seconds))
    max_output_tokens = 12000
    try:
        max_output_tokens = int(config.get("ccfp_max_output_tokens") or 12000)
    except (TypeError, ValueError):
        pass
    max_output_tokens = max(512, min(64000, max_output_tokens))
    reasoning_effort = str(config.get("ccfp_reasoning_effort") or "medium").strip()

    _log(task_id, f"ccfingerprint 题单: seed={seed}, level={req.level}, {task_count} 题, model={req.model}")

    def _handle(*, account_id, fields, proxy, control, attempt_id) -> AttemptResult:
        from services.account_locks import get_account_lock

        with get_account_lock(account_id):
            control.checkpoint(attempt_id=attempt_id)
            result = ccfp.check_account(
                account_id=account_id,
                email=fields["email"],
                user_id=fields.get("user_id", ""),
                token=fields.get("token", ""),
                extra=fields.get("extra") or {},
                proxy=proxy,
                model=req.model,
                level=req.level,
                seed=seed,
                sheet_text=sheet_text,
                task_count=task_count,
                auto_mark_questionable=req.auto_mark_questionable,
                min_answered_ratio=min_answered_ratio,
                timeout_seconds=timeout_seconds,
                max_output_tokens=max_output_tokens,
                reasoning_effort=reasoning_effort,
            )

            def save_result():
                with Session(engine) as session:
                    account = session.get(AccountModel, account_id)
                    if account is None:
                        raise LookupError(f"账号 #{account_id} 不存在，无法保存检测结果")
                    mark = ccfp.apply_result_to_account(account, result)
                    session.add(account)
                    session.commit()
                    return mark

            final_mark = retry_sqlite_locked(save_result)

            if result.status == "rate_limited":
                _log(
                    task_id,
                    f"[限流] {fields['email']} {result.error} "
                    f"标记={final_mark or '未写入'}",
                )
                _record_attempt(
                    task_id,
                    "chatgpt",
                    fields["email"],
                    "skipped",
                    error=result.error,
                    detail={
                        "action": "ccfp_check",
                        "rate_limited": True,
                        "mark": final_mark,
                    },
                )
                return AttemptResult.skipped(f"{fields['email']}: {result.error}")

            if result.status == "error":
                _log(task_id, f"[FAIL] {fields['email']} {result.error}")
                _record_attempt(
                    task_id,
                    "chatgpt",
                    fields["email"],
                    "failed",
                    error=result.error,
                    detail={"action": "ccfp_check", "verdict": result.verdict, "score": result.score},
                )
                return AttemptResult.failed(f"{fields['email']}: {result.error}")

            score_text = "-" if result.score is None else f"{result.score:g}"
            _log(
                task_id,
                f"[OK] {fields['email']} {result.verdict or 'unknown'} "
                f"score={score_text} 答案={result.answered}/{result.tasks} "
                f"标记={final_mark or '不变'}",
            )
            _record_attempt(
                task_id,
                "chatgpt",
                fields["email"],
                "success",
                detail={
                    "action": "ccfp_check",
                    "verdict": result.verdict,
                    "score": result.score,
                    "mark": final_mark,
                },
            )
            return AttemptResult.success()

    _run_account_batch_task(
        task_id,
        account_ids,
        label="CCFP 降智检测",
        concurrency=req.concurrency,
        delay_seconds=req.delay_seconds,
        proxy=req.proxy,
        handle_account=_handle,
    )


def _run_bind_2fa(task_id: str, account_ids: list[int], req: Bind2faTaskRequest):
    """批量绑 2FA。和补 RT 同一套调度，区别只在每个号跑什么。"""
    from core.config_store import config_store
    from core.db import AccountModel
    from services.chatgpt_two_factor import apply_two_factor_result, bind_account_two_factor

    base_config = config_store.get_all() or {}

    def _handle(*, account_id, fields, proxy, control, attempt_id) -> AttemptResult:
        from services.account_locks import get_account_lock

        with get_account_lock(account_id):
            email = fields["email"]
            result = bind_account_two_factor(
                email=email,
                password=fields["password"],
                extra=fields["extra"],
                token=fields["token"],
                config=base_config,
                proxy=proxy,
                allow_login=req.allow_login,
                log_fn=lambda msg: _log(task_id, f"  {msg}"),
                task_control=control,
                attempt_id=attempt_id,
                replace_existing=req.replace_existing,
            )

            def save_result():
                with Session(engine) as session:
                    account = session.get(AccountModel, account_id)
                    if account is None:
                        raise LookupError(f"账号 #{account_id} 不存在，无法保存 2FA 结果")
                    apply_two_factor_result(
                        account,
                        result,
                        session=session,
                        commit=True,
                        replace_existing=req.replace_existing,
                    )

            retry_sqlite_locked(save_result)

        action = "rotate_2fa" if req.replace_existing else "bind_2fa"
        summary = (
            "2FA 换绑成功"
            if req.replace_existing and result.ok
            else result.summary()
        )

        if result.ok:
            _log(task_id, f"[OK] {email} {summary}")
            if result.secret:
                _log(task_id, "  TOTP 密钥已保存，可在账号详情查看")
            _record_attempt(task_id, "chatgpt", email, "success", detail={"action": action})
            return AttemptResult.success()

        if result.already_bound:
            _log(task_id, f"[SKIP] {email} {summary}")
            return AttemptResult.skipped(f"{email}: {summary}")

        if req.replace_existing and result.secret:
            _log(task_id, "  新 TOTP 候选密钥已单独保存，旧密钥未被覆盖，请在账号详情核对")
        _log(task_id, f"[FAIL] {email} {summary}")
        _record_attempt(
            task_id,
            "chatgpt",
            email,
            "failed",
            error=summary,
            detail={"action": action},
        )
        return AttemptResult.failed(f"{email}: {summary}")

    _run_account_batch_task(
        task_id,
        account_ids,
        label="换绑 2FA" if req.replace_existing else "绑 2FA",
        concurrency=req.concurrency,
        delay_seconds=req.delay_seconds,
        proxy=req.proxy,
        handle_account=_handle,
    )


def _run_chatgpt_login(
    task_id: str, account_ids: list[int], req: ChatGPTLoginTaskRequest
):
    """批量登录已有账号，把 AT / RT / Session 写回账号表。"""
    from core.config_store import config_store
    from core.db import AccountModel
    from services.chatgpt_login import apply_login_result, login_account

    base_config = config_store.get_all() or {}

    def _handle(*, account_id, fields, proxy, control, attempt_id) -> AttemptResult:
        from services.account_locks import get_account_lock

        with get_account_lock(account_id):
            email = fields["email"]
            result = login_account(
                email=email,
                password=fields["password"],
                extra=fields["extra"],
                config=base_config,
                proxy=proxy,
                log_fn=lambda msg: _log(task_id, f"  {msg}"),
                task_control=control,
                attempt_id=attempt_id,
            )

            def save_result():
                with Session(engine) as session:
                    account = session.get(AccountModel, account_id)
                    if account is None:
                        raise LookupError(f"账号 #{account_id} 不存在，无法保存登录结果")
                    apply_login_result(account, result, session=session, commit=True)

            retry_sqlite_locked(save_result)

            if result.success:
                _log(task_id, f"[OK] {email} {result.summary()}")
                _record_attempt(task_id, "chatgpt", email, "success", detail={"action": "login"})
                return AttemptResult.success()

            _log(task_id, f"[FAIL] {email} {result.summary()}")
            _record_attempt(
                task_id,
                "chatgpt",
                email,
                "failed",
                error=result.summary(),
                detail={"action": "login"},
            )
            return AttemptResult.failed(f"{email}: {result.summary()}")

    _run_account_batch_task(
        task_id,
        account_ids,
        label="登录",
        concurrency=req.concurrency,
        delay_seconds=req.delay_seconds,
        proxy=req.proxy,
        handle_account=_handle,
    )


def _run_team_invite(task_id: str, req: TeamInviteTaskRequest):
    from core.config_store import config_store
    from core.db import AccountModel
    from core.proxy_pool import proxy_pool
    from core.proxy_utils import normalize_proxy_url
    from services.account_locks import get_account_lock
    from services.chatgpt_login import apply_login_result, login_account
    from services.chatgpt_team import (
        invite_external_team_members,
        invite_team_members,
        refresh_team_workspace_snapshot,
        resolve_team_workspace,
        team_login_sources,
    )

    control = _task_store.control_for(task_id)
    _task_store.mark_running(task_id)
    _persist_batch_progress(task_id)
    proxy = None

    try:
        proxy = normalize_proxy_url(req.proxy) if req.proxy else normalize_proxy_url(proxy_pool.get_next())
        if proxy:
            _log(task_id, f"使用代理: {_mask_proxy_url(proxy)}")
        base_config = config_store.get_all() or {}
        with Session(engine) as session:
            admin = session.get(AccountModel, req.admin_account_id)
            if admin is None or admin.platform != "chatgpt":
                raise RuntimeError("主 Team 账号不存在")
            members: list[AccountModel] = []
            for account_id in dict.fromkeys(req.account_ids):
                account = session.get(AccountModel, account_id)
                if account is not None and account.platform == "chatgpt":
                    members.append(account)
            external_emails = list(dict.fromkeys(req.emails))
            if not members and not external_emails:
                raise RuntimeError("没有可邀请的账号或邮箱")

            _log(
                task_id,
                (
                    f"开始接受 Team 邀请：主账号 {admin.email}，成员 {len(members)} 个"
                    if req.accept_only
                    else (
                        f"开始 Team 邀请：主账号 {admin.email}，"
                        f"池内账号 {len(members)} 个，外部邮箱 {len(external_emails)} 个"
                    )
                ),
            )

            def ensure_login(
                account: AccountModel,
                label: str,
                *,
                force: bool = False,
            ) -> tuple[bool, str]:
                sources = team_login_sources(account)
                if sources and not force:
                    return True, ""
                if not req.login_missing_credentials and not force:
                    return False, "没有已保存的登录凭证"
                if not str(getattr(account, "password", "") or "").strip():
                    if sources:
                        return True, ""
                    return False, "没有密码，无法先登录"

                email = str(account.email or "").strip()
                if force:
                    _log(task_id, f"  {label} {email} 强制补登录，先用邮箱密码 + TOTP/邮箱验证码登录")
                else:
                    _log(task_id, f"  {label} {email} 缺少登录凭证，先用邮箱密码 + TOTP/邮箱验证码登录")
                with get_account_lock(int(account.id)):
                    login_result = login_account(
                        email=email,
                        password=account.password,
                        extra=account.get_extra(),
                        config=base_config,
                        proxy=proxy,
                        log_fn=lambda message: _log(task_id, f"    {message}"),
                        task_control=control,
                        attempt_id=task_id,
                    )
                    apply_login_result(
                        account,
                        login_result,
                        session=session,
                        commit=True,
                    )
                if not login_result.success:
                    return False, login_result.summary()
                if not team_login_sources(account):
                    return False, "登录完成，但仍没有可用的 Team 凭证"
                _log(task_id, f"  [OK] {label} {email} 登录完成，凭证已回填")
                return True, ""

            admin_ok, admin_error = ensure_login(admin, "主号")
            if not admin_ok:
                raise RuntimeError(f"Team 主号登录失败：{admin_error}")
            resolved_workspace = resolve_team_workspace(
                admin,
                req.workspace_id,
                proxy=proxy,
            )

            prepared_members: list[AccountModel] = []
            login_failures: list[dict[str, Any]] = []
            for member in members:
                member_ok, member_error = ensure_login(
                    member,
                    "成员",
                    force=req.force_login_members,
                )
                if member_ok:
                    prepared_members.append(member)
                    continue
                email = str(member.email or "").strip()
                login_failures.append(
                    {
                        "email": email,
                        "ok": False,
                        "error": f"登录失败：{member_error}",
                    }
                )
                _log(task_id, f"  [FAIL] 成员 {email} {member_error}")

            member_results: list[dict[str, Any]] = list(login_failures)
            if prepared_members:
                invite_result = invite_team_members(
                    admin,
                    prepared_members,
                    workspace=resolved_workspace,
                    proxy=proxy,
                    role=req.role,
                    seat_type=req.seat_type,
                    resend_emails=req.resend_emails,
                    accept_attempts=req.accept_attempts,
                    accept_delay_seconds=req.accept_delay_seconds,
                    accept_only=req.accept_only,
                    log_fn=lambda message: _log(task_id, f"  {message}"),
                )
                member_results.extend(invite_result.get("members") or [])
            if external_emails:
                external_result = invite_external_team_members(
                    admin,
                    external_emails,
                    workspace=resolved_workspace,
                    proxy=proxy,
                    role=req.role,
                    seat_type=req.seat_type,
                    resend_emails=req.resend_emails,
                    log_fn=lambda message: _log(task_id, f"  {message}"),
                )
                member_results.extend(external_result.get("members") or [])

            success_preview = sum(
                1 for item in member_results if bool(item.get("ok"))
            )
            result = {
                "ok": not login_failures
                and success_preview == len(member_results),
                "success": success_preview,
                "members": member_results,
                "workspace": resolved_workspace,
            }

            session.commit()
            try:
                refreshed = refresh_team_workspace_snapshot(
                    admin,
                    workspace=(
                        resolved_workspace
                    ),
                    proxy=proxy,
                    session=session,
                    commit=True,
                )
                _log(
                    task_id,
                    f"已刷新远端成员快照，共 {len(refreshed['members'])} 人",
                )
            except Exception as exc:  # noqa: BLE001
                _log(task_id, f"[WARN] 远端成员快照刷新失败：{exc}")
    except Exception as exc:
        _log(task_id, f"[FAIL] Team 自动入组异常: {exc}")
        if proxy:
            _report_proxy(task_id, proxy, success=False)
        _task_store.finish(
            task_id,
            status="failed",
            success=0,
            registered=0,
            skipped=0,
            errors=[str(exc)],
            error=str(exc),
        )
        _persist_batch_progress(task_id)
        cleanup_finished_tasks()
        return

    member_results = result.get("members") if isinstance(result.get("members"), list) else []
    errors: list[str] = []
    for item in member_results:
        email = str(item.get("email") or "")
        if item.get("ok"):
            if item.get("pending"):
                _log(task_id, f"[OK] {email} 邀请已发送，等待对方接受")
                _record_attempt(
                    task_id,
                    "chatgpt",
                    email,
                    "success",
                    detail={"action": "team_invite_external"},
                )
            else:
                suffix = "（已在 Team 中）" if item.get("already_member") else ""
                _log(task_id, f"[OK] {email} Team membership confirmed{suffix}")
                _record_attempt(
                    task_id,
                    "chatgpt",
                    email,
                    "success",
                    detail={"action": "team_invite"},
                )
        else:
            reason = str(item.get("error") or "Team membership was not confirmed")
            errors.append(f"{email}: {reason}")
            _log(task_id, f"[FAIL] {email} {reason}")
            _record_attempt(
                task_id,
                "chatgpt",
                email,
                "failed",
                error=reason,
                detail={"action": "team_invite"},
            )

    total = len(member_results)
    joined = sum(
        1
        for item in member_results
        if bool(item.get("ok")) and not bool(item.get("pending"))
    )
    pending = sum(
        1
        for item in member_results
        if bool(item.get("ok")) and bool(item.get("pending"))
    )
    failed = total - joined - pending
    success = joined + pending
    _task_store.update_counters(task_id, success=success, registered=total)
    final_status = "stopped" if control.is_stop_requested() else "done"
    _log(
        task_id,
        f"Team 邀请{'已停止' if final_status == 'stopped' else '完成'}："
        f"已入组 {joined} 个，待接受 {pending} 个，失败 {failed} 个",
    )
    if proxy:
        _report_proxy(task_id, proxy, success=bool(result.get("ok")))
    _task_store.finish(
        task_id,
        status=final_status,
        success=success,
        registered=total,
        skipped=0,
        errors=errors,
    )
    _persist_batch_progress(task_id)
    cleanup_finished_tasks()


@router.post("/backfill-rt")
def create_backfill_rt_task(req: BackfillRtTaskRequest, background_tasks: BackgroundTasks):
    with chatgpt_enqueue_lock:
        ensure_no_sms_stock_task()
        ensure_task_capacity()
        return _create_backfill_rt_task(req, background_tasks)


def _create_backfill_rt_task(req: BackfillRtTaskRequest, background_tasks: BackgroundTasks):
    """批量给缺 refresh_token 的 ChatGPT 账号补 RT。"""
    from services.chatgpt_rt_backfill import select_backfill_targets

    with Session(engine) as s:
        try:
            accounts, missing_ids = select_backfill_targets(
                s,
                account_ids=req.account_ids,
                all_filtered=req.all_filtered,
                email=req.email,
                status=req.status,
                plus_status=req.plus_status,
                sms_verified=req.sms_verified,
                two_factor_status=req.two_factor_status,
                quality_status=req.quality_status,
                cleanup_status=req.cleanup_status,
                only_missing_rt=req.only_missing_rt,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        account_ids = [int(row.id) for row in accounts if row.id]

    if not account_ids:
        if missing_ids:
            detail = "所选账号不存在"
        elif req.only_missing_rt:
            detail = "所选账号都已经有 RT 了"
        else:
            detail = "没有匹配的账号"
        raise HTTPException(400, detail)

    task_id = f"backfill_rt_{int(time.time() * 1000)}"
    _task_store.create(
        task_id,
        platform="chatgpt",
        total=len(account_ids),
        source="backfill_rt",
        meta={
            "kind": "backfill_rt",
            "only_missing_rt": req.only_missing_rt,
            "allow_login": req.allow_login,
            "concurrency": req.concurrency,
            "delay_seconds": req.delay_seconds,
            "missing_ids": missing_ids,
        },
    )
    _persist_new_task(task_id)
    _log(task_id, f"待补 RT 账号 {len(account_ids)} 个")
    if missing_ids:
        _log(task_id, f"忽略不存在的账号: {missing_ids}")
    background_tasks.add_task(_run_backfill_rt, task_id, account_ids, req)
    return {"task_id": task_id, "total": len(account_ids), "missing_ids": missing_ids}


@router.post("/ccfp-check")
def create_ccfp_check_task(req: CcfpCheckTaskRequest, background_tasks: BackgroundTasks):
    level = str(req.level or "").strip().lower()
    if level not in {"quick", "standard", "full"}:
        raise HTTPException(400, "level 只能是 quick / standard / full")
    model = str(req.model or "").strip()
    if not model:
        raise HTTPException(400, "请填写要检测的 Codex 模型名")

    from services.chatgpt_account_selection import select_chatgpt_accounts

    with chatgpt_enqueue_lock:
        ensure_no_sms_stock_task()
        ensure_task_capacity()
        with Session(engine) as s:
            try:
                accounts, missing_ids = select_chatgpt_accounts(
                    s,
                    account_ids=req.account_ids,
                    all_filtered=req.all_filtered,
                    email=req.email,
                    status=req.status,
                    plus_status=req.plus_status,
                    sms_verified=req.sms_verified,
                    two_factor_status=req.two_factor_status,
                    quality_status=req.quality_status,
                    cleanup_status=req.cleanup_status,
                )
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            account_ids = [int(row.id) for row in accounts if row.id]

        if not account_ids:
            raise HTTPException(400, "没有匹配的账号")

        task_id = f"ccfp_check_{int(time.time() * 1000)}"
        _task_store.create(
            task_id,
            platform="chatgpt",
            total=len(account_ids),
            source="ccfp_check",
            meta={
                "kind": "ccfp_check",
                "model": model,
                "level": level,
                "concurrency": req.concurrency,
                "auto_mark_questionable": req.auto_mark_questionable,
                "missing_ids": missing_ids,
            },
        )
        _persist_new_task(task_id)
        _log(task_id, f"待检测账号 {len(account_ids)} 个")
        if missing_ids:
            _log(task_id, f"忽略不存在的账号: {missing_ids}")
        background_tasks.add_task(_run_ccfp_check, task_id, account_ids, req)
        return {"task_id": task_id, "total": len(account_ids), "missing_ids": missing_ids}


@router.post("/bind-2fa")
def create_bind_2fa_task(req: Bind2faTaskRequest, background_tasks: BackgroundTasks):
    with chatgpt_enqueue_lock:
        ensure_no_sms_stock_task()
        ensure_task_capacity()
        return _create_bind_2fa_task(req, background_tasks)


def _create_bind_2fa_task(req: Bind2faTaskRequest, background_tasks: BackgroundTasks):
    """给库里已有的 ChatGPT 账号补绑 TOTP 2FA。"""
    from services.chatgpt_two_factor import select_two_factor_targets

    if req.replace_existing:
        if not req.account_ids:
            raise HTTPException(400, "换绑 2FA 必须显式选择已有旧 TOTP 的账号")
        if req.all_filtered or any(
            (
                req.email,
                req.status,
                req.plus_status,
                req.sms_verified,
                req.two_factor_status,
                req.quality_status,
                req.cleanup_status,
            )
        ):
            raise HTTPException(400, "换绑 2FA 只接受明确的账号 ID，不能混用列表筛选")

    with Session(engine) as s:
        try:
            accounts, missing_ids = select_two_factor_targets(
                s,
                account_ids=req.account_ids,
                all_filtered=req.all_filtered,
                email=req.email,
                status=req.status,
                plus_status=req.plus_status,
                sms_verified=req.sms_verified,
                two_factor_status=req.two_factor_status,
                quality_status=req.quality_status,
                cleanup_status=req.cleanup_status,
                only_missing_2fa=req.only_missing_2fa,
                replace_existing=req.replace_existing,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        account_ids = [int(row.id) for row in accounts if row.id]

    if not account_ids:
        if missing_ids:
            detail = "所选账号不存在"
        elif req.replace_existing:
            detail = "所选账号都没有可换绑的旧 TOTP 密钥"
        elif req.only_missing_2fa:
            detail = "所选账号都已经有 2FA 密钥了"
        else:
            detail = "没有匹配的账号"
        raise HTTPException(400, detail)

    task_prefix = "rotate_2fa" if req.replace_existing else "bind_2fa"
    task_id = f"{task_prefix}_{int(time.time() * 1000)}"
    _task_store.create(
        task_id,
        platform="chatgpt",
        total=len(account_ids),
        source="bind_2fa",
        meta={
            "kind": task_prefix,
            "only_missing_2fa": req.only_missing_2fa,
            "replace_existing": req.replace_existing,
            "allow_login": req.allow_login,
            "concurrency": req.concurrency,
            "delay_seconds": req.delay_seconds,
            "missing_ids": missing_ids,
        },
    )
    _persist_new_task(task_id)
    _log(
        task_id,
        f"待{'换绑' if req.replace_existing else '绑'} 2FA 账号 {len(account_ids)} 个",
    )
    if missing_ids:
        _log(task_id, f"忽略不存在的账号: {missing_ids}")
    background_tasks.add_task(_run_bind_2fa, task_id, account_ids, req)
    return {"task_id": task_id, "total": len(account_ids), "missing_ids": missing_ids}


@router.post("/chatgpt-login")
def create_chatgpt_login_task(
    req: ChatGPTLoginTaskRequest, background_tasks: BackgroundTasks
):
    with chatgpt_enqueue_lock:
        ensure_no_sms_stock_task()
        ensure_task_capacity()
        return _create_chatgpt_login_task(req, background_tasks)


def _create_chatgpt_login_task(
    req: ChatGPTLoginTaskRequest, background_tasks: BackgroundTasks
):
    """给库里已有的 ChatGPT 账号跑登录，补齐 Web 凭证。"""
    from services.chatgpt_account_selection import select_chatgpt_accounts
    from services.chatgpt_login import account_has_login_session

    with Session(engine) as s:
        try:
            accounts, missing_ids = select_chatgpt_accounts(
                s,
                account_ids=req.account_ids,
                all_filtered=req.all_filtered,
                email=req.email,
                status=req.status,
                plus_status=req.plus_status,
                sms_verified=req.sms_verified,
                two_factor_status=req.two_factor_status,
                quality_status=req.quality_status,
                cleanup_status=req.cleanup_status,
                keep=(lambda row: not account_has_login_session(row))
                if req.only_missing_login
                else None,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        account_ids = [int(row.id) for row in accounts if row.id]

    if not account_ids:
        if missing_ids:
            detail = "所选账号不存在"
        elif req.only_missing_login:
            detail = "所选账号都已经有登录凭证了"
        else:
            detail = "没有匹配的账号"
        raise HTTPException(400, detail)

    task_id = f"chatgpt_login_{int(time.time() * 1000)}"
    _task_store.create(
        task_id,
        platform="chatgpt",
        total=len(account_ids),
        source="chatgpt_login",
        meta={
            "kind": "chatgpt_login",
            "only_missing_login": req.only_missing_login,
            "concurrency": req.concurrency,
            "delay_seconds": req.delay_seconds,
            "missing_ids": missing_ids,
        },
    )
    _persist_new_task(task_id)
    _log(task_id, f"待登录账号 {len(account_ids)} 个")
    if missing_ids:
        _log(task_id, f"忽略不存在的账号: {missing_ids}")
    background_tasks.add_task(_run_chatgpt_login, task_id, account_ids, req)
    return {"task_id": task_id, "total": len(account_ids), "missing_ids": missing_ids}


@router.post("/team-invite")
def create_team_invite_task(
    req: TeamInviteTaskRequest,
    background_tasks: BackgroundTasks,
):
    from core.db import AccountModel
    from services.chatgpt_account_selection import select_chatgpt_accounts
    from services.chatgpt_account_state import account_sms_verified

    if req.role != "standard-user":
        raise HTTPException(400, "当前只支持 standard-user 邀请角色")
    if req.seat_type not in {"default", "usage_based"}:
        raise HTTPException(400, "未知 Team 席位类型")
    member_ids = list(dict.fromkeys(int(value) for value in req.account_ids))
    external_emails: list[str] = []
    seen_external_emails: set[str] = set()
    for raw_email in req.emails:
        email = str(raw_email or "").strip()
        if not re.fullmatch(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+", email):
            raise HTTPException(400, f"邮箱格式不正确：{email or '(空)'}")
        email_key = email.casefold()
        if email_key in seen_external_emails:
            raise HTTPException(400, f"外部邀请邮箱重复：{email}")
        seen_external_emails.add(email_key)
        external_emails.append(email)
    if not member_ids and not external_emails:
        raise HTTPException(400, "请选择池内账号或输入外部邮箱")
    if req.accept_only and external_emails:
        raise HTTPException(400, "外部邮箱邀请不能使用“接受邀请”操作")
    if req.admin_account_id in member_ids:
        raise HTTPException(400, "主 Team 账号不能同时出现在邀请成员中")

    with Session(engine) as session:
        admin = session.get(AccountModel, req.admin_account_id)
        if admin is None or admin.platform != "chatgpt":
            raise HTTPException(404, "主 Team 账号不存在")
        admin_extra = admin.get_extra()
        admin_email = str(admin_extra.get("bound_email") or admin.email or "").strip()
        if admin_email.casefold() in seen_external_emails:
            raise HTTPException(400, "不能邀请 Team 主号自己的邮箱")
        if external_emails:
            pool_accounts = session.exec(
                select(AccountModel).where(AccountModel.platform == "chatgpt")
            ).all()
            for account in pool_accounts:
                if account.id == admin.id:
                    continue
                extra = account.get_extra()
                email = str(extra.get("bound_email") or account.email or "").strip()
                if email.casefold() in seen_external_emails:
                    raise HTTPException(
                        400,
                        f"外部邮箱已在账号池中，请改用账号选择：{email}",
                    )
        if member_ids:
            members, missing_ids = select_chatgpt_accounts(
                session,
                account_ids=member_ids,
            )
        else:
            members, missing_ids = [], []
        if missing_ids:
            raise HTTPException(400, f"以下账号不存在或不属于 ChatGPT: {missing_ids}")

        seen_emails = set(seen_external_emails)
        for account in members:
            if not req.accept_only and not account_sms_verified(account):
                raise HTTPException(400, f"账号 #{account.id} 没有已接码记录")
            extra = account.get_extra()
            email = str(extra.get("bound_email") or account.email or "").strip()
            email_key = email.casefold()
            if email_key in seen_emails:
                raise HTTPException(400, f"账号 #{account.id} 使用了重复的邀请邮箱")
            seen_emails.add(email_key)
        if admin_email.casefold() in seen_emails:
            raise HTTPException(400, "不能邀请 Team 主号自己的邮箱")

    req.account_ids = member_ids
    req.emails = external_emails

    with chatgpt_enqueue_lock:
        ensure_no_sms_stock_task()
        ensure_task_capacity()
        task_id = f"team_invite_{int(time.time() * 1000)}"
        _task_store.create(
            task_id,
            platform="chatgpt",
            total=len(members) + len(external_emails),
            source="team_invite",
            meta={
                "kind": "team_invite",
                "admin_account_id": req.admin_account_id,
                "workspace_id": req.workspace_id,
                "seat_type": req.seat_type,
                "role": req.role,
                "login_missing_credentials": req.login_missing_credentials,
                "force_login_members": req.force_login_members,
                "accept_only": req.accept_only,
                "external_email_count": len(external_emails),
            },
        )
        _persist_new_task(task_id)
        _log(
            task_id,
            (
                f"待接受 Team 邀请的账号 {len(members)} 个"
                if req.accept_only
                else (
                    f"待邀请 Team 目标 {len(members) + len(external_emails)} 个"
                    f"（外部邮箱 {len(external_emails)} 个）"
                )
            ),
        )
        background_tasks.add_task(_run_team_invite, task_id, req)
    return {
        "task_id": task_id,
        "total": len(members) + len(external_emails),
        "missing_ids": missing_ids,
    }


@router.post("/register")
def create_register_task(
    req: RegisterTaskRequest,
    background_tasks: BackgroundTasks,
):
    task_id = enqueue_register_task(req, background_tasks=background_tasks)
    return {"task_id": task_id}


@router.post("/{task_id}/skip-current")
def skip_current_account(task_id: str):
    _finalize_orphan_tasks()
    _ensure_task_mutable(task_id)
    if not _task_store.exists(task_id):
        raise HTTPException(409, "任务已结束或服务已重启，无法跳过当前账号")
    control = _task_store.request_skip_current(task_id)
    _log(task_id, "收到手动跳过当前账号请求")
    return {"ok": True, "task_id": task_id, "control": control}


@router.post("/{task_id}/stop")
def stop_task(task_id: str):
    _finalize_orphan_tasks()
    _ensure_task_mutable(task_id)
    if not _task_store.exists(task_id):
        raise HTTPException(409, "任务已结束或服务已重启，无法停止")
    control = _task_store.request_stop(task_id)
    _log(task_id, "收到手动停止任务请求")
    return {"ok": True, "task_id": task_id, "control": control}


@router.get("/logs")
def get_logs(platform: str = None, page: int = Query(default=1, ge=1), page_size: int = Query(default=50, ge=1, le=200)):
    with Session(engine) as s:
        q, count_query = select(TaskLog), select(func.count()).select_from(TaskLog)
        if platform:
            q = q.where(TaskLog.platform == platform)
            count_query = count_query.where(TaskLog.platform == platform)
        total = int(s.exec(count_query).one())
        items = s.exec(q.order_by(TaskLog.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    for item in items:
        item.error = redact_url_credentials(item.error)
        item.detail_json = _json_dumps(_json_loads(item.detail_json, {}), {})
    return {"total": total, "items": items}


@router.post("/logs/batch-delete")
def batch_delete_logs(body: TaskLogBatchDeleteRequest):
    if not body.ids:
        raise HTTPException(400, "任务历史 ID 列表不能为空")

    unique_ids = list(dict.fromkeys(body.ids))
    if len(unique_ids) > 1000:
        raise HTTPException(400, "单次最多删除 1000 条任务历史")

    with Session(engine) as s:
        try:
            logs = s.exec(select(TaskLog).where(TaskLog.id.in_(unique_ids))).all()
            found_ids = {log.id for log in logs if log.id is not None}

            for log in logs:
                s.delete(log)

            s.commit()
            deleted_count = len(found_ids)
            not_found_ids = [log_id for log_id in unique_ids if log_id not in found_ids]
            logger.info("批量删除任务历史成功: %s 条", deleted_count)

            return {
                "deleted": deleted_count,
                "not_found": not_found_ids,
                "total_requested": len(unique_ids),
            }
        except Exception as e:
            s.rollback()
            logger.exception("批量删除任务历史失败")
            raise HTTPException(500, f"批量删除任务历史失败: {str(e)}")


def _task_log_page(task_id: str, since: int = 0, limit: int = 500) -> dict:
    since, limit = max(0, since), max(1, min(2000, limit))
    # Snapshot the bounded pending append buffer without triggering a DB write.
    # Evicted tail lines may not be flushed yet, so they must remain readable.
    with _log_io_lock:
        pending = {sequence: entry for tid, sequence, entry in _pending_log_lines if tid == task_id}
        live = _task_store.log_slice(task_id, since, limit) if _task_store.exists(task_id) else None
    if live is not None and since >= live["log_offset"]:
        return live
    with Session(engine) as session:
        info = session.exec(select(TaskRunModel.logs_version, TaskRunModel.log_count,
                                   TaskRunModel.status, TaskRunModel.success, TaskRunModel.registered,
                                   TaskRunModel.total).where(TaskRunModel.id == task_id)).first()
        if info is None:
            raise HTTPException(404, "任务不存在")
        if info.logs_version == 0:
            # Legacy records are decoded only on explicit detail/log requests.
            raw = session.exec(select(TaskRunModel.logs_json).where(TaskRunModel.id == task_id)).one()
            all_lines = _json_loads(raw, [])
            lines = redact_log_values(all_lines[since:since + limit])
            count = len(all_lines)
        else:
            entries = session.exec(select(TaskRunLogModel.sequence, TaskRunLogModel.line)
                                   .where(TaskRunLogModel.task_id == task_id)
                                   .where(TaskRunLogModel.sequence >= since)
                                   .order_by(TaskRunLogModel.sequence).limit(limit)).all()
            combined = {entry[0]: redact_url_credentials(entry[1]) for entry in entries}
            combined.update({sequence: entry for sequence, entry in pending.items() if sequence >= since})
            if live is not None:
                combined.update({live["log_offset"] + index: entry for index, entry in enumerate(live["logs"])})
            selected = sorted(combined)[:limit]
            if selected:
                since = selected[0]
            # Never skip a gap by jumping directly to a tail that arrived later.
            lines = []
            for sequence in selected:
                if sequence != since + len(lines):
                    break
                lines.append(combined[sequence])
            durable_max = session.exec(select(func.max(TaskRunLogModel.sequence)).where(TaskRunLogModel.task_id == task_id)).one()
            count = max(info.log_count, int(durable_max) + 1 if durable_max is not None else 0,
                        live["log_count"] if live else 0)
    state = live or {"status": info.status, "success": info.success, "registered": info.registered, "total": info.total}
    return {"logs": lines, "log_offset": since, "next_since": since + len(lines), "log_count": count,
            **{key: state[key] for key in ("status", "success", "registered", "total")}}


@router.get("/{task_id}/logs")
def task_logs_page(task_id: str, since: int = Query(default=0, ge=0), limit: int = Query(default=500, ge=1, le=2000)):
    return _task_log_page(task_id, since, limit)


@router.get("/{task_id}/logs/stream")
async def stream_logs(task_id: str, since: int = 0):
    """SSE 实时日志流"""
    _ensure_task_exists(task_id)

    async def event_generator():
        sent = max(0, since)
        while True:
            # Blocking SQLite reads run off the event loop. No GET/SSE writes.
            page = await asyncio.to_thread(_task_log_page, task_id, sent, 500)
            counters = {key: int(page.get(key) or 0) for key in ("success", "registered", "total")}
            if page["log_offset"] > sent:
                sent = page["log_offset"]
                yield f"data: {json.dumps({'reset': True, 'next_since': sent, **counters})}\n\n"
            for line in page["logs"]:
                yield f"data: {json.dumps({'line': line, 'sequence': sent, 'next_since': sent + 1, **counters})}\n\n"
                sent += 1
            if sent < page["log_count"]:
                if not page["logs"]:
                    await asyncio.sleep(0.5)
                continue
            status = page["status"]
            if status in ("done", "failed", "stopped"):
                yield f"data: {json.dumps({'done': True, 'status': status, **counters})}\n\n"
                break
            if not _task_store.exists(task_id):
                yield f"data: {json.dumps({'done': True, 'status': 'stopped', **counters})}\n\n"
                break
            await asyncio.sleep(0.5)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/resources")
def task_resources():
    from services.background_jobs import get_background_jobs
    jobs = get_background_jobs()
    snapshots = _task_store.list_snapshots()
    with _log_io_lock:
        buffer_lines, buffer_bytes = len(_pending_log_lines), _log_pending_bytes
    return {"account_workers": task_worker_count(), "admission_closed": _task_admission_closed,
            "active_tasks": sum(item["status"] in {"pending", "running"} for item in snapshots),
            "memory_task_count": len(snapshots), "log_buffer_lines": buffer_lines,
            "log_buffer_bytes": buffer_bytes, "log_tail_lines": _task_store.max_log_lines,
            "log_tail_bytes": _task_store.max_log_bytes,
            "upload_pending": jobs.uploads.pending_count, "upload_queued": jobs.uploads.queued_count,
            "tasklog_pending": jobs.task_logs.pending_count}


@router.get("/page")
def tasks_page(limit: int = Query(default=50, ge=1, le=500), offset: int = Query(default=0, ge=0),
               source: str | None = None, status: str | None = None):
    return {"items": _list_persisted_tasks(limit=limit, offset=offset, source=source, status=status),
            "total": _count_task_summaries(source=source, status=status), "limit": limit, "offset": offset}


@router.get("/{task_id}")
def get_task(task_id: str):
    return _get_task_snapshot(task_id)


@router.get("")
def list_tasks(limit: int = Query(default=100, ge=1, le=500), offset: int = Query(default=0, ge=0),
               source: str | None = None, status: str | None = None):
    return _list_persisted_tasks(limit=limit, offset=offset, source=source, status=status)


@router.delete("/{task_id}")
def delete_task(task_id: str):
    _finalize_orphan_tasks()
    snapshot = _get_task_snapshot(task_id)
    status = str(snapshot.get("status") or "")
    if status in {"pending", "running"}:
        raise HTTPException(409, "运行中的任务不允许删除，请先停止任务")
    with _log_write_lock, _log_io_lock:
        flush_task_persistence()
        with Session(engine) as s:
            row = s.get(TaskRunModel, task_id)
            if row is not None:
                s.exec(delete(TaskRunLogModel).where(TaskRunLogModel.task_id == task_id))
                s.delete(row)
                s.commit()
        _dirty_task_ids.discard(task_id)
        _task_store.remove(task_id)
    return {"ok": True, "task_id": task_id}
