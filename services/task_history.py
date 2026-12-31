"""Bounded retention of finished task history in the single-process scheduler."""

from datetime import datetime, timedelta, timezone
import os

from pydantic import BaseModel, Field
from sqlalchemy import delete, exists, or_, select, tuple_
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


def _expired(connection: Connection, timestamp, identifier, terminal, cutoff, maximum):
    conditions = []
    if cutoff is not None:
        conditions.append(timestamp < cutoff)
    if maximum:
        boundary = connection.execute(
            select(timestamp, identifier).where(terminal, timestamp.is_not(None))
            .order_by(timestamp.desc(), identifier.desc()).offset(maximum).limit(1)
        ).first()
        if boundary is not None:
            conditions.append(tuple_(timestamp, identifier) <= tuple_(*boundary))
    if not conditions:
        return None
    return terminal & or_(*conditions)


def _prune_runs(connection: Connection, expired, size: int) -> tuple[int, int]:
    candidate_count = min(size, 100)
    candidates = select(_runs.c.id).where(expired).order_by(_runs.c.updated_at, _runs.c.id).limit(candidate_count)
    line_keys = select(_lines.c.task_id, _lines.c.sequence).where(_lines.c.task_id.in_(candidates)).order_by(
        _lines.c.task_id, _lines.c.sequence
    ).limit(size)
    lines = connection.execute(delete(_lines).where(
        tuple_(_lines.c.task_id, _lines.c.sequence).in_(line_keys)
    )).rowcount
    remaining = exists().where(_lines.c.task_id == _runs.c.id)
    runs = connection.execute(delete(_runs).where(_runs.c.id.in_(candidates), ~remaining)).rowcount
    return runs, lines


def _prune_logs(connection: Connection, expired, size: int) -> int:
    """Legacy account-level logs have no task ID. Protect the entire active time window."""
    active = select(_runs.c.created_at).where(_runs.c.status.in_(("pending", "running")))
    oldest = active.order_by(_runs.c.created_at).limit(1).scalar_subquery()
    safe = or_(~active.exists(), _logs.c.created_at < oldest)
    ids = select(_logs.c.id).where(expired, safe).order_by(_logs.c.created_at, _logs.c.id).limit(size)
    return connection.execute(delete(_logs).where(_logs.c.id.in_(ids))).rowcount


def prune_task_history(engine: Engine, policy: HistoryPolicy, *, protected_ids=()) -> dict[str, int]:
    """Bound each DELETE per table. Remove summaries only after the last log line."""
    totals = {"task_runs": 0, "task_run_logs": 0, "task_logs": 0}
    cutoff = datetime.now(timezone.utc) - timedelta(days=policy.days) if policy.days else None
    with engine.connect() as connection:
        runs = _expired(connection, _runs.c.updated_at, _runs.c.id, _finished, cutoff, policy.max_runs)
        logs = _expired(connection, _logs.c.created_at, _logs.c.id, _completed, cutoff, policy.max_logs)
    if runs is not None and protected_ids:
        runs = runs & _runs.c.id.not_in(protected_ids)
    for _ in range(policy.batches):
        if runs is None and logs is None:
            break
        if runs is not None:
            with engine.begin() as connection:
                run_count, line_count = _prune_runs(connection, runs, policy.batch_size)
            totals["task_runs"] += run_count
            totals["task_run_logs"] += line_count
            if not run_count and not line_count:
                runs = None
        if logs is not None:
            with engine.begin() as connection:
                count = _prune_logs(connection, logs, policy.batch_size)
            totals["task_logs"] += count
            if count < policy.batch_size:
                logs = None
    return totals
