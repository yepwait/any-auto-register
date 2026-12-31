from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
import threading
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, SQLModel, select

from api import tasks
from core import db, proxy_pool
from core.proxy_utils import redact_url_credentials
from core.task_runtime import RegisterTaskStore
from platforms.chatgpt.rt_backfill import BackfillResult
from services import chatgpt_sync


@pytest.fixture
def database(tmp_path, monkeypatch):
    engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    SQLModel.metadata.create_all(engine)
    for module in (db, tasks, proxy_pool):
        monkeypatch.setattr(module, "engine", engine)
    monkeypatch.setattr(tasks, "_task_store", RegisterTaskStore())
    monkeypatch.setattr(tasks, "_dirty_task_ids", set())
    monkeypatch.setattr(tasks, "_pending_log_lines", deque())
    monkeypatch.setattr(tasks, "_log_pending_bytes", 0)
    monkeypatch.setattr(tasks, "_log_writer_running", True)
    monkeypatch.setattr(tasks, "_task_admission_closed", True)
    monkeypatch.setattr("core.config_store.config_store.get_all", lambda: {})
    yield engine
    engine.dispose()


def test_wal_timeout_and_normal_are_applied_per_connection(database):
    with database.connect() as first, database.connect() as second:
        for connection in (first, second):
            assert connection.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 30000
            assert connection.exec_driver_sql("PRAGMA synchronous").scalar_one() == 1
        first.exec_driver_sql("BEGIN IMMEDIATE")
        first.exec_driver_sql("INSERT INTO configs (key, value) VALUES ('write', 'in progress')")
        assert second.exec_driver_sql("SELECT value FROM configs WHERE key='write'").first() is None
    assert database.hide_parameters


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:", "sqlite:///file:memdb?mode=memory&uri=true"])
def test_in_memory_database_keeps_its_journal(url):
    engine = db.create_db_engine(url)
    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "memory"
            assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 30000
    finally:
        engine.dispose()


def test_existing_delete_journal_readonly_then_writable_upgrade(tmp_path):
    path = tmp_path / "history.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE sentinel (id INTEGER)")
        connection.execute("INSERT INTO sentinel VALUES (42)")
        connection.commit()
    for url, expected in [(f"sqlite:///file:{path.as_posix()}?mode=ro&uri=true", "delete"),
                          (f"sqlite:///{path.as_posix()}", "wal")]:
        engine = db.create_db_engine(url)
        try:
            with engine.connect() as connection:
                assert connection.exec_driver_sql("PRAGMA journal_mode").scalar_one() == expected
                assert connection.exec_driver_sql("SELECT * FROM sentinel").scalar_one() == 42
        finally:
            engine.dispose()


def test_proxy_counts_are_atomic_and_exact_url_needs_no_read(database):
    url = "https://proxy.example:4444"
    with Session(database) as session:
        session.add(db.ProxyModel(url=url))
        session.commit()
    statements = []
    event.listen(database, "before_cursor_execute", lambda conn, cursor, sql, *args: statements.append(sql))
    pool = proxy_pool.ProxyPool()
    with ThreadPoolExecutor(max_workers=5) as executor:
        list(executor.map(pool.report_success, [url] * 12))
        list(executor.map(pool.report_fail, [url] * 12))
    assert len(statements) == 24 and all(sql.startswith("UPDATE") for sql in statements)
    with Session(database) as session:
        row = session.exec(select(db.ProxyModel)).one()
        assert row.success_count == row.fail_count == 12
        assert row.is_active


def test_real_write_lock_retried_in_a_new_transaction(database, monkeypatch):
    url = "http://example.org:9999"
    with Session(database) as session:
        session.add(db.ProxyModel(url=url))
        session.commit()
    with database.connect() as blocker:
        with database.connect() as writer:
            writer.exec_driver_sql("PRAGMA busy_timeout=1")
        blocker.exec_driver_sql("BEGIN IMMEDIATE")
        release = Mock(side_effect=lambda delay: blocker.rollback())
        monkeypatch.setattr(db.time, "sleep", release)
        db.retry_sqlite_locked(proxy_pool.proxy_pool.report_success, url)
        release.assert_called_once()
    with Session(database) as session:
        assert session.exec(select(db.ProxyModel.success_count)).one() == 1


def test_non_lock_errors_are_not_retried():
    operation = Mock(side_effect=sqlite3.OperationalError("no such table"))
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        db.retry_sqlite_locked(operation)
    operation.assert_called_once()


PROXY = "http://sample-user:" + "sensitive%40value@proxy.invalid:8080"


def locked():
    return OperationalError("UPDATE proxies", (PROXY,), sqlite3.OperationalError("database is locked"))


def run_backfill(engine, monkeypatch, *, count=1, backfill=None, probe=None):
    with Session(engine) as session:
        for index in range(1, count + 1):
            account = db.AccountModel(id=index, platform="chatgpt", email=f"row-{index}@example.org", password="pw")
            account.set_extra({"chatgpt_local": {"auth": {"http_status": 401}}})
            session.add(account)
        session.commit()
    if backfill is None:
        backfill = Mock(return_value=BackfillResult(success=True, refresh_token="fixture-rt", access_token="fixture-at"))
    if probe is None:
        probe = Mock(return_value={"auth": {"state": "access_token_valid", "http_status": 200}})
    monkeypatch.setattr("services.chatgpt_rt_backfill.backfill_account_data", backfill)
    monkeypatch.setattr("platforms.chatgpt.status_probe.probe_local_chatgpt_status", probe)
    monkeypatch.setattr(db.time, "sleep", Mock())
    tasks._task_store.create("batch", platform="chatgpt", source="backfill_rt", total=count)
    request = tasks.BackfillRtTaskRequest(delay_seconds=0, proxy=PROXY)
    tasks._run_backfill_rt("batch", list(range(1, count + 1)), request)
    return tasks._get_task_snapshot("batch")


@pytest.mark.parametrize("persistent", [True, False])
def test_committed_rt_survives_probe_proxy_and_progress_locks(database, monkeypatch, persistent, capsys):
    probe = Mock(return_value={"auth": {"state": "access_token_valid", "http_status": 200}})
    original_probe = chatgpt_sync.update_account_model_local_probe
    original_progress = tasks._persist_task_snapshot
    def save_probe(*args, **kwargs):
        original_probe(*args, **kwargs)
        if persistent or save.call_count == 1:
            raise locked()
    def save_progress(task_id):
        current = tasks._task_store.snapshot(task_id)
        if current["success"] == 1 and (persistent or progress.call_count == 2):
            raise locked()
        original_progress(task_id)
    save = Mock(side_effect=save_probe)
    progress = Mock(side_effect=save_progress)
    report = Mock(side_effect=locked() if persistent else [locked(), None, None])
    monkeypatch.setattr(chatgpt_sync, "update_account_model_local_probe", save)
    monkeypatch.setattr(tasks, "_persist_task_snapshot", progress)
    monkeypatch.setattr(proxy_pool.proxy_pool, "report_success", report)
    snapshot = run_backfill(database, monkeypatch, count=2, probe=probe)
    assert snapshot["success"] == snapshot["registered"] == 2
    assert snapshot["status"] == "done" and not snapshot["errors"]
    assert probe.call_count == 2
    assert save.call_count == report.call_count == (6 if persistent else 3)
    assert progress.call_count == (6 if persistent else 5)
    if persistent:
        warnings = [line for line in snapshot["logs"] if "[WARN]" in line]
        for item in ("代理统计", "后置测活", "进度"):
            assert any(item in line for line in warnings)
    assert "致命错误" not in str(snapshot)
    persisted = tasks._get_persisted_task("batch")
    assert persisted["success"] == 2 and persisted["status"] == "done"
    with Session(database) as session:
        accounts = session.exec(select(db.AccountModel)).all()
        for account in accounts:
            extra = account.get_extra()
            assert extra["refresh_token"] == "fixture-rt" and account.status == "registered"
            assert ("chatgpt_local" in extra) != persistent
        assert session.exec(select(db.TaskLog.status)).all() == ["success", "success"]
    assert "sensitive" not in str(persisted) + capsys.readouterr().out


def test_terminal_write_can_be_repaired_after_failure(database, monkeypatch):
    store = tasks._task_store
    store.cleanup_threshold = store.max_finished_tasks = 0
    original = tasks._upsert_task_run
    def fail_final(snapshot):
        if snapshot["status"] == "done":
            raise locked()
        original(snapshot)
    monkeypatch.setattr(tasks, "_upsert_task_run", fail_final)
    snapshot = run_backfill(database, monkeypatch)
    assert snapshot["status"] == "done" and snapshot["success"] == 1
    assert "batch" in tasks._dirty_task_ids
    monkeypatch.setattr(tasks, "_upsert_task_run", original)
    tasks.flush_task_persistence()
    assert tasks._get_persisted_task("batch")["success"] == 1
    assert not tasks._dirty_task_ids


def test_core_commit_failure_does_not_claim_success(database, monkeypatch):
    save = Mock(side_effect=locked())
    probe = Mock()
    monkeypatch.setattr("services.chatgpt_rt_backfill.apply_backfill_result", save)
    snapshot = run_backfill(database, monkeypatch, probe=probe)
    assert snapshot["success"] == 0 and snapshot["error_count"] == 1
    assert save.call_count == 3
    probe.assert_not_called()
    assert "sensitive" not in str(snapshot)


def test_failure_and_raw_sql_parameters_are_redacted_everywhere(database, monkeypatch, capsys):
    def backfill(**kwargs):
        kwargs["log_fn"](f"request failed {locked()}")
        return BackfillResult(success=False, error_message=str(locked()))
    monkeypatch.setattr(proxy_pool.proxy_pool, "report_fail", Mock(side_effect=locked()))
    snapshot = run_backfill(database, monkeypatch, backfill=backfill)
    assert snapshot["error_count"] == 1 and "database is locked" in snapshot["errors"][0]
    with Session(database) as session:
        outputs = [session.exec(select(field)).all() for field in (
            db.TaskLog.error, db.TaskRunModel.errors_json, db.TaskRunLogModel.line, db.AccountModel.extra_json
        )]
    text = str(outputs) + str(snapshot) + capsys.readouterr().out
    assert "sample-user" not in text and "sensitive" not in text
    assert "proxy.invalid" in text
    multiple = redact_url_credentials(f"{PROXY} and {PROXY.replace('http:', 'socks5h:')}")
    assert multiple.count("***:***@") == 2 and "sensitive" not in multiple


def test_probe_write_rejects_rotated_credentials(database, monkeypatch):
    def rotate(source, proxy):
        with Session(database) as session:
            account = session.get(db.AccountModel, 1)
            account.set_extra({"refresh_token": "other-rt", "access_token": "other-at"})
            session.commit()
        return {"auth": {"http_status": 401}}
    snapshot = run_backfill(database, monkeypatch, probe=rotate)
    assert snapshot["success"] == 1 and "[WARN]" in str(snapshot)
    with Session(database) as session:
        account = session.get(db.AccountModel, 1)
        assert account.get_extra()["refresh_token"] == "other-rt"
        assert account.status == "registered"


def test_skip_after_commit_only_skips_probe(database, monkeypatch):
    def skip(**kwargs):
        kwargs["task_control"].request_skip_current()
        return BackfillResult(success=True, refresh_token="fixture-rt")
    probe = Mock()
    snapshot = run_backfill(database, monkeypatch, backfill=skip, probe=probe)
    probe.assert_not_called()
    assert snapshot["success"] == 1 and snapshot["skipped"] == 0


def test_historical_log_reads_mask_urls_without_rewriting_history(database):
    message = f"旧日志{PROXY}"
    with Session(database) as session:
        session.add(db.TaskLog(platform="fake", email="fixture", status="failed", error=message,
                               detail_json=json.dumps({"error": message})))
        for version in (0, 1):
            session.add(db.TaskRunModel(
                id=str(version), platform="fake", status="failed", logs_version=version, log_count=1,
                logs_json=json.dumps([message]) if version == 0 else "[]", error=message,
                errors_json=json.dumps([message]), meta_json=json.dumps({"reason": message}),
            ))
        session.add(db.TaskRunLogModel(task_id="1", sequence=0, line=message))
        session.commit()
    outputs = [tasks.get_logs(page=1, page_size=10), tasks._list_persisted_tasks()]
    for task_id in ("0", "1"):
        outputs.extend((tasks._get_task_snapshot(task_id), tasks._task_log_page(task_id)))
    for output in outputs:
        assert "sensitive" not in str(output) and "proxy.invalid" in str(output)
    with Session(database) as session:
        assert session.exec(select(db.TaskLog.error)).one() == message


def test_json_columns_mask_after_decoding_and_preserve_other_values(database):
    unsafe = 'http://fixture:a/"b?c#d@proxy.example:8899'
    masked = "http://***:***@proxy.example:8899"
    other = ["https://chatgpt.com", "alice@outlook.com", None, 12, True]
    meta = {"entries": [*other, {"proxy": unsafe}]}
    expected = {"entries": [*other, {"proxy": masked}]}
    with Session(database) as session:
        session.add(db.TaskRunModel(id="old", platform="test", logs_json=json.dumps([unsafe]),
                                    errors_json=json.dumps([unsafe]), meta_json=json.dumps(meta)))
        session.add(db.TaskLog(platform="test", email="mail@example.org", status="failed", detail_json=json.dumps(meta)))
        session.commit()
    tasks._save_task_log("test", "mail@example.org", "failed", error=None, detail=meta)
    tasks._task_store.create("new", platform="test", source="manual", total=1, meta=meta)
    tasks._persist_task_snapshot("new")
    with Session(database) as session:
        assert json.loads(session.get(db.TaskRunModel, "new").meta_json) == expected
        assert json.loads(session.get(db.TaskLog, 2).detail_json) == expected
    assert tasks._get_task_snapshot("new")["meta"] == expected
    assert all(item["meta"] == expected for item in tasks._list_persisted_tasks())
    snapshot = tasks._get_persisted_task("old")
    assert snapshot["meta"] == expected and snapshot["logs"] == snapshot["errors"] == [masked]
    assert tasks._task_log_page("old")["logs"] == [masked]
    for record in tasks.get_logs(page=1, page_size=10)["items"]:
        assert json.loads(record.detail_json) == expected
        assert record.error == ""


def test_log_flush_failure_after_commit_keeps_completed_batch_and_retries(database, monkeypatch):
    monkeypatch.setattr(tasks, "_log_writer_running", False)
    original = tasks._flush_task_logs
    def blocked():
        if tasks._task_store.snapshot("batch")["success"]:
            raise locked()
        original()
    monkeypatch.setattr(tasks, "_flush_task_logs", blocked)
    snapshot = run_backfill(database, monkeypatch)
    assert snapshot["status"] == "done" and snapshot["success"] == 1
    assert "[WARN]" in str(snapshot) and "sensitive" not in str(snapshot)
    monkeypatch.setattr(tasks, "_flush_task_logs", original)
    tasks.flush_task_persistence()
    assert tasks._get_persisted_task("batch")["logs"] == snapshot["logs"]


def test_prolonged_write_failure_bounds_pending_lines_and_preserves_cursor(database, monkeypatch, caplog):
    tasks._task_store.create("buffer", platform="fake", source="manual", total=1)
    tasks._persist_task_snapshot("buffer")
    with monkeypatch.context() as blocked:
        blocked.setattr(tasks, "_MAX_PENDING_LINES", 2)
        blocked.setattr(tasks, "_flush_task_logs", Mock(side_effect=locked()))
        blocked.setattr(db.time, "sleep", Mock())
        for index in range(5):
            tasks._log("buffer", f"entry-{index} {PROXY}")
        assert len(tasks._pending_log_lines) == 2
        assert "日志缓冲已满" in caplog.text and "sensitive" not in caplog.text
    tasks._log("buffer", "recovered")
    tasks.flush_task_persistence()
    assert tasks._get_persisted_task("buffer")["log_count"] == 3
    with Session(database) as session:
        assert session.exec(select(db.TaskRunLogModel.sequence).order_by(db.TaskRunLogModel.sequence)).all() == [0, 1, 2]


def test_failed_admission_releases_task_capacity_and_never_runs_job(database, monkeypatch):
    monkeypatch.setattr(tasks, "_task_admission_closed", False)
    monkeypatch.setattr(tasks, "_persist_task_snapshot", Mock(side_effect=locked()))
    monkeypatch.setattr(db.time, "sleep", Mock())
    with pytest.raises(OperationalError):
        tasks._create_task_record("new", tasks.RegisterTaskRequest(platform="chatgpt"), "manual")
    assert not tasks._task_store.has_active()
    assert tasks._task_store.snapshot("new")["status"] == "failed"
    assert "new" in tasks._dirty_task_ids


def test_account_commit_is_not_repeated_or_requeued_on_history_error(database, monkeypatch):
    from core.base_platform import Account
    from core.base_mailbox import MailboxAccount

    mailbox = Mock(_last_account=MailboxAccount(email="example@outlook.com"))
    platform = Mock(mailbox=mailbox)
    platform.register.return_value = Account(platform="chatgpt", email=mailbox._last_account.email, password="pw")
    monkeypatch.setattr("core.registry.get", lambda name: Mock(return_value=platform))
    monkeypatch.setattr("core.base_mailbox.create_mailbox", Mock(return_value=mailbox))
    monkeypatch.setattr(tasks, "_save_task_log", Mock(side_effect=locked()))
    monkeypatch.setattr(db.time, "sleep", Mock())
    monkeypatch.setattr(proxy_pool.proxy_pool, "report_fail", Mock())
    original = db.save_account
    def save(account):
        if writer.call_count == 1:
            raise locked()
        return original(account)
    writer = Mock(side_effect=save)
    monkeypatch.setattr(db, "save_account", writer)
    tasks._task_store.create("register", platform="chatgpt", source="manual", total=1)
    tasks._run_register("register", tasks.RegisterTaskRequest(platform="chatgpt", proxy=PROXY))
    snapshot = tasks._get_persisted_task("register")
    assert snapshot["success"] == 1 and not snapshot["errors"]
    assert "任务历史写入失败" in str(snapshot) and "sensitive" not in str(snapshot)
    assert writer.call_count == 2
    platform.register.assert_called_once()
    mailbox.requeue_account.assert_not_called()
    proxy_pool.proxy_pool.report_fail.assert_not_called()
    with Session(database) as session:
        assert session.exec(select(db.AccountModel.email)).all() == [mailbox._last_account.email]


def test_async_history_error_warns_without_replacing_result(database, monkeypatch):
    pending = Future()
    monkeypatch.setattr(tasks, "_save_task_log", Mock(return_value=pending))
    snapshot = run_backfill(database, monkeypatch)
    assert snapshot["success"] == 1
    pending.set_exception(locked())
    tasks.flush_task_persistence()
    saved = tasks._get_persisted_task("batch")
    assert saved["success"] == 1 and not saved["errors"]
    assert "[WARN] 任务历史写入失败" in str(saved) and "sensitive" not in str(saved)


def test_history_write_error_does_not_hide_backfill_reason(database, monkeypatch):
    monkeypatch.setattr(tasks, "_save_task_log", Mock(side_effect=locked()))
    failure = Mock(return_value=BackfillResult(success=False, error_message="原始失败"))
    result = run_backfill(database, monkeypatch, backfill=failure)
    assert result["errors"] == ["row-1@example.org: 原始失败"]
    assert "[WARN] 任务历史写入失败" in str(result) and "sensitive" not in str(result)


def test_history_write_error_preserves_skip(database, monkeypatch):
    monkeypatch.setattr(tasks, "_save_task_log", Mock(side_effect=locked()))
    monkeypatch.setattr("core.registry.get", Mock())
    record = tasks._task_store.create("skipped", platform="chatgpt", source="manual", total=1)
    record.control.request_skip_current()
    tasks._run_register(record.id, tasks.RegisterTaskRequest(platform="chatgpt"))
    snapshot = tasks._get_persisted_task(record.id)
    assert snapshot["skipped"] == 1 and snapshot["errors"] == []
    assert "[WARN] 任务历史写入失败" in str(snapshot)


def test_bind_retries_only_local_writes_and_keeps_success_on_history_failure(database, monkeypatch):
    from fastapi import BackgroundTasks
    from platforms.chatgpt.protocol.two_factor import TwoFactorBindResult
    from services import chatgpt_two_factor
    import asyncio

    with Session(database) as session:
        session.add(db.AccountModel(id=1, platform="chatgpt", email="user@example.org", password="pw"))
        session.commit()
    bind = Mock(return_value=TwoFactorBindResult(ok=True, secret="sample"))
    monkeypatch.setattr(chatgpt_two_factor, "bind_account_two_factor", bind)
    monkeypatch.setattr(tasks, "_save_task_log", Mock(side_effect=locked()))
    monkeypatch.setattr(db.time, "sleep", Mock())
    writes = {"INSERT INTO task_runs": 0, "UPDATE accounts": 0}
    def fail_first(connection, cursor, statement, params, context, many):
        for prefix in writes:
            if statement.startswith(prefix):
                writes[prefix] += 1
                if writes[prefix] == 1:
                    raise locked()
    event.listen(database, "before_cursor_execute", fail_first)
    background = BackgroundTasks()
    job = tasks._create_bind_2fa_task(tasks.Bind2faTaskRequest(account_ids=[1]), background)
    asyncio.run(background())
    assert list(writes.values()) == [2, 2]
    bind.assert_called_once()
    assert tasks._get_persisted_task(job["task_id"])["success"] == 1
    with Session(database) as session:
        assert session.get(db.AccountModel, 1).get_extra()["totp_secret"] == "sample"


def test_readers_see_pending_log_while_sqlite_commit_waits(database, monkeypatch):
    tasks._task_store.create("busy", platform="fake", source="manual", total=1)
    tasks._persist_task_snapshot("busy")
    entered = threading.Event()
    release = threading.Event()
    def block(connection, cursor, statement, params, context, many):
        if statement.startswith("INSERT INTO task_run_logs"):
            entered.set()
            assert release.wait(5)
    event.listen(database, "before_cursor_execute", block)
    monkeypatch.setattr(tasks, "_log_writer_running", False)
    with ThreadPoolExecutor(max_workers=2) as executor:
        writer = executor.submit(tasks._log, "busy", "first")
        try:
            assert entered.wait(2)
            reader = executor.submit(tasks._task_log_page, "busy")
            assert reader.result(timeout=1)["logs"][0].endswith("first")
            monkeypatch.setattr(tasks, "_log_writer_running", True)
            tasks._log("busy", "second")
        finally:
            release.set()
        writer.result(timeout=2)
    tasks.flush_task_persistence()
    assert [line.split()[-1] for line in tasks._get_persisted_task("busy")["logs"]] == ["first", "second"]
    assert tasks._log_pending_bytes == 0
