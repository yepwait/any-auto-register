"""账号文本导入解析。

号商最常见的格式是 ``邮箱----密码----2FA``；项目自己的导出也用 ``----`` 分隔，
所以导入必须能把同一份导出文本原样贴回来。另支持单行账号 JSON 和旧的空格分隔格式。
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

from platforms.chatgpt.protocol.totp import normalize_secret

SEPARATOR = "----"
_BASE32_RE = re.compile(r"^[A-Z2-7]+$")
_PHONE_RE = re.compile(r"^\+?\d{6,20}$")
_JSON_METADATA_FIELDS = (
    "signup", "oai_did", "plus_1m_free", "promo", "impersonate", "i_seesion", "Acode",
)


class AccountImportError(ValueError):
    """单行账号文本无法解析。"""


@dataclass
class ParsedAccountLine:
    email: str
    password: str
    totp_secret: str = ""
    access_token: str = ""
    refresh_token: str = ""
    id_token: str = ""
    session_token: str = ""
    cashier_url: str = ""
    extra: dict = field(default_factory=dict)
    user_id: str = ""

    def __post_init__(self) -> None:
        if not self.email:
            raise AccountImportError("邮箱为空")
        if not self.password.strip():
            raise AccountImportError("密码为空")


def parse_account_line(
    line: str,
    *,
    platform: str = "",
    line_number: int = 0,
) -> ParsedAccountLine:
    """解析一行账号文本；失败时抛 ``AccountImportError``。"""
    text = str(line or "").lstrip("\ufeff").strip()
    if not text:
        raise AccountImportError("空行")
    if text.startswith(("{", "[")):
        if platform and platform != "chatgpt":
            raise AccountImportError("账号 JSON 导入仅支持 ChatGPT 平台")
        return _parse_json_line(text)
    if SEPARATOR in text:
        return _parse_separated_line(text, platform=platform)
    return _parse_space_line(text)


def _parse_json_line(text: str) -> ParsedAccountLine:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AccountImportError(f"账号 JSON 格式错误（第 {exc.colno} 列）") from exc
    if not isinstance(data, dict):
        raise AccountImportError("每行只能填写一个账号 JSON 对象")

    def read_text(key: str) -> str:
        value = data.get(key, "")
        if not isinstance(value, str):
            raise AccountImportError(f"JSON 字段 {key} 必须是字符串")
        return value if key == "password" else value.strip()

    parsed = ParsedAccountLine(
        email=read_text("email"),
        password=read_text("password"),
        totp_secret=_normalize_totp_secret(read_text("2fa") or read_text("totp_secret")),
        access_token=read_text("access_token"),
        refresh_token=read_text("refresh_token"),
        id_token=read_text("id_token"),
        session_token=read_text("session_token"),
        user_id=read_text("chatgpt_account_id"),
        extra={key: data[key] for key in _JSON_METADATA_FIELDS if key in data},
    )
    if parsed.user_id:
        parsed.extra["chatgpt_account_id"] = parsed.user_id
    phone = read_text("phone") or read_text("phone_number")
    if phone:
        parsed.extra["phone_number"] = phone
    return parsed


def _parse_separated_line(text: str, *, platform: str) -> ParsedAccountLine:
    parts = [part.strip() for part in text.split(SEPARATOR)]
    if len(parts) < 2:
        raise AccountImportError("格式错误，至少需要 邮箱----密码")

    parsed = ParsedAccountLine(email=parts[0], password=parts[1])

    if platform and platform != "chatgpt":
        if len(parts) > 3:
            raise AccountImportError("该平台最多支持 邮箱----密码----试用链接")
        if len(parts) == 3:
            parsed.cashier_url = parts[2]
        return parsed

    if len(parts) == 2:
        return parsed

    if len(parts) == 3:
        third = parts[2]
        if not third:
            return parsed
        # 导出格式里三列也可能直接是 AT / RT / 手机号；它们不是 Base32，
        # 不能被当成 2FA 密钥拦下。
        if _looks_like_access_token(third):
            parsed.access_token = third
        elif _looks_like_refresh_token(third):
            parsed.refresh_token = third
        else:
            # 三列格式的第三列就是 2FA；手机号只在它确实不是合法 Base32
            # 时才回退识别（手机号导出放在第四列）。
            try:
                parsed.totp_secret = _normalize_totp_secret(third)
            except AccountImportError:
                if _PHONE_RE.fullmatch(third):
                    parsed.extra["phone_number"] = third
                else:
                    raise
        return parsed

    parsed.totp_secret = _normalize_totp_secret(parts[2])

    if len(parts) == 4:
        fourth = parts[3]
        if not fourth:
            return parsed
        # 导出格式中四列可能是 AT / RT / 手机号。JWT 和纯号码有稳定特征，
        # 其余按 refresh_token 处理，避免把常见的 ``v1.`` 形式误判成 access_token。
        if _looks_like_access_token(fourth):
            parsed.access_token = fourth
        elif _PHONE_RE.fullmatch(fourth):
            parsed.extra["phone_number"] = fourth
        else:
            parsed.refresh_token = fourth
        return parsed

    if len(parts) == 5:
        parsed.access_token = parts[3]
        parsed.refresh_token = parts[4]
        return parsed

    raise AccountImportError("格式错误，最多支持 邮箱----密码----2FA----AccessToken----RefreshToken")


def _parse_space_line(text: str) -> ParsedAccountLine:
    """兼容旧导入格式：``email password [cashier_url | JSON]``。"""
    parts = text.split()
    if len(parts) < 2:
        raise AccountImportError("格式错误，至少需要 邮箱 密码")

    parsed = ParsedAccountLine(email=parts[0], password=parts[1])
    if len(parts) < 3:
        return parsed

    tail = " ".join(parts[2:]).strip()
    if tail.startswith("{"):
        try:
            extra = json.loads(tail)
        except (TypeError, ValueError) as exc:
            raise AccountImportError(f"扩展字段不是合法 JSON: {exc}") from exc
        if not isinstance(extra, dict):
            raise AccountImportError("扩展字段必须是 JSON 对象")
        parsed.extra = extra
    else:
        parsed.cashier_url = tail
    return parsed


def _normalize_totp_secret(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("otpauth://"):
        try:
            query = parse_qs(urlparse(raw).query)
        except Exception as exc:  # noqa: BLE001
            raise AccountImportError("2FA 链接无法解析") from exc
        raw = str((query.get("secret") or [""])[0] or "").strip()
        if not raw:
            raise AccountImportError("2FA 链接里没有 secret")

    secret = normalize_secret(raw).rstrip("=")
    if not secret or not _BASE32_RE.fullmatch(secret):
        raise AccountImportError("2FA 密钥不是有效的 Base32")
    try:
        base64.b32decode(secret + "=" * (-len(secret) % 8))
    except (binascii.Error, ValueError) as exc:
        raise AccountImportError("2FA 密钥不是有效的 Base32") from exc
    return secret


def _looks_like_access_token(value: str) -> bool:
    text = str(value or "").strip()
    return text.startswith("eyJ") and text.count(".") == 2 and len(text) > 20


def _looks_like_refresh_token(value: str) -> bool:
    text = str(value or "").strip()
    return text.startswith("v1.") or text.startswith("rt_")
