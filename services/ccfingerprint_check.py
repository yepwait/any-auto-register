"""Per-account downgrade check backed by the vendored ccfingerprint tasks.

ccfingerprint normally talks to an OpenAI-compatible endpoint. ChatGPT account
credentials do not expose such an endpoint, so this module uses the upstream
"paste-in sheet" mode: build the deterministic task sheet locally, send it to
the account's Codex Responses endpoint, then grade the reply locally. That keeps
every verdict attributable to one account instead of a shared relay.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import math
import secrets
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any, Optional

from curl_cffi import requests as cffi_requests

from platforms.chatgpt.status_probe import CODEX_USER_AGENT, _decode_jwt_payload

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_PATH = ROOT / "vendor" / "ccfingerprint" / "bridge.mjs"
DEFAULT_CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
DEFAULT_MODEL = "gpt-5.5"
DEFAULT_LEVEL = "quick"
DEFAULT_TIMEOUT_SECONDS = 300
DEFAULT_MAX_OUTPUT_TOKENS = 12000
DEFAULT_REASONING_EFFORT = "medium"
DEFAULT_MIN_ANSWERED_RATIO = 0.5

QUALITY_DEGRADED = "degraded"
QUALITY_NORMAL = "normal"
QUALITY_RATE_LIMITED = "rate_limited"
QUALITY_BOTH = "both"

RATE_LIMIT_MARKERS = (
    "our servers are currently overloaded",
    "servers are currently overloaded",
    "currently overloaded",
    "rate limit",
    "rate_limit",
    "rate-limit",
    "too many requests",
    "usage_limit_reached",
    "usage limit reached",
    "try again later",
)


class CcfpError(RuntimeError):
    """A safe-to-log failure. Never include tokens or response bodies."""


class CcfpAuthError(CcfpError):
    """The access token was rejected and a refresh may rescue the check."""


class CcfpRateLimitError(CcfpError):
    """The Codex endpoint rejected this account because of rate limiting."""


@dataclass(frozen=True)
class CcfpBatch:
    """One generated task sheet shared by every account in a batch."""

    seed: int
    level: str
    model: str
    sheet_text: str
    task_count: int
    auto_mark_questionable: bool
    min_answered_ratio: float
    timeout_seconds: int
    max_output_tokens: int
    reasoning_effort: str


@dataclass
class CcfpCheckResult:
    account_id: int
    email: str
    status: str = "checked"
    verdict: str = ""
    label: str = ""
    score: Optional[float] = None
    answered: int = 0
    tasks: int = 0
    level: str = DEFAULT_LEVEL
    model: str = DEFAULT_MODEL
    seed: int = 0
    suggested_mark: str = ""
    mark_note: str = ""
    error: str = ""
    access_token: str = ""
    refresh_token: str = ""
    flags: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    checked_at: str = ""

    def record(self) -> dict[str, Any]:
        return {
            "checked_at": self.checked_at or _iso_now(),
            "status": self.status,
            "verdict": self.verdict,
            "label": self.label,
            "score": self.score,
            "answered": self.answered,
            "tasks": self.tasks,
            "level": self.level,
            "model": self.model,
            "seed": self.seed,
            "suggested_mark": self.suggested_mark,
            "error": self.error,
            "flags": self.flags[:10],
            "usage": self.usage,
        }


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _config_value(key: str, default: str = "") -> str:
    try:
        from core.config_store import config_store

        return str(config_store.get(key, "") or "").strip() or default
    except Exception:
        return default


def _node_binary() -> str:
    configured = _config_value("ccfp_node_path", "")
    return configured or shutil.which("node") or "node"


def _run_bridge(args: list[str], *, timeout: int = 60) -> dict[str, Any]:
    command = [_node_binary(), str(BRIDGE_PATH), *args]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CcfpError("未找到 Node.js，无法运行 ccfingerprint") from exc
    except subprocess.TimeoutExpired as exc:
        raise CcfpError("ccfingerprint 本地评分超时") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip().splitlines()
        message = detail[-1] if detail else f"exit {completed.returncode}"
        raise CcfpError(f"ccfingerprint 本地评分失败: {message[:300]}")
    try:
        data = json.loads(completed.stdout or "{}")
    except ValueError as exc:
        raise CcfpError("ccfingerprint 输出不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise CcfpError("ccfingerprint 输出结构无效")
    return data


def new_seed() -> int:
    return secrets.randbelow(2**31 - 2) + 1


def build_sheet(seed: int, level: str = DEFAULT_LEVEL) -> dict[str, Any]:
    return _run_bridge(["build-sheet", "--seed", str(seed), "--level", level, "--lang", "zh"])


def build_batch(
    level: str = DEFAULT_LEVEL,
    model: str = DEFAULT_MODEL,
    *,
    auto_mark_questionable: bool = False,
) -> CcfpBatch:
    """Build one task sheet and resolve the shared execution settings."""

    normalized_level = str(level or DEFAULT_LEVEL).strip().lower()
    if normalized_level not in {"quick", "standard", "full"}:
        normalized_level = DEFAULT_LEVEL
    normalized_model = str(model or DEFAULT_MODEL).strip() or DEFAULT_MODEL

    seed = new_seed()
    sheet = build_sheet(seed, normalized_level)
    sheet_text = str(sheet.get("text") or "").strip()
    try:
        task_count = int(sheet.get("tasks") or 0)
    except (TypeError, ValueError):
        task_count = 0
    if not sheet_text or task_count <= 0:
        raise CcfpError("ccfingerprint 题单为空")

    min_answered_ratio = DEFAULT_MIN_ANSWERED_RATIO
    try:
        configured_ratio = _config_value("ccfp_min_answered_ratio", "")
        if configured_ratio:
            min_answered_ratio = float(configured_ratio)
    except (TypeError, ValueError):
        pass
    min_answered_ratio = max(0.1, min(1.0, min_answered_ratio))

    timeout_seconds = DEFAULT_TIMEOUT_SECONDS
    try:
        configured_timeout = _config_value("ccfp_timeout_seconds", "")
        if configured_timeout:
            timeout_seconds = int(configured_timeout)
    except (TypeError, ValueError):
        pass
    timeout_seconds = max(60, min(1800, timeout_seconds))

    max_output_tokens = DEFAULT_MAX_OUTPUT_TOKENS
    try:
        configured_tokens = _config_value("ccfp_max_output_tokens", "")
        if configured_tokens:
            max_output_tokens = int(configured_tokens)
    except (TypeError, ValueError):
        pass
    max_output_tokens = max(512, min(64000, max_output_tokens))

    reasoning_effort = _config_value("ccfp_reasoning_effort", DEFAULT_REASONING_EFFORT)
    return CcfpBatch(
        seed=seed,
        level=normalized_level,
        model=normalized_model,
        sheet_text=sheet_text,
        task_count=task_count,
        auto_mark_questionable=bool(auto_mark_questionable),
        min_answered_ratio=min_answered_ratio,
        timeout_seconds=timeout_seconds,
        max_output_tokens=max_output_tokens,
        reasoning_effort=reasoning_effort,
    )


def grade_reply(reply: str, seed: int, level: str, model: str) -> dict[str, Any]:
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        suffix=".txt",
        prefix="ccfp-reply-",
        delete=False,
    )
    path = Path(handle.name)
    try:
        with handle:
            handle.write(reply)
        return _run_bridge(
            [
                "grade",
                "--seed",
                str(seed),
                "--level",
                level,
                "--model",
                model,
                "--file",
                str(path),
            ],
            timeout=120,
        )
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _account_id_from_token(access_token: str, fallback: str = "") -> str:
    payload = _decode_jwt_payload(access_token)
    auth = payload.get("https://api.openai.com/auth", {})
    if isinstance(auth, dict):
        account_id = str(auth.get("chatgpt_account_id") or auth.get("account_id") or "").strip()
        if account_id:
            return account_id
    return str(fallback or "").strip()


def _resolve_account_id(extra: dict[str, Any], access_token: str, user_id: str) -> str:
    """Prefer the workspace id already resolved by the status probe."""
    local = extra.get("chatgpt_local")
    if isinstance(local, dict):
        for section_name in ("codex", "subscription"):
            section = local.get(section_name)
            if isinstance(section, dict):
                value = str(section.get("chatgpt_account_id") or "").strip()
                if value:
                    return value
    explicit = str(extra.get("chatgpt_account_id") or "").strip()
    if explicit:
        return explicit
    if str(user_id or "").strip():
        return str(user_id).strip()
    return _account_id_from_token(access_token)


def _output_text(response: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in response.get("output") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") not in (None, "message"):
            continue
        for content in item.get("content") or []:
            if not isinstance(content, dict):
                continue
            if content.get("type") in ("output_text", "text", "input_text"):
                text = content.get("text")
                if isinstance(text, str):
                    parts.append(text)
    return "".join(parts)


def _usage_from_response(response: dict[str, Any]) -> dict[str, Any]:
    usage = response.get("usage") if isinstance(response, dict) else None
    if not isinstance(usage, dict):
        return {}
    details = usage.get("output_tokens_details")
    return {
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "reasoning_tokens": details.get("reasoning_tokens") if isinstance(details, dict) else None,
    }


def _codex_headers(access_token: str, account_id: str) -> dict[str, str]:
    session_id = str(uuid.uuid4())
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Connection": "keep-alive",
        "User-Agent": CODEX_USER_AGENT,
        "Originator": "codex-tui",
        "session_id": session_id,
        "X-Client-Request-Id": session_id,
    }
    if account_id:
        headers["Chatgpt-Account-Id"] = account_id
    return headers


def _error_from_sse_event(payload: dict[str, Any]) -> str:
    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message") or error.get("code")
        if message:
            return str(message)
    response = payload.get("response")
    if isinstance(response, dict):
        error = response.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("code")
            if message:
                return str(message)
    return ""


def _looks_like_rate_limit(status_code: int, detail: str = "") -> bool:
    if int(status_code or 0) == 429:
        return True
    text = str(detail or "").casefold()
    return any(marker in text for marker in RATE_LIMIT_MARKERS)


def call_codex_sheet(
    *,
    prompt: str,
    access_token: str,
    account_id: str,
    model: str,
    proxy: Optional[str],
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
) -> dict[str, Any]:
    base_url = _config_value("ccfp_codex_base_url", DEFAULT_CODEX_BASE_URL).rstrip("/")
    body: dict[str, Any] = {
        "model": model,
        "instructions": (
            "You are a precise reasoning assistant. Follow the user's task sheet exactly. "
            "Do not use tools, code execution, search, or external calls."
        ),
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            }
        ],
        "stream": True,
        "store": False,
        "max_output_tokens": max(16, int(max_output_tokens)),
    }
    if reasoning_effort:
        body["reasoning"] = {"effort": reasoning_effort}
    proxies = {"http": proxy, "https": proxy} if proxy else None
    try:
        response = cffi_requests.post(
            f"{base_url}/responses",
            headers=_codex_headers(access_token, account_id),
            json=body,
            proxies=proxies,
            timeout=timeout_seconds,
            impersonate="chrome110",
            stream=True,
        )
    except Exception as exc:
        raise CcfpError(f"Codex 请求失败: {type(exc).__name__}") from exc

    if response.status_code == 401:
        raise CcfpAuthError("access_token 已失效")
    if response.status_code != 200:
        detail = ""
        try:
            detail = str(response.text or "")[:300].replace("\n", " ")
        except Exception:
            pass
        if _looks_like_rate_limit(response.status_code, detail):
            raise CcfpRateLimitError(
                f"Codex 限流 HTTP {response.status_code}: {detail or '无响应体'}"
            )
        raise CcfpError(f"Codex 返回 HTTP {response.status_code}: {detail}")

    chunks: list[str] = []
    item_texts: list[str] = []
    final_text = ""
    usage: dict[str, Any] = {}
    response_id = ""
    stream_error = ""
    try:
        for raw in response.iter_lines():
            line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw or "")
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                payload = json.loads(data)
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue
            event_type = str(payload.get("type") or "")
            if event_type == "response.output_text.delta":
                delta = payload.get("delta")
                if isinstance(delta, str):
                    chunks.append(delta)
            elif event_type == "response.output_item.done":
                item_text = _output_text({"output": [payload.get("item")]})
                if item_text:
                    item_texts.append(item_text)
            elif event_type == "response.output_text.done":
                done_text = payload.get("text")
                if isinstance(done_text, str) and done_text:
                    item_texts.append(done_text)
            elif event_type == "response.content_part.done":
                part = payload.get("part")
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    item_texts.append(part["text"])
            elif event_type in ("response.failed", "response.incomplete", "error"):
                stream_error = _error_from_sse_event(payload) or event_type
                if event_type != "response.incomplete":
                    break
            elif event_type == "response.completed":
                completed = payload.get("response")
                if isinstance(completed, dict):
                    final_text = _output_text(completed)
                    usage = _usage_from_response(completed)
                    response_id = str(completed.get("id") or "")
                break
    finally:
        try:
            response.close()
        except Exception:
            pass

    fallback_text = max(item_texts, key=len) if item_texts else ""
    text = "".join(chunks).strip() or fallback_text.strip() or final_text.strip()
    if stream_error and _looks_like_rate_limit(0, stream_error):
        raise CcfpRateLimitError(f"Codex 限流: {stream_error[:200]}")
    if stream_error and not text:
        raise CcfpError(f"Codex 生成失败: {stream_error[:200]}")
    if not text:
        raise CcfpError("Codex 返回了空回复")
    return {"text": text, "usage": usage, "response_id": response_id}


def _refresh_credentials(
    *,
    access_token: str,
    refresh_token: str,
    session_token: str,
    client_id: str,
    proxy: Optional[str],
) -> tuple[str, str]:
    from platforms.chatgpt.token_refresh import TokenRefreshManager

    manager = TokenRefreshManager(proxy_url=proxy)
    strategies = []
    if session_token:
        strategies.append(("session", lambda: manager.refresh_by_session_token(session_token)))
    if refresh_token:
        strategies.append(
            ("oauth", lambda: manager.refresh_by_oauth_token(refresh_token, client_id=client_id or None))
        )
    if not strategies:
        raise CcfpAuthError("access_token 已失效，且没有可用的 refresh_token/session_token")
    last_error = ""
    for _name, refresh in strategies:
        try:
            result = refresh()
        except Exception as exc:
            last_error = type(exc).__name__
            continue
        if result.success and result.access_token:
            return result.access_token, result.refresh_token or refresh_token
        last_error = "refresh_rejected"
    raise CcfpAuthError(f"access_token 已失效，刷新失败: {last_error or 'unknown'}")


def _mark_suggestion(
    verdict: str,
    *,
    auto_mark_questionable: bool,
) -> tuple[str, str]:
    if verdict == "untrustworthy":
        return QUALITY_DEGRADED, "ccfingerprint 判定降智"
    if verdict == "questionable" and auto_mark_questionable:
        return QUALITY_DEGRADED, "ccfingerprint 疑似降智（按设置自动标记）"
    if verdict == "trustworthy":
        return QUALITY_NORMAL, "ccfingerprint 未发现降智"
    return "", ""


def _apply_rate_limit_result(result: CcfpCheckResult, exc: CcfpError) -> None:
    result.status = "rate_limited"
    result.error = str(exc)
    result.suggested_mark = QUALITY_RATE_LIMITED
    result.mark_note = f"ccfingerprint 检测遇到 Codex 限流：{str(exc)[:200]}"


def check_account(
    *,
    account_id: int,
    email: str,
    user_id: str = "",
    token: str,
    extra: dict[str, Any],
    proxy: Optional[str],
    model: str,
    level: str,
    seed: int,
    sheet_text: str,
    task_count: int,
    auto_mark_questionable: bool = False,
    min_answered_ratio: float = DEFAULT_MIN_ANSWERED_RATIO,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
) -> CcfpCheckResult:
    result = CcfpCheckResult(
        account_id=account_id,
        email=email,
        level=level,
        model=model,
        seed=seed,
        tasks=task_count,
        checked_at=_iso_now(),
    )
    access_token = str(extra.get("access_token") or token or "").strip()
    refresh_token = str(extra.get("refresh_token") or "").strip()
    session_token = str(extra.get("session_token") or "").strip()
    client_id = str(extra.get("client_id") or "").strip()
    account_id_value = _resolve_account_id(extra, access_token, user_id)
    if not access_token and not refresh_token and not session_token:
        result.status = "error"
        result.error = "缺少 access_token / refresh_token / session_token，无法调用 Codex"
        return result
    if not access_token:
        try:
            access_token, refresh_token = _refresh_credentials(
                access_token=access_token,
                refresh_token=refresh_token,
                session_token=session_token,
                client_id=client_id,
                proxy=proxy,
            )
        except CcfpError as exc:
            result.status = "error"
            result.error = str(exc)
            return result
    account_id_value = _resolve_account_id(extra, access_token, user_id) or account_id_value
    if not account_id_value:
        result.status = "error"
        result.error = "凭据中没有 Chatgpt-Account-Id，无法精确调用该账号"
        return result

    try:
        generated = call_codex_sheet(
            prompt=sheet_text,
            access_token=access_token,
            account_id=account_id_value,
            model=model,
            proxy=proxy,
            timeout_seconds=timeout_seconds,
            max_output_tokens=max_output_tokens,
            reasoning_effort=reasoning_effort,
        )
    except CcfpRateLimitError as exc:
        _apply_rate_limit_result(result, exc)
        return result
    except CcfpAuthError:
        try:
            access_token, refresh_token = _refresh_credentials(
                access_token=access_token,
                refresh_token=refresh_token,
                session_token=session_token,
                client_id=client_id,
                proxy=proxy,
            )
            account_id_value = _resolve_account_id(extra, access_token, user_id) or account_id_value
            generated = call_codex_sheet(
                prompt=sheet_text,
                access_token=access_token,
                account_id=account_id_value,
                model=model,
                proxy=proxy,
                timeout_seconds=timeout_seconds,
                max_output_tokens=max_output_tokens,
                reasoning_effort=reasoning_effort,
            )
        except CcfpRateLimitError as exc:
            _apply_rate_limit_result(result, exc)
            result.access_token = access_token
            result.refresh_token = refresh_token
            return result
        except CcfpError as exc:
            result.status = "error"
            result.error = str(exc)
            result.access_token = access_token
            result.refresh_token = refresh_token
            return result
    except CcfpError as exc:
        result.status = "error"
        result.error = str(exc)
        return result

    result.access_token = access_token
    result.refresh_token = refresh_token
    result.usage = generated.get("usage") or {}
    try:
        verdict = grade_reply(str(generated.get("text") or ""), seed, level, model)
    except CcfpError as exc:
        result.status = "error"
        result.error = str(exc)
        return result

    result.verdict = str(verdict.get("verdict") or "")
    result.label = str(verdict.get("label") or "")
    score = verdict.get("score")
    result.score = float(score) if isinstance(score, (int, float)) else None
    result.answered = int(verdict.get("answered") or 0)
    result.tasks = int(verdict.get("tasks") or task_count)
    flags = verdict.get("flags")
    if isinstance(flags, list):
        for item in flags:
            if isinstance(item, dict):
                message = item.get("message") or item.get("kind") or ""
            else:
                message = item
            text = str(message or "").strip()
            if text:
                result.flags.append(text[:300])
    required_answers = max(1, math.ceil(result.tasks * max(0.1, min(1.0, min_answered_ratio))))
    if result.answered < required_answers:
        result.status = "error"
        result.error = (
            f"模型回复不完整（解析到 {result.answered}/{result.tasks} 题答案，"
            f"至少需要 {required_answers} 题），本次不自动标记"
        )
        return result
    result.suggested_mark, result.mark_note = _mark_suggestion(
        result.verdict,
        auto_mark_questionable=auto_mark_questionable,
    )
    return result


def apply_result_to_account(account: Any, result: CcfpCheckResult) -> str:
    """Persist the check record and apply the mark policy to one account."""
    extra = account.get_extra()
    record = result.record()
    if result.access_token:
        extra["access_token"] = result.access_token
        account.token = result.access_token
    if result.refresh_token:
        extra["refresh_token"] = result.refresh_token

    final_status = ""
    existing = extra.get("chatgpt_quality_mark")
    existing_status = ""
    existing_source = ""
    if isinstance(existing, dict):
        existing_status = str(existing.get("status") or "").strip().lower()
        existing_source = str(existing.get("source") or "").strip().lower()

    if result.suggested_mark == QUALITY_DEGRADED:
        final_status = QUALITY_BOTH if existing_status in {QUALITY_RATE_LIMITED, QUALITY_BOTH} else QUALITY_DEGRADED
    elif result.suggested_mark == QUALITY_RATE_LIMITED:
        final_status = QUALITY_BOTH if existing_status in {QUALITY_DEGRADED, QUALITY_BOTH} else QUALITY_RATE_LIMITED
    elif result.suggested_mark == QUALITY_NORMAL:
        if not existing_status or existing_status == QUALITY_NORMAL or existing_source == "ccfingerprint":
            final_status = QUALITY_NORMAL

    if final_status:
        note = result.mark_note
        if result.score is not None:
            note = f"{note}（score {result.score:g}/100，{result.answered}/{result.tasks} 题）"
        extra["chatgpt_quality_mark"] = {
            "status": final_status,
            "marked_at": result.checked_at or _iso_now(),
            "note": note,
            "source": "ccfingerprint",
            "verdict": result.verdict,
            "score": result.score,
        }
    record["applied_mark"] = final_status
    extra["ccfingerprint"] = record
    account.set_extra(extra)
    account.updated_at = datetime.now(timezone.utc)
    return final_status
