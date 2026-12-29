"""ChatGPT 账号与 CPA 的同步辅助逻辑。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlmodel import Session

from core.db import AccountModel, engine
from services.chatgpt_account_state import (
    apply_chatgpt_status_policy,
    apply_chatgpt_status_upgrade,
)

CPA_SYNC_NAME = "cpa"
SUB2API_SYNC_NAME = "sub2api"
CLIPROXY_SYNC_NAME = "cliproxyapi"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _utcnow_iso() -> str:
    return _utcnow().isoformat()


def _get_config_value(key: str, default: str = "") -> str:
    try:
        from core.config_store import config_store

        value = str(config_store.get(key, "") or "").strip()
        return value or default
    except Exception:
        return default


def _resolve_cliproxy_target(api_url: str | None = None, api_key: str | None = None) -> tuple[str | None, str | None]:
    resolved_url = (
        str(api_url or "").strip()
        or _get_config_value("cliproxyapi_base_url")
        or _get_config_value("cpa_api_url")
        or None
    )
    resolved_key = (
        str(api_key or "").strip()
        or _get_config_value("cliproxyapi_management_key")
        or _get_config_value("cpa_api_key")
        or None
    )
    return resolved_url, resolved_key


def _get_account_extra(account: Any) -> dict[str, Any]:
    if hasattr(account, "get_extra"):
        try:
            extra = account.get_extra()
            if isinstance(extra, dict):
                return extra
        except Exception:
            pass
    extra = getattr(account, "extra", {})
    return extra if isinstance(extra, dict) else {}


def _get_sync_state(extra_or_account: Any, sync_name: str) -> dict[str, Any]:
    extra = extra_or_account if isinstance(extra_or_account, dict) else _get_account_extra(extra_or_account)
    sync_statuses = extra.get("sync_statuses", {})
    if not isinstance(sync_statuses, dict):
        return {}
    state = sync_statuses.get(sync_name, {})
    return state if isinstance(state, dict) else {}


def get_cpa_sync_state(extra_or_account: Any) -> dict[str, Any]:
    return _get_sync_state(extra_or_account, CPA_SYNC_NAME)


def get_sub2api_sync_state(extra_or_account: Any) -> dict[str, Any]:
    return _get_sync_state(extra_or_account, SUB2API_SYNC_NAME)


def has_cpa_upload_success(extra_or_account: Any) -> bool:
    state = get_cpa_sync_state(extra_or_account)
    return bool(state.get("uploaded") or state.get("uploaded_at"))


def get_cliproxy_sync_state(extra_or_account: Any) -> dict[str, Any]:
    extra = extra_or_account if isinstance(extra_or_account, dict) else _get_account_extra(extra_or_account)
    sync_statuses = extra.get("sync_statuses", {})
    if not isinstance(sync_statuses, dict):
        return {}
    state = sync_statuses.get(CLIPROXY_SYNC_NAME, {})
    return state if isinstance(state, dict) else {}


def _record_sync_result(extra: dict[str, Any], sync_name: str, ok: bool, msg: str) -> dict[str, Any]:
    sync_statuses = extra.get("sync_statuses")
    if not isinstance(sync_statuses, dict):
        sync_statuses = {}

    state = sync_statuses.get(sync_name)
    if not isinstance(state, dict):
        state = {}

    now = _utcnow_iso()
    state["last_attempt_ok"] = bool(ok)
    state["last_message"] = msg
    state["last_attempt_at"] = now
    state["uploaded"] = bool(state.get("uploaded")) or bool(ok)
    if ok:
        state["uploaded_at"] = now

    sync_statuses[sync_name] = state
    extra["sync_statuses"] = sync_statuses
    return state


def record_cpa_sync_result(extra: dict[str, Any], ok: bool, msg: str) -> dict[str, Any]:
    return _record_sync_result(extra, CPA_SYNC_NAME, ok, msg)


def record_sub2api_sync_result(extra: dict[str, Any], ok: bool, msg: str) -> dict[str, Any]:
    return _record_sync_result(extra, SUB2API_SYNC_NAME, ok, msg)


def record_cliproxy_sync_result(extra: dict[str, Any], sync_result: dict[str, Any]) -> dict[str, Any]:
    sync_statuses = extra.get("sync_statuses")
    if not isinstance(sync_statuses, dict):
        sync_statuses = {}
    sync_statuses[CLIPROXY_SYNC_NAME] = dict(sync_result or {})
    extra["sync_statuses"] = sync_statuses
    return sync_statuses[CLIPROXY_SYNC_NAME]


def _pick_account_value(account: Any, extra: dict[str, Any], *keys: str, default: str = "") -> str:
    for key in keys:
        value = extra.get(key)
        if value:
            return str(value).strip()
        value = getattr(account, key, "")
        if value:
            return str(value).strip()
    return default


def build_chatgpt_sync_account(account: Any):
    extra = _get_account_extra(account)

    class _SyncAccount:
        pass

    obj = _SyncAccount()
    obj.email = getattr(account, "email", "")
    obj.user_id = getattr(account, "user_id", "")
    obj.access_token = _pick_account_value(account, extra, "access_token", "accessToken", "token")
    obj.refresh_token = _pick_account_value(account, extra, "refresh_token", "refreshToken")
    obj.id_token = _pick_account_value(account, extra, "id_token", "idToken")
    obj.session_token = _pick_account_value(account, extra, "session_token", "sessionToken")
    obj.client_id = _pick_account_value(
        account, extra, "client_id", "clientId", default="app_EMoamEEZ73f0CkXaXp7hrann"
    )
    obj.cookies = _pick_account_value(account, extra, "cookies")
    obj.extra = extra
    return obj


def upload_chatgpt_account_to_cpa(account: Any, api_url: str | None = None, api_key: str | None = None) -> tuple[bool, str]:
    try:
        sync_account = build_chatgpt_sync_account(account)
        if not getattr(sync_account, "access_token", ""):
            return False, "账号缺少 access_token"

        from platforms.chatgpt.cpa_upload import generate_token_json, upload_to_cpa

        token_data = generate_token_json(sync_account)
        return upload_to_cpa(token_data, api_url=api_url, api_key=api_key)
    except Exception as exc:
        return False, f"上传异常: {exc}"


def update_account_model_cpa_sync(
    account: AccountModel,
    ok: bool,
    msg: str,
    session: Session | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    extra = account.get_extra()
    state = record_cpa_sync_result(extra, ok, msg)
    account.set_extra(extra)
    account.updated_at = _utcnow()
    if session is not None:
        session.add(account)
        if commit:
            session.commit()
            session.refresh(account)
    return state


def update_account_model_sub2api_sync(
    account: AccountModel,
    ok: bool,
    msg: str,
    session: Session | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    extra = account.get_extra()
    state = record_sub2api_sync_result(extra, ok, msg)
    account.set_extra(extra)
    account.updated_at = _utcnow()
    if session is not None:
        session.add(account)
        if commit:
            session.commit()
            session.refresh(account)
    return state


def update_account_model_cliproxy_sync(
    account: AccountModel,
    sync_result: dict[str, Any],
    session: Session | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    extra = account.get_extra()
    state = record_cliproxy_sync_result(extra, sync_result)
    account.set_extra(extra)
    apply_chatgpt_status_policy(account, remote_sync=sync_result)
    account.updated_at = _utcnow()
    if session is not None:
        session.add(account)
        if commit:
            session.commit()
            session.refresh(account)
    return state


def _merge_account_credentials(target: AccountModel, source: Any) -> None:
    """把探测/刷新快照里的最新凭证合并到数据库账号。

    ``status_probe`` 会在本次请求里就地更新 duck-typed 快照；如果只保存
    ``chatgpt_local`` 状态，轮换后的 AT/RT 会在下一次从数据库读取时丢失。
    这里只写非空值，并同时兼容历史账号常见的 camelCase 字段。
    """
    source_extra = _get_account_extra(source)
    target_extra = target.get_extra()
    from services.chatgpt_account_purpose import web_access_token, mark_web_credentials_changed
    previous_token = web_access_token(target_extra, target.token)
    for canonical, keys in (
        ("access_token", ("access_token", "accessToken", "token")),
        ("refresh_token", ("refresh_token", "refreshToken")),
        ("id_token", ("id_token", "idToken")),
        ("session_token", ("session_token", "sessionToken")),
        ("client_id", ("client_id", "clientId")),
        ("cookies", ("cookies",)),
    ):
        value = _pick_account_value(source, source_extra, *keys)
        if value:
            target_extra[canonical] = value
            if canonical == "access_token":
                target.token = value
    mark_web_credentials_changed(target_extra, previous_token, web_access_token(target_extra, target.token))
    target.set_extra(target_extra)


def merge_account_credentials(account_id: int, source: Any) -> None:
    """把探测过程中轮换到内存快照里的凭证单独落库。

    用于“刷新成功、但随后测活抛异常”的场景：异常会跳出正常保存路径，若不单独
    提交，新 AT/RT 就丢了。只写非空值，不碰探测状态。
    """
    if source is None:
        return
    with Session(engine) as session:
        row = session.get(AccountModel, account_id)
        if row is None:
            return
        _merge_account_credentials(row, source)
        session.add(row)
        session.commit()


def update_account_model_local_probe(
    account: AccountModel,
    probe: dict[str, Any],
    session: Session | None = None,
    commit: bool = True,
    credential_source: Any | None = None,
    apply_status: bool = True,
    allow_status_downgrade: bool = True,
) -> dict[str, Any]:
    from services.chatgpt_team import build_probe_workspace_patch

    extra = account.get_extra()
    if credential_source is not None:
        _merge_account_credentials(account, credential_source)
        extra = account.get_extra()
    extra["chatgpt_local"] = probe
    extra.update(build_probe_workspace_patch(extra, probe))
    account.set_extra(extra)
    if apply_status:
        if allow_status_downgrade:
            apply_chatgpt_status_policy(account, local_probe=probe)
        else:
            apply_chatgpt_status_upgrade(account, local_probe=probe)
    account.updated_at = _utcnow()
    if session is not None:
        session.add(account)
        if commit:
            session.commit()
            session.refresh(account)
    return probe


def persist_cpa_sync_result(account: Any, ok: bool, msg: str) -> None:
    if isinstance(account, AccountModel) and account.id is not None:
        with Session(engine) as session:
            row = session.get(AccountModel, account.id)
            if row:
                update_account_model_cpa_sync(row, ok, msg, session=session, commit=True)
                return

    extra = getattr(account, "extra", None)
    if isinstance(extra, dict):
        record_cpa_sync_result(extra, ok, msg)


def persist_sub2api_sync_result(account: Any, ok: bool, msg: str) -> None:
    if isinstance(account, AccountModel) and account.id is not None:
        with Session(engine) as session:
            row = session.get(AccountModel, account.id)
            if row:
                update_account_model_sub2api_sync(row, ok, msg, session=session, commit=True)
                return

    extra = getattr(account, "extra", None)
    if isinstance(extra, dict):
        record_sub2api_sync_result(extra, ok, msg)


def upload_account_model_to_cpa(
    account: AccountModel,
    session: Session | None = None,
    api_url: str | None = None,
    api_key: str | None = None,
    commit: bool = True,
) -> tuple[bool, str]:
    ok, msg = upload_chatgpt_account_to_cpa(account, api_url=api_url, api_key=api_key)
    update_account_model_cpa_sync(account, ok, msg, session=session, commit=commit)
    return ok, msg


def _remote_auth_missing(sync_result: dict[str, Any]) -> bool:
    if not isinstance(sync_result, dict):
        return True
    remote_state = str(sync_result.get("remote_state") or "").strip().lower()
    if remote_state == "not_found":
        return True
    return not bool(sync_result.get("uploaded"))


def _local_probe_uploadable(probe: dict[str, Any]) -> bool:
    auth = probe.get("auth") if isinstance(probe.get("auth"), dict) else {}
    return str(auth.get("state") or "").strip() == "access_token_valid"


def _remote_state_label(sync_result: dict[str, Any]) -> str:
    value = str(sync_result.get("remote_state") or sync_result.get("status") or "").strip()
    return value or "unknown"


def backfill_chatgpt_account_to_cpa(
    account: AccountModel,
    *,
    session: Session | None = None,
    api_url: str | None = None,
    api_key: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    from platforms.chatgpt.status_probe import probe_local_chatgpt_status
    from services.cliproxyapi_sync import sync_chatgpt_cliproxyapi_status

    api_url, api_key = _resolve_cliproxy_target(api_url=api_url, api_key=api_key)
    results: list[dict[str, Any]] = []
    cached_sync = get_cliproxy_sync_state(account)
    initial_sync = cached_sync if cached_sync else {}
    used_cached_sync = bool(cached_sync) and str(cached_sync.get("remote_state") or "").strip().lower() != "unreachable"

    if not used_cached_sync:
        sync_account = build_chatgpt_sync_account(account)
        initial_sync = sync_chatgpt_cliproxyapi_status(sync_account, api_url=api_url, api_key=api_key)
        update_account_model_cliproxy_sync(account, initial_sync, session=session, commit=False)

    remote_state = str(initial_sync.get("remote_state") or "").strip().lower()
    if remote_state == "unreachable":
        msg = initial_sync.get("message") or "CLIProxyAPI 无法连接"
        results.append({"name": "CLIProxyAPI 同步", "ok": False, "msg": msg})
        if session is not None and commit:
            session.commit()
            session.refresh(account)
        return {"ok": False, "uploaded": False, "skipped": False, "message": msg, "results": results}

    if not _remote_auth_missing(initial_sync):
        msg = f"远端已存在 ({_remote_state_label(initial_sync)})，跳过上传"
        results.append({"name": "CLIProxyAPI 同步", "ok": True, "msg": msg})
        if session is not None and commit:
            session.commit()
            session.refresh(account)
        return {"ok": True, "uploaded": False, "skipped": True, "message": msg, "results": results}

    sync_account = build_chatgpt_sync_account(account)
    probe = probe_local_chatgpt_status(sync_account, proxy=None)
    update_account_model_local_probe(
        account,
        probe,
        session=session,
        commit=False,
        credential_source=sync_account,
    )
    if not _local_probe_uploadable(probe):
        auth = probe.get("auth") if isinstance(probe.get("auth"), dict) else {}
        msg = auth.get("message") or f"本地状态不可上传: {auth.get('state') or 'unknown'}"
        results.append({"name": "本地状态探测", "ok": False, "msg": msg})
        if session is not None and commit:
            session.commit()
            session.refresh(account)
        return {"ok": False, "uploaded": False, "skipped": False, "message": msg, "results": results}

    ok, msg = upload_account_model_to_cpa(account, session=session, api_url=api_url, api_key=api_key, commit=False)
    results.append({"name": "CLIProxyAPI 上传", "ok": ok, "msg": msg})
    if not ok:
        if session is not None and commit:
            session.commit()
            session.refresh(account)
        return {"ok": False, "uploaded": False, "skipped": False, "message": msg, "results": results}

    verified_sync = sync_chatgpt_cliproxyapi_status(build_chatgpt_sync_account(account), api_url=api_url, api_key=api_key)
    update_account_model_cliproxy_sync(account, verified_sync, session=session, commit=False)
    if _remote_auth_missing(verified_sync):
        verify_msg = verified_sync.get("message") or "上传后远端仍未发现 auth-file"
        results.append({"name": "CLIProxyAPI 复核", "ok": False, "msg": verify_msg})
        if session is not None and commit:
            session.commit()
            session.refresh(account)
        return {"ok": False, "uploaded": False, "skipped": False, "message": verify_msg, "results": results}

    verify_msg = f"补传完成，远端状态={_remote_state_label(verified_sync)}"
    results.append({"name": "CLIProxyAPI 复核", "ok": True, "msg": verify_msg})
    if session is not None and commit:
        session.commit()
        session.refresh(account)
    return {"ok": True, "uploaded": True, "skipped": False, "message": verify_msg, "results": results}
