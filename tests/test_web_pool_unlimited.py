"""Zero-count policies and result presentation, fully isolated/offline."""
import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import BackgroundTasks, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from api import chatgpt_web_pool as api, tasks
from core import db
from core.task_runtime import FatalPoolRegisterError, NonRetryableRegisterError, RegisterTaskControl, RegisterTaskStore, StopTaskRequested
from services import chatgpt_web_pool as pool, web_pool_events as events


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    for module in (pool, tasks, db): monkeypatch.setattr(module, 'engine', engine)
    saved = {events.SECRET_KEY: 'test-key'}
    monkeypatch.setattr(pool.config_store, 'get', lambda key, default='': saved.get(key, default))
    monkeypatch.setattr(pool.config_store, 'get_all', lambda: dict(saved))
    monkeypatch.setattr(pool.config_store, 'set_many', saved.update)
    monkeypatch.setattr(tasks, '_task_store', RegisterTaskStore())
    monkeypatch.setattr(tasks, '_save_task_log', Mock())
    monkeypatch.setattr(tasks, '_task_admission_closed', False)
    monkeypatch.setattr(events, 'wake', Mock())
    monkeypatch.setattr(pool.requests.Session, 'request', Mock(side_effect=AssertionError('real network forbidden')))
    # Virtual pacing lets unlimited loops prove >100 attempts without real sleep.
    clock = SimpleNamespace(now=0.0, waits=[])
    def wait(seconds): clock.waits.append(seconds); clock.now += seconds
    monkeypatch.setattr(pool, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(pool, 'threading', SimpleNamespace(Event=lambda: SimpleNamespace(wait=wait)))
    monkeypatch.setattr(pool.WebPoolClient, 'snapshot', Mock(return_value=snapshot(0)))
    yield SimpleNamespace(saved=saved, clock=clock)
    engine.dispose()


def settings(**changes):
    return pool.WebPoolSettings(**{'base_url':'https://pool.invalid', 'admin_token':'test-admin',
        'max_attempts_per_run':0,'max_consecutive_failures':0,'daily_registration_limit':0,'delay_seconds':0,**changes})


def snapshot(value):
    return pool.summarize([{'status':'正常','quota':value}] if value else [])


def run(cfg=None, register=None, control=None, should_continue=None, progress=None):
    return pool.replenish(cfg or settings(), control=control or RegisterTaskControl(),
        register=register or Mock(return_value=None), should_continue=should_continue or (lambda:True),
        log=lambda _:None, progress=progress or (lambda _:None))


@pytest.mark.parametrize('attempts,failures',[(0,0),(0,3),(5,0)])
def test_zero_policy_round_trips_without_default_substitution(attempts, failures):
    cfg=settings(max_attempts_per_run=attempts,max_consecutive_failures=failures)
    pool.save_settings(cfg)
    assert pool.WebPoolSettings.from_store()==cfg
    assert pool.WebPoolSettings().max_attempts_per_run==5
    assert pool.WebPoolSettings().max_consecutive_failures==3


@pytest.mark.parametrize('key,value', [('max_attempts_per_run',-1),('max_attempts_per_run',101),('max_consecutive_failures',-1),('max_consecutive_failures',11)])
def test_invalid_bounds_still_rejected(key,value):
    with pytest.raises(ValueError):settings(**{key:value})


def test_unlimited_attempts_still_stops_at_nonzero_consecutive_limit():
    register=Mock(return_value=None)
    result=run(settings(max_consecutive_failures=3),register)
    assert result.attempts==result.registrations==register.call_count==3
    assert '连续失败' in result.reason


def test_non_retryable_error_stops_immediately_even_with_three_zero_limits(isolated):
    register = Mock(side_effect=[FatalPoolRegisterError("配置错误"), AssertionError("retried")])
    result = run(settings(delay_seconds=5), register)
    assert result.non_retryable and "配置错误" in result.reason
    assert result.attempts == register.call_count == 1
    assert result.registrations == pool.daily_used() == 0
    assert result.error_count == 1 and isolated.clock.waits == []


def test_webhook_empty_pool_propagates_to_parent_then_recovers_on_next_schedule(isolated, monkeypatch):
    from platforms.chatgpt.plugin import ChatGPTPlatform
    from platforms.chatgpt.protocol import AuthFlow

    config = settings(enabled=True, delay_seconds=5)
    pool.save_settings(config)
    isolated.saved.update(mail_provider="microsoft", mail_import_source="outlook")
    monkeypatch.setattr("core.registry.get", lambda name: ChatGPTPlatform)
    monkeypatch.setattr("core.proxy_pool.proxy_pool.get_next", lambda: "http://localhost:1122")
    fail_proxy = Mock()
    monkeypatch.setattr("core.proxy_pool.proxy_pool.report_fail", fail_proxy)
    monkeypatch.setattr(tasks, "_save_task_log", Mock(side_effect=RuntimeError("history unavailable")))
    monkeypatch.setattr("platforms.chatgpt.protocol.auth_flow.create_http_session", Mock())
    check = Mock(return_value=True)
    warmup = Mock(return_value=False)
    monkeypatch.setattr(AuthFlow, "check_proxy", check)
    monkeypatch.setattr(AuthFlow, "warmup", warmup)
    monkeypatch.setattr(pool.WebPoolClient, "snapshot", Mock(side_effect=[snapshot(0), snapshot(0), snapshot(101)]))
    events.accept(config)
    state = events._load()
    state["refill_latched"] = True
    events._save(state)
    background = BackgroundTasks()
    parent_id = api.dispatch_pending_trigger(background_tasks=background)["task_id"]
    events.accept(config, event_id="during")
    asyncio.run(background())
    parent = tasks._get_persisted_task(parent_id)
    assert parent["status"] == "failed" and parent["meta"]["outcome"] == "non_retryable"
    assert parent["meta"]["refill_latched"]
    assert parent["meta"]["registrations"] == pool.daily_used() == 0
    assert parent["registered"] == parent["error_count"] == 1
    assert "没有可用邮箱" in parent["meta"]["reason"]
    assert any("已中止" in line for line in parent["logs"])
    child_id, = parent["meta"]["child_task_ids"]
    child = tasks._get_persisted_task(child_id)
    assert child["meta"]["non_retryable"]
    assert child["meta"]["fatal_reason"] in parent["meta"]["reason"]
    assert isolated.clock.waits == []
    check.assert_not_called()
    warmup.assert_not_called()
    fail_proxy.assert_not_called()
    state = events.status()
    assert state["status"] == "paused" and not state["pending"] and not state["active_task_id"]
    events.accept(config, event_id="later")
    assert events.status()["reason"] == state["reason"]
    assert events.pending_state(config, now=state["last_finished_at"] + 299) is None
    assert events.pending_state(config, now=state["last_finished_at"] + 301)
    with Session(db.engine) as session:
        session.add(db.OutlookAccountModel(email="fresh@outlook.com", password="fixture"))
        session.commit()
    background = BackgroundTasks()
    next_id = api.enqueue(trigger="schedule", background_tasks=background)["task_id"]
    asyncio.run(background())
    check.assert_called_once()
    warmup.assert_called_once()
    assert tasks._get_persisted_task(next_id)["status"] == "done"
    assert events.status()["next_attempt_at"] == 0 and events.status()["pending"]
    with Session(db.engine) as session:
        assert session.get(db.OutlookAccountModel, 1).status == "available"


def test_recovered_webhook_failure_cannot_start_a_new_retry_series():
    config = settings(enabled=True)
    pool.save_settings(config)
    events.accept(config)
    assert events.claim("blocked", config)
    tasks._task_store.create("blocked", platform="chatgpt", total=0, source=pool.SOURCE,
                             meta={"non_retryable": True, "reason": "邮箱已耗尽"})
    tasks._task_store.finish("blocked", status="failed", success=0, skipped=0, errors=["邮箱已耗尽"])
    assert not api.dispatch_pending_trigger()["triggered"]
    assert not events.status()["pending"]
    assert events.status()["reason"] == "邮箱已耗尽"


def test_late_skip_does_not_hide_fatal_child_result(monkeypatch):
    parent = tasks._task_store.create("parent", platform="chatgpt", source=pool.SOURCE, total=0)
    def fail_and_skip(child_id, request, task_control):
        tasks._task_store.update_meta(child_id, {"non_retryable": True, "fatal_reason": "邮箱池耗尽"})
        tasks._task_store.finish(child_id, status="done", success=0, skipped=0, errors=["邮箱池耗尽"])
        task_control.request_skip_current()
    monkeypatch.setattr(tasks, "_run_register", fail_and_skip)
    with pytest.raises(FatalPoolRegisterError, match="邮箱池耗尽"):
        api._register_one(parent.id, settings(), parent.control)


@pytest.mark.parametrize("trigger", ["schedule", "manual"])
def test_fatal_run_prevents_immediate_webhook_reentry_and_allows_manual_recovery(monkeypatch, trigger):
    config = settings(enabled=True)
    pool.save_settings(config)
    events.accept(config, event_id="before")
    register = Mock(side_effect=[FatalPoolRegisterError("邮箱已耗尽"), AssertionError("retried")])
    monkeypatch.setattr(api, "_register_one", register)
    background = BackgroundTasks()
    api.enqueue(trigger=trigger, background_tasks=background)
    asyncio.run(background())
    assert not events.status()["pending"]
    events.accept(config, event_id="after")
    assert "邮箱已耗尽" in events.status()["reason"]
    assert not api.dispatch_pending_trigger(background_tasks=BackgroundTasks())["triggered"]
    assert register.call_count == 1
    monkeypatch.setattr(pool.WebPoolClient, "snapshot", Mock(return_value=snapshot(100)))
    background = BackgroundTasks()
    next_run = api.enqueue(trigger="manual", background_tasks=background)
    asyncio.run(background())
    assert tasks._get_persisted_task(next_run["task_id"])["status"] == "done"
    assert events.pending_state(config)["status"] == "pending"
    assert events.status()["next_attempt_at"] == 0


@pytest.mark.parametrize("failure", ["phone", "missing_token", "late_missing_token"])
def test_single_account_failure_penalizes_proxy_and_reaches_normal_limit(isolated, monkeypatch, failure):
    from platforms.chatgpt.plugin import ChatGPTPlatform
    from platforms.chatgpt.protocol.auth_flow import AuthFlow, PhoneVerificationRequiredError
    from core.base_mailbox import OutlookMailbox

    config = settings(enabled=True, max_consecutive_failures=2)
    pool.save_settings(config)
    isolated.saved.update(mail_provider="microsoft", mail_import_source="outlook")
    with Session(db.engine) as session:
        for index in range(2):
            session.add(db.OutlookAccountModel(email=f"fresh{index}@outlook.com", password="fixture"))
        session.commit()
    proxies = ["http://first.invalid:1234", "http://second.invalid:1234"]
    report = Mock()
    monkeypatch.setattr("core.registry.get", lambda name: ChatGPTPlatform)
    monkeypatch.setattr("core.proxy_pool.proxy_pool.get_next", Mock(side_effect=proxies))
    monkeypatch.setattr("core.proxy_pool.proxy_pool.report_fail", report)
    monkeypatch.setattr("platforms.chatgpt.protocol.auth_flow.create_http_session", Mock())
    monkeypatch.setattr(OutlookMailbox, "get_current_ids", Mock(return_value=set()))
    def attempt(flow, provider):
        provider.preflight()
        flow.result.email = provider.create_mailbox()
        if failure == "phone":
            raise PhoneVerificationRequiredError()
        if failure == "late_missing_token":
            flow.result.session_token = "temporary"
            raise RuntimeError("late failure")
        return flow.result
    monkeypatch.setattr(AuthFlow, "run_register", attempt)
    background = BackgroundTasks()
    parent_id = api.enqueue(trigger="schedule", background_tasks=background)["task_id"]
    asyncio.run(background())
    parent = tasks._get_persisted_task(parent_id)
    assert parent["meta"]["outcome"] == "failed" and "连续失败" in parent["meta"]["reason"]
    assert parent["error_count"] == pool.daily_used() == 2
    assert [call.args[0] for call in report.call_args_list] == proxies
    assert events.status()["status"] == "idle"
    for child_id in parent["meta"]["child_task_ids"]:
        child = tasks._get_persisted_task(child_id)
        assert not child["meta"].get("non_retryable")
        assert ("phone challenge" if failure == "phone" else "access_token") in child["errors"][0]
    with Session(db.engine) as session:
        assert [session.get(db.OutlookAccountModel, index).status for index in (1, 2)] == ["failed", "failed"]


def test_single_nonretryable_callback_does_not_open_pool_circuit():
    result = run(settings(max_consecutive_failures=2), Mock(side_effect=NonRetryableRegisterError("单号缺 AT")))
    assert result.attempts == result.registrations == result.error_count == 2
    assert not result.non_retryable


def test_empty_pool_refund_preserves_prior_usage_and_new_utc_day(monkeypatch, isolated):
    config = settings(daily_registration_limit=2)
    assert pool.reserve_registration(config)
    result = run(config, Mock(side_effect=FatalPoolRegisterError("空池")))
    assert result.non_retryable and pool.daily_used() == 1
    def next_day(*args):
        monkeypatch.setattr(pool, "today", lambda: "2030-01-01")
        assert pool.reserve_registration(config)
        raise FatalPoolRegisterError("空池")
    assert run(config, next_day).non_retryable
    assert pool.daily_used() == 1


@pytest.mark.parametrize("trigger", ["schedule", "manual", "webhook"])
def test_cooldown_survives_exhausted_final_snapshot_retries(monkeypatch, trigger):
    config = settings(enabled=True)
    pool.save_settings(config)
    events.accept(config)
    monkeypatch.setattr(tasks, "_log_writer_running", True)
    monkeypatch.setattr(api, "_register_one", Mock(side_effect=FatalPoolRegisterError("空池")))
    monkeypatch.setattr(db.time, "sleep", Mock())
    original = tasks._persist_task_snapshot
    counts = {"pending": 0, "running": 0, "failed": 0}
    def persist(task_id):
        state = tasks._task_store.snapshot(task_id)["status"]
        counts[state] += 1
        if state == "failed" or counts[state] == 1:
            raise sqlite3.OperationalError("database is locked")
        original(task_id)
    monkeypatch.setattr(tasks, "_persist_task_snapshot", persist)
    background = BackgroundTasks()
    if trigger == "webhook":
        job = api.dispatch_pending_trigger(background_tasks=background)
    else:
        job = api.enqueue(trigger=trigger, background_tasks=background)
    asyncio.run(background())
    assert counts == {"pending": 2, "running": 2, "failed": 3}
    assert job["task_id"] in tasks._dirty_task_ids
    assert events.status()["status"] == "paused" and "空池" in events.status()["reason"]
    monkeypatch.setattr(tasks, "_persist_task_snapshot", original)
    tasks.flush_task_persistence()
    assert tasks._get_persisted_task(job["task_id"])["meta"]["non_retryable"]


def test_unlimited_failures_still_stops_at_finite_attempt_limit():
    register=Mock(return_value=None)
    result=run(settings(max_attempts_per_run=8),register)
    assert result.attempts==result.registrations==register.call_count==8
    assert '每轮' in result.reason


def test_both_unlimited_run_past_hundred_without_hidden_count_cap(isolated):
    register=Mock(return_value=None)
    result=run(settings(daily_registration_limit=125),register=register)
    assert result.attempts==result.registrations==125
    assert result.budget_exhausted
    assert pool.daily_used()==125
    assert result.error_count==125 and len(result.errors)==100
    assert isolated.clock.now>=124


def test_all_three_zero_keep_running_until_user_stops(isolated):
    control=RegisterTaskControl();register=Mock(return_value=None)
    latest=[]
    def progress(result):
        latest[:] = [result]
        if result.registrations == 125 and result.error_count == 125:
            control.request_stop()
    with pytest.raises(StopTaskRequested):
        run(settings(),register=register,control=control,progress=progress)
    assert register.call_count == 125
    assert pool.daily_used() == 125
    assert latest[0].error_count == 125 and len(latest[0].errors) == 100


def test_unlimited_counts_recheck_target_even_after_failed_registration(monkeypatch):
    register=Mock(return_value=None)
    monkeypatch.setattr(pool.WebPoolClient,'snapshot',lambda _:snapshot(100 if register.call_count>=4 else 0))
    result=run(register=register)
    assert result.registrations==4
    assert result.snapshot['remaining_quota']==100
    assert '达到目标' in result.reason


def test_unlimited_counts_keep_daily_budget_reservation():
    register=Mock(return_value=None)
    result=run(settings(daily_registration_limit=3),register)
    assert register.call_count==result.registrations==result.attempts==3
    assert result.budget_exhausted
    assert pool.daily_used()==3


def test_unchanged_snapshot_is_coalesced_but_each_attempt_rechecks_and_reserves(monkeypatch, isolated):
    save = Mock(wraps=pool.remember_snapshot)
    monkeypatch.setattr(pool, "remember_snapshot", save)
    measure = Mock(side_effect=lambda: snapshot(10 if isolated.clock.now >= 65 else 0))
    monkeypatch.setattr(pool.WebPoolClient, "snapshot", measure)
    result = run(settings(delay_seconds=5, max_attempts_per_run=15))
    assert result.registrations == pool.daily_used() == measure.call_count == 15
    assert save.call_count == 3
    assert pool.last_snapshot(settings())["remaining_quota"] == 10


def test_parent_progress_updates_in_memory_and_flushes_on_completion(monkeypatch):
    config = settings()
    pool.save_settings(config)
    monkeypatch.setattr(tasks, "_log_writer_running", True)
    persist = Mock(wraps=tasks._persist_task_snapshot)
    monkeypatch.setattr(tasks, "_persist_task_snapshot", persist)
    def replenish(config, **kwargs):
        value = pool.PoolRunResult(attempts=3, registrations=3, snapshot=snapshot(100), reason="已达标")
        for _ in range(10):
            kwargs["progress"](value)
        active, = tasks._task_store.list_snapshots()
        assert active["registered"] == 3
        assert active["id"] in tasks._dirty_task_ids
        return value
    monkeypatch.setattr(pool, "replenish", replenish)
    background = BackgroundTasks()
    parent = api.enqueue(trigger="manual", background_tasks=background)["task_id"]
    asyncio.run(background())
    assert persist.call_count == 3
    assert tasks._get_persisted_task(parent)["registered"] == 3
    assert parent not in tasks._dirty_task_ids


def test_stop_during_retry_pacing_prevents_next_attempt(isolated):
    control=RegisterTaskControl();register=Mock(return_value=None)
    original_wait=lambda seconds: setattr(isolated.clock,'now',isolated.clock.now+seconds)
    def wait(seconds): original_wait(seconds);control.request_stop()
    pool.threading.Event=lambda:SimpleNamespace(wait=wait)
    with pytest.raises(StopTaskRequested):run(register=register,control=control)
    assert register.call_count==1


def test_config_change_stops_before_next_attempt_without_using_budget():
    register=Mock(return_value=None)
    # Existing non-raising end-of-run path remains compatible for a zero delay finite run.
    with pytest.raises(StopTaskRequested):run(register=register,should_continue=lambda:register.call_count<1)
    assert register.call_count==pool.daily_used()==1


def test_unknown_quota_prevents_registration_even_all_limits_zero(monkeypatch):
    monkeypatch.setattr(pool.WebPoolClient,'snapshot',Mock(return_value={**snapshot(0),'remaining_quota':None,'quota_known':False}))
    register=Mock()
    with pytest.raises(pool.QuotaUnavailable):run(register=register)
    register.assert_not_called();assert pool.daily_used()==0


def test_known_quota_floor_reaches_target_despite_unknown_accounts(monkeypatch):
    unknown={**snapshot(0),'remaining_quota':None,'known_remaining_quota':120,
             'quota_known':False,'unknown_quota_accounts':2,'available_accounts':3}
    monkeypatch.setattr(pool.WebPoolClient,'snapshot',Mock(return_value=unknown))
    register=Mock()
    result=run(settings(target_value=100),register=register)
    assert result.attempts==result.registrations==0
    assert not result.refill_started
    assert result.snapshot['known_remaining_quota']==120
    register.assert_not_called();assert pool.daily_used()==0


def test_known_quota_floor_only_short_circuits_thresholds_it_confirms():
    unknown={**snapshot(0),'remaining_quota':None,'known_remaining_quota':80,
             'quota_known':False,'unknown_quota_accounts':1}
    config=settings(target_mode='quota',target_value=100,refill_below=80)
    assert not pool.should_start_refill(config,unknown)
    with pytest.raises(pool.QuotaUnavailable):
        pool.target_reached(config,unknown)
    with pytest.raises(pool.QuotaUnavailable):
        pool.should_start_refill(config,{**unknown,'known_remaining_quota':79})
    assert pool.target_reached(config,{**unknown,'known_remaining_quota':100})


def test_remote_error_breaks_instead_of_becoming_infinite_retry(monkeypatch):
    monkeypatch.setattr(pool.WebPoolClient,'snapshot',Mock(side_effect=pool.PoolError('HTTP 503')))
    register=Mock()
    with pytest.raises(pool.PoolError):run(register=register)
    register.assert_not_called();assert pool.daily_used()==0


def client():
    app=FastAPI();app.include_router(api.router);app.include_router(tasks.router)
    return TestClient(app)


def test_api_zero_config_requires_fee_confirmation_when_enabled(monkeypatch):
    monkeypatch.setattr('core.scheduler.scheduler.trigger_web_pool_now',Mock())
    assert client().put('/chatgpt-web-pool/config',json={'config':settings(enabled=True).model_dump()}).status_code==400
    response=client().put('/chatgpt-web-pool/config',json={'config':settings(enabled=True).model_dump(),'confirm_registration':True})
    assert response.status_code==200
    assert response.json()['config']['max_attempts_per_run']==0
    assert response.json()['config']['max_consecutive_failures']==0


def test_queued_unlimited_task_keeps_zero_total_and_explicit_metadata():
    pool.save_settings(settings())
    response=api.enqueue(trigger='manual',background_tasks=BackgroundTasks())
    state=tasks._get_task_snapshot(response['task_id'])
    assert state['total']==0 and state['progress']=='0/不限'
    assert state['meta']['attempt_limit_unlimited']
    assert state['meta']['settings']['max_attempts_per_run']==0


def test_ended_unlimited_task_is_not_reported_as_zero_attempts(monkeypatch):
    cfg=settings();pool.save_settings(cfg)
    def replenish(_settings,**kwargs):
        value=pool.PoolRunResult(attempts=7,registrations=7,success=7,snapshot=snapshot(100),reason='达到目标')
        kwargs['progress'](value);return value
    monkeypatch.setattr(pool,'replenish',replenish)
    bg=BackgroundTasks();task=api.enqueue(trigger='manual',background_tasks=bg);asyncio.run(bg())
    state=tasks._get_task_snapshot(task['task_id'])
    assert state['status']=='done' and state['registered']==7
    assert state['total']==0 and state['progress']=='7/不限'


def test_quota_unknown_has_snapshot_and_explanatory_outcome_not_failed(monkeypatch):
    cfg=settings();pool.save_settings(cfg)
    unknown={**snapshot(0),'remaining_quota':None,'quota_known':False,'unknown_quota_accounts':47}
    monkeypatch.setattr(pool.WebPoolClient,'snapshot',Mock(return_value=unknown))
    response=client().post('/chatgpt-web-pool/run',json={'confirm_registration':True})
    state=tasks._get_task_snapshot(response.json()['task_id'])
    assert state['status']=='done' and state['meta']['outcome']=='quota_unknown'
    assert state['meta']['snapshot']['unknown_quota_accounts']==47
    assert state['registered']==state['success']==state['error_count']==0
    assert state['errors']==[]


def test_webhook_unknown_quota_does_not_self_retry_or_count_failure(monkeypatch):
    cfg=settings(enabled=True);pool.save_settings(cfg);events.accept(cfg)
    monkeypatch.setattr(pool.WebPoolClient,'snapshot',Mock(return_value={**snapshot(0),'remaining_quota':None,'quota_known':False}))
    bg=BackgroundTasks();result=api.dispatch_pending_trigger(background_tasks=bg);asyncio.run(bg())
    assert result['triggered']
    state=events.status();assert not state['pending'] and not state['active_task_id']
    assert state['status']=='paused' and state['failure_runs']==0


def test_bounded_error_tail_preserves_actual_error_count_in_runtime_and_db(monkeypatch):
    cfg=settings();pool.save_settings(cfg)
    def replenish(_settings,**kwargs):
        value=pool.PoolRunResult(attempts=125,registrations=125,snapshot=snapshot(0),reason='停止')
        for i in range(125):value.add_error(str(i))
        kwargs['progress'](value)
        active=next(item for item in tasks._task_store.list_snapshots() if item['source']==pool.SOURCE)
        assert active['error_count']==125
        return value
    monkeypatch.setattr(pool,'replenish',replenish)
    bg=BackgroundTasks();task=api.enqueue(trigger='manual',background_tasks=bg);asyncio.run(bg())
    state=tasks._get_task_snapshot(task['task_id'])
    assert len(state['errors'])==100 and state['error_count']==125
    summary=tasks._list_persisted_tasks(source=pool.SOURCE)[0]
    assert summary['error_count']==125 and summary['errors']==[]
    tasks._task_store.remove(task['task_id'])
    assert tasks._get_task_snapshot(task['task_id'])['error_count']==125
