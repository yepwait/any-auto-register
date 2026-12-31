"""Bounded retention of finished task history in the single-process scheduler."""

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import json
import os

from pydantic import BaseModel, Field
from sqlalchemy import delete, exists, func, literal_column, select, tuple_
from sqlalchemy.engine import Connection, Engine

from core.db import TaskLog, TaskRunLogModel, TaskRunModel


class HistoryPolicy(BaseModel):
    days: int = Field(default=30, ge=0, le=36500)
    max_runs: int = Field(default=10000, ge=0)
    max_logs: int = Field(default=50000, ge=0)
    batch_size: int = Field(default=500, ge=1, le=1000)
    batches: int = Field(default=10, ge=1, le=100)

    @classmethod
    def from_env(cls):
        return cls.model_validate({
            field: os.environ[key] for field in cls.model_fields
            if (key := f"APP_TASK_HISTORY_{field.upper()}") in os.environ
        })


_runs = TaskRunModel.__table__
_lines = TaskRunLogModel.__table__
_logs = TaskLog.__table__
_finished = _runs.c.status.in_(("done", "failed", "stopped")).is_(True)
_completed = _logs.c.status.in_(("success", "failed", "skipped"))
_active = _runs.c.status.in_(("pending", "running"))


def _timezone_aware_column(column) -> bool:
    column_type = column.type
    return bool(getattr(column_type, "timezone", False)) or type(column_type).__name__ == "UTCDateTime"


def _utc_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _bind_datetime(column, value: datetime | None) -> datetime | None:
    if value is None:
        return None
    normalized = _utc_aware(value)
    if _timezone_aware_column(column):
        return normalized
    return normalized.replace(tzinfo=None)


def _boundary(connection: Connection, timestamp, identifier, terminal, cutoff, maximum):
    """The count limit can only widen the age window inside the retained date range."""
    query_cutoff = _bind_datetime(timestamp, cutoff)
    if maximum:
        boundary = connection.execute(
            select(timestamp, identifier).where(
                terminal, timestamp >= (query_cutoff or _bind_datetime(timestamp, datetime.min))
            )
            .order_by(timestamp.desc(), identifier.desc()).offset(maximum).limit(1)
        ).first()
        if boundary is not None and (cutoff is None or _utc_aware(boundary[0]) >= _utc_aware(cutoff)):
            return (_bind_datetime(timestamp, boundary[0]), boundary[1])
    return (query_cutoff, None) if query_cutoff is not None else None


def _expired(timestamp, identifier, boundary):
    if boundary[1] is None:
        return timestamp < boundary[0]
    return tuple_(timestamp, identifier) <= tuple_(*boundary)


def _prune_runs(connection: Connection, expired, size: int) -> tuple[int, int]:
    candidates = select(_runs.c.id).where(_finished, expired).order_by(
        _runs.c.updated_at, _runs.c.id
    ).limit(min(size, 100)).with_for_update()
    candidate_ids = connection.execute(candidates).scalars().all()
    if not candidate_ids:
        return 0, 0
    if connection.dialect.name == "sqlite":
        rowid = literal_column("rowid")
        keys = select(rowid).select_from(_lines).where(_lines.c.task_id.in_(candidate_ids)).limit(size)
        included = rowid.in_(keys)
    else:
        keys = select(_lines.c.task_id, _lines.c.sequence).where(_lines.c.task_id.in_(candidate_ids)).limit(size)
        included = tuple_(_lines.c.task_id, _lines.c.sequence).in_(keys)
    lines = connection.execute(delete(_lines).where(included)).rowcount
    remaining = exists().where(_lines.c.task_id == _runs.c.id)
    runs = connection.execute(delete(_runs).where(_runs.c.id.in_(candidate_ids), _finished, ~remaining)).rowcount
    return runs, lines


def _prune_logs(connection: Connection, boundary, size: int) -> int:
    """Legacy account-level logs have no task ID. Protect the entire active time window."""
    total, dated, oldest = connection.execute(select(
        func.count(), func.count(_runs.c.created_at), func.min(_runs.c.created_at)
    ).where(_active)).one()
    if total != dated:
        return 0
    if oldest is not None and _utc_aware(oldest) <= _utc_aware(boundary[0]):
        boundary = (_bind_datetime(_logs.c.created_at, oldest), None)
    expired = _expired(_logs.c.created_at, _logs.c.id, boundary)
    ids = select(_logs.c.id).where(_completed, expired).order_by(_logs.c.created_at, _logs.c.id).limit(size)
    return connection.execute(delete(_logs).where(_logs.c.id.in_(ids))).rowcount


def _protected_children(connection: Connection, protected: set[str]) -> set[str]:
    query = select(_runs.c.meta_json).where(_active)
    if protected:
        query = query.union_all(select(_runs.c.meta_json).where(_runs.c.id.in_(protected)))
    children = set()
    for raw in connection.execute(query).scalars():
        try:
            meta = json.loads(raw or "{}")
        except (ValueError, TypeError):
            continue
        ids = meta.get("child_task_ids") if isinstance(meta, dict) else None
        if isinstance(ids, list):
            children.update(item for item in ids if isinstance(item, str) and item)
    return children


def _begin_sqlite_batch(connection: Connection) -> None:
    """sqlite3 legacy transaction mode otherwise leaves the candidate SELECT outside the transaction."""
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def prune_task_history(engine: Engine, policy: HistoryPolicy, *, protected_ids=(),
                       should_continue: Callable[[], bool] = lambda: True) -> dict[str, int]:
    """Bound each DELETE per table. Remove summaries only after the last log line."""
    totals = {"task_runs": 0, "task_run_logs": 0, "task_logs": 0}
    if not should_continue() or not (policy.days or policy.max_runs or policy.max_logs):
        return totals
    cutoff = datetime.now(timezone.utc) - timedelta(days=policy.days) if policy.days else None
    runs = None
    with engine.connect() as connection:
        boundary = _boundary(connection, _runs.c.updated_at, _runs.c.id, _finished, cutoff, policy.max_runs)
        logs = _boundary(connection, _logs.c.created_at, _logs.c.id, _completed, cutoff, policy.max_logs)
        if boundary is not None:
            runs = _expired(_runs.c.updated_at, _runs.c.id, boundary)
            protected = set(protected_ids)
            protected.update(_protected_children(connection, protected))
            if protected:
                runs = runs & _runs.c.id.not_in(protected)
    for _ in range(policy.batches):
        if (runs is None and logs is None) or not should_continue():
            break
        if runs is not None:
            with engine.begin() as connection:
                _begin_sqlite_batch(connection)
                run_count, line_count = _prune_runs(connection, runs, policy.batch_size)
            totals["task_runs"] += run_count
            totals["task_run_logs"] += line_count
            if not run_count and not line_count:
                runs = None
        if logs is not None:
            if not should_continue():
                break
            with engine.begin() as connection:
                _begin_sqlite_batch(connection)
                count = _prune_logs(connection, logs, policy.batch_size)
            totals["task_logs"] += count
            if count < policy.batch_size:
                logs = None
    return totals
