from datetime import datetime, timedelta, timezone
import json
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from sqlalchemy import DateTime, TypeDecorator, event
from sqlmodel import Session, select

from api import tasks
from core import db, scheduler
from core.task_runtime import RegisterTaskStore
from services import web_pool_events
from services.task_history import HistoryPolicy, prune_task_history


@pytest.fixture
def storage(tmp_path, monkeypatch):
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'history.db').as_posix()}")
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(tasks, "engine", engine)
    monkeypatch.setattr(scheduler, "engine", engine)
    monkeypatch.setattr(tasks, "_task_store", RegisterTaskStore())
    db.init_db()
    yield engine
    engine.dispose()


def add_run(session, name, *, status="done", age=90, lines=1, legacy=False):
    timestamp = datetime.now(timezone.utc) - timedelta(days=age)
    session.add(db.TaskRunModel(
        id=name, platform="fake", status=status, created_at=timestamp, updated_at=timestamp,
        logs_version=0 if legacy else 1, logs_json='["legacy"]' if legacy else "[]", log_count=lines,
    ))
    if not legacy:
        session.add_all(db.TaskRunLogModel(task_id=name, sequence=index, line=str(index)) for index in range(lines))


def add_log(session, email, *, age, status="success"):
    timestamp = datetime.now(timezone.utc) - timedelta(days=age)
    session.add(db.TaskLog(platform="fake", email=email, status=status, created_at=timestamp))


def values(engine, column):
    with Session(engine) as session:
        return session.exec(select(column).order_by(column)).all()


class UTCDateTime(TypeDecorator):
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("Datetime values must have timezone information.")
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc)


@pytest.fixture
def utc_datetime_storage(tmp_path, monkeypatch):
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'utc-history.db').as_posix()}")
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(tasks, "engine", engine)
    monkeypatch.setattr(scheduler, "engine", engine)
    monkeypatch.setattr(tasks, "_task_store", RegisterTaskStore())
    for column in (
        db.TaskRunModel.__table__.c.created_at,
        db.TaskRunModel.__table__.c.updated_at,
        db.TaskLog.__table__.c.created_at,
    ):
        monkeypatch.setattr(column, "type", UTCDateTime())
    db.init_db()
    yield engine
    engine.dispose()


def test_age_guard_and_unlinked_logs_preserve_active_window(storage):
    with Session(storage) as session:
        for status in ("pending", "running", "unknown", "failed", "stopped", "done"):
            add_run(session, status, status=status)
        add_run(session, "legacy", legacy=True)
        add_run(session, "recent", age=1)
        add_log(session, "before-start", age=100)
        add_log(session, "during-run", age=75)
        add_log(session, "not-terminal", age=150, status="pending")
        add_log(session, "recent", age=1)
        session.add(db.TaskRunLogModel(task_id="orphan", sequence=0, line="unclassified"))
        session.commit()
    counts = prune_task_history(storage, HistoryPolicy(days=30, batch_size=2))
    assert counts == {"task_runs": 4, "task_run_logs": 3, "task_logs": 1}
    assert values(storage, db.TaskRunModel.id) == ["pending", "recent", "running", "unknown"]
    assert values(storage, db.TaskRunLogModel.task_id) == ["orphan", "pending", "recent", "running", "unknown"]
    assert values(storage, db.TaskLog.email) == ["during-run", "not-terminal", "recent"]


def test_large_run_progresses_in_committed_batches_and_uses_index(storage):
    with Session(storage) as session:
        add_run(session, "huge", lines=11)
        add_run(session, "active", status="running", lines=4)
        session.commit()
    plans = []
    def inspect_plan(connection, cursor, statement, params, context, many):
        if statement.startswith("DELETE"):
            plans.extend(row[3] for row in cursor.execute("EXPLAIN QUERY PLAN " + statement, params))
    event.listen(storage, "before_cursor_execute", inspect_plan)
    policy = HistoryPolicy(days=30, max_runs=0, max_logs=0, batch_size=3, batches=1)
    for deleted in (3, 3, 3, 2):
        counts = prune_task_history(storage, policy)
        assert counts["task_run_logs"] == deleted
        assert counts["task_runs"] == int(deleted == 2)
        assert ("huge" in values(storage, db.TaskRunModel.id)) == (deleted == 3)
    assert values(storage, db.TaskRunLogModel.task_id) == ["active"] * 4
    assert any("SEARCH task_run_logs" in detail and "task_id=?" in detail for detail in plans)
    assert all("SCAN task_run_logs" not in detail for detail in plans)
    assert not any(prune_task_history(storage, policy).values())


def test_count_limits_are_per_table_and_stable_for_timestamp_ties(storage):
    timestamp = datetime.now(timezone.utc)
    with Session(storage) as session:
        for index in range(7):
            session.add(db.TaskRunModel(id=str(index), platform="fake", status="done", updated_at=timestamp))
            session.add(db.TaskLog(platform="fake", email=str(index), status="skipped", created_at=timestamp))
        session.commit()
    policy = HistoryPolicy(days=0, max_runs=2, max_logs=3, batch_size=2, batches=1)
    assert prune_task_history(storage, policy) == {"task_runs": 2, "task_run_logs": 0, "task_logs": 2}
    prune_task_history(storage, policy.model_copy(update={"batches": 5}))
    assert values(storage, db.TaskRunModel.id) == ["5", "6"]
    assert values(storage, db.TaskLog.email) == ["4", "5", "6"]


def test_disabled_policy_and_invalid_environment_fail_closed(storage, monkeypatch):
    for field in ("DAYS", "MAX_RUNS", "MAX_LOGS"):
        monkeypatch.setenv(f"APP_TASK_HISTORY_{field}", "0")
    with Session(storage) as session:
        add_run(session, "old")
        add_log(session, "old", age=999)
        session.commit()
    assert not any(prune_task_history(storage, HistoryPolicy.from_env()).values())
    monkeypatch.setenv("APP_TASK_HISTORY_BATCH_SIZE", "-1")
    with pytest.raises(ValidationError):
        scheduler.Scheduler().prune_history()
    assert values(storage, db.TaskRunModel.id) == ["old"]
    assert values(storage, db.TaskLog.email) == ["old"]


def test_scheduler_protects_active_event_and_in_memory_records(storage, monkeypatch):
    with Session(storage) as session:
        for name in ("event", "cached", "expired", "unflushed"):
            add_run(session, name)
        session.commit()
    tasks._task_store.create("cached", platform="fake", source="manual", total=1)
    for name in ("expired", "unflushed"):
        record = tasks._task_store.create(name, platform="fake", source="manual", total=1)
        tasks._task_store.finish(name, status="done", success=1, skipped=0, errors=[])
        record.updated_at = 1
    monkeypatch.setattr(tasks, "_dirty_task_ids", {"unflushed"})
    monkeypatch.setattr(web_pool_events, "status", Mock(return_value={"active_task_id": "event"}))
    monkeypatch.setenv("APP_TASK_HISTORY_DAYS", "10")
    worker = scheduler.Scheduler()
    worker._running = True
    worker.prune_history()
    assert values(storage, db.TaskRunModel.id) == ["cached", "event", "unflushed"]
    assert not tasks._task_store.exists("expired")
    assert tasks._task_store.exists("unflushed")


def test_failed_transaction_rolls_back_its_lines_and_later_resumes(storage):
    with Session(storage) as session:
        add_run(session, "old", lines=5)
        session.commit()
    def fail_delete(connection, cursor, statement, params, context, many):
        if statement.startswith("DELETE FROM task_runs "):
            raise RuntimeError("interrupted")
    event.listen(storage, "before_cursor_execute", fail_delete)
    with pytest.raises(RuntimeError, match="interrupted"):
        prune_task_history(storage, HistoryPolicy())
    event.remove(storage, "before_cursor_execute", fail_delete)
    assert len(values(storage, db.TaskRunLogModel.sequence)) == 5
    assert prune_task_history(storage, HistoryPolicy())["task_run_logs"] == 5
    assert not values(storage, db.TaskRunModel.id)


@pytest.mark.parametrize("age", [1, 90])
def test_default_dual_limits_use_bounded_index_searches(storage, age):
    stamp = (datetime.now(timezone.utc) - timedelta(days=age)).replace(tzinfo=None).isoformat(sep=" ")
    with storage.begin() as connection:
        connection.exec_driver_sql("""
            WITH RECURSIVE seq(num) AS (SELECT 1 UNION ALL SELECT num+1 FROM seq WHERE num < 10003)
            INSERT INTO task_runs (id,platform,source,status,total,progress,success,registered,skipped,error,
                meta_json,logs_json,log_count,error_count,logs_version,errors_json,cashier_urls_json,control_json,created_at,updated_at)
            SELECT printf('job%06d',num),'mock','manual','done',1,'1/1',1,1,0,'','{}','[]',1,0,1,'[]','[]','{}',?,? FROM seq
        """, (stamp, stamp))
        connection.exec_driver_sql("""
            INSERT INTO task_run_logs (task_id,sequence,line,created_at) SELECT id,0,'example',created_at FROM task_runs
        """)
        connection.exec_driver_sql("""
            WITH RECURSIVE seq(num) AS (SELECT 1 UNION ALL SELECT num+1 FROM seq WHERE num < 50004)
            INSERT INTO task_logs (platform,email,status,error,detail_json,created_at)
            SELECT 'mock','local','success','','{}',? FROM seq
        """, (stamp,))
    with Session(storage) as session:
        add_run(session, "active", status="running", age=0)
        session.commit()
    plans = []
    queries = []
    def explain(connection, cursor, statement, params, context, many):
        if statement.startswith(("SELECT", "DELETE")):
            queries.append(statement)
            plans.extend(row[3] for row in cursor.execute("EXPLAIN QUERY PLAN " + statement, params))
    event.listen(storage, "before_cursor_execute", explain)
    counts = prune_task_history(storage, HistoryPolicy(), protected_ids={"active"})
    event.remove(storage, "before_cursor_execute", explain)
    if age == 1:
        assert counts == {"task_runs": 3, "task_run_logs": 3, "task_logs": 4}
    else:
        assert counts == {"task_runs": 1000, "task_run_logs": 1000, "task_logs": 5000}
    assert all("SCAN " not in plan and "USE TEMP B-TREE" not in plan for plan in plans), plans
    for table in ("task_runs", "task_logs"):
        assert any(f"SEARCH {table}" in line and f"ix_{table}_retention" in line and "<" in line for line in plans)
    assert any("SEARCH task_run_logs USING INTEGER PRIMARY KEY" in line for line in plans)
    assert any("SEARCH task_run_logs" in line and "task_id=?" in line for line in plans)
    assert all("ORDER BY" not in sql for sql in queries if sql.startswith("DELETE FROM task_run"))


def test_stop_between_transactions_keeps_later_batches_and_logs(storage):
    with Session(storage) as session:
        add_run(session, "old", lines=10)
        add_log(session, "old", age=90)
        session.commit()
    running = True
    def stop_after_first_commit(connection):
        nonlocal running
        running = False
    event.listen(storage, "commit", stop_after_first_commit)
    policy = HistoryPolicy(batch_size=2)
    counts = prune_task_history(storage, policy, should_continue=lambda: running)
    assert counts == {"task_runs": 0, "task_run_logs": 2, "task_logs": 0}
    assert not any(prune_task_history(storage, policy, should_continue=lambda: False).values())
    assert len(values(storage, db.TaskRunLogModel.sequence)) == 8
    assert values(storage, db.TaskLog.email) == ["old"]


def test_stopped_scheduler_skips_even_boundary_reads(storage):
    queries = Mock()
    event.listen(storage, "before_cursor_execute", queries)
    assert not any(prune_task_history(storage, HistoryPolicy(), should_continue=lambda: False).values())
    queries.assert_not_called()


def test_scheduler_protects_persisted_and_live_parent_children_and_skips_empty_claim(storage, monkeypatch):
    with Session(storage) as session:
        add_run(session, "parent", status="running")
        for name in ("persisted-child", "live-child", "expired"):
            add_run(session, name)
        session.flush()
        session.get(db.TaskRunModel, "parent").meta_json = json.dumps({"child_task_ids": ["persisted-child"]})
        session.commit()
    tasks._task_store.create("parent", platform="chatgpt", source="chatgpt_web_pool", total=0,
                             meta={"child_task_ids": ["live-child"]})
    monkeypatch.setattr(web_pool_events, "status", lambda: {"active_task_id": ""})
    prune = Mock(wraps=prune_task_history)
    monkeypatch.setattr("services.task_history.prune_task_history", prune)
    worker = scheduler.Scheduler()
    worker._running = True
    worker.prune_history()
    assert "" not in prune.call_args.kwargs["protected_ids"]
    assert values(storage, db.TaskRunModel.id) == ["live-child", "parent", "persisted-child"]
    worker.stop()
    assert not prune.call_args.kwargs["should_continue"]()


def test_missing_active_start_time_protects_all_unlinked_logs(storage):
    with storage.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE task_runs RENAME TO task_runs_old")
        connection.exec_driver_sql("CREATE TABLE task_runs (id TEXT PRIMARY KEY, status TEXT, created_at DATETIME)")
        connection.exec_driver_sql("INSERT INTO task_runs VALUES ('unknown','pending',NULL), ('recent','running',CURRENT_TIMESTAMP)")
    with Session(storage) as session:
        add_log(session, "keep", age=90)
        add_log(session, "keep-too", age=5)
        session.commit()
    policy = HistoryPolicy(days=0, max_runs=0, max_logs=1)
    assert not any(prune_task_history(storage, policy).values())
    assert len(values(storage, db.TaskLog.id)) == 2


def test_strict_utc_datetime_dual_limits_and_index_plan(utc_datetime_storage):
    with Session(utc_datetime_storage) as session:
        add_run(session, "old-run", age=90, lines=2)
        add_run(session, "recent-run", age=1, lines=1)
        add_log(session, "old-log", age=90)
        add_log(session, "recent-log", age=1)
        session.commit()

    plans = []
    def explain(connection, cursor, statement, params, context, many):
        if statement.startswith(("SELECT", "DELETE")):
            plans.extend(row[3] for row in cursor.execute("EXPLAIN QUERY PLAN " + statement, params))
    event.listen(utc_datetime_storage, "before_cursor_execute", explain)
    counts = prune_task_history(
        utc_datetime_storage, HistoryPolicy(days=30, max_runs=1, max_logs=1, batch_size=10)
    )
    event.remove(utc_datetime_storage, "before_cursor_execute", explain)

    assert counts == {"task_runs": 1, "task_run_logs": 2, "task_logs": 1}
    assert values(utc_datetime_storage, db.TaskRunModel.id) == ["recent-run"]
    assert values(utc_datetime_storage, db.TaskLog.email) == ["recent-log"]
    assert all("SCAN " not in plan and "USE TEMP B-TREE" not in plan for plan in plans), plans


def test_strict_utc_datetime_zero_days_uses_aware_minimum(utc_datetime_storage):
    with Session(utc_datetime_storage) as session:
        add_run(session, "old-run", age=90, lines=1)
        add_run(session, "newer-run", age=80, lines=1)
        session.commit()

    assert prune_task_history(
        utc_datetime_storage, HistoryPolicy(days=0, max_runs=1, max_logs=0, batch_size=10)
    ) == {"task_runs": 1, "task_run_logs": 1, "task_logs": 0}
    assert values(utc_datetime_storage, db.TaskRunModel.id) == ["newer-run"]


def test_strict_utc_datetime_active_window_protects_legacy_logs(utc_datetime_storage):
    with Session(utc_datetime_storage) as session:
        add_run(session, "active", status="running", age=10, lines=0)
        add_log(session, "before-active", age=20)
        add_log(session, "at-active", age=10)
        add_log(session, "after-active", age=1)
        session.commit()

    assert prune_task_history(
        utc_datetime_storage, HistoryPolicy(days=30, max_runs=0, max_logs=1, batch_size=10)
    ) == {"task_runs": 0, "task_run_logs": 0, "task_logs": 1}
    assert values(utc_datetime_storage, db.TaskLog.email) == ["after-active", "at-active"]
