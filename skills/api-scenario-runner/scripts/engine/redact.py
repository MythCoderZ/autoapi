"""统一敏感数据脱敏器（P1-10）。

报告/失败明细持久化前统一处理 headers / query / body / response / extract：
敏感字段只保留长度与哈希指纹，不落明文凭证或个人信息。
默认开启；本地调试可通过环境变量 ``API_REDACT_DISABLE=1`` 关闭（不建议）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any

_SENSITIVE_HEADERS = {
    "authorization", "cookie", "set-cookie", "x-auth-token",
    "x-access-token", "proxy-authorization", "x-api-key",
}

# 敏感字段名（不区分大小写，允许下划线/中划线）
_SENSITIVE_KEY_RE = re.compile(
    r"(pass(word|wd)?|pwd|secret|token|authorization|cookie|api[_-]?key|"
    r"credential|session|private[_-]?key|access[_-]?key|"
    r"phone|mobile|id[_-]?card|card[_-]?no|bank[_-]?card|email)",
    re.I,
)

# 文本中的常见敏感值：Bearer token / JWT / 手机号 / 邮箱 / 身份证
_TEXT_PATTERNS = [
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]+", re.I), r"\1***redacted***"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\b"), "***redacted-jwt***"),
    (re.compile(r"\b(?:\+?86)?1[3-9]\d{9}\b"), "***redacted-phone***"),
    (re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"), "***redacted-email***"),
    (re.compile(r"\b\d{17}[\dXx]\b"), "***redacted-idcard***"),
]


def _disabled() -> bool:
    return os.environ.get("API_REDACT_DISABLE", "").strip() in ("1", "true", "yes")


def fingerprint(value: Any) -> str:
    """敏感值指纹：长度 + sha256 前 8 位，避免明文落盘又可比较一致性。"""
    text = str(value)
    digest = hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()[:8]
    return f"***redacted(len={len(text)},sha256={digest})"


def redact_headers(headers: dict | None) -> dict:
    if not headers:
        return {}
    if _disabled():
        return dict(headers)
    return {
        k: (fingerprint(v) if str(k).lower() in _SENSITIVE_HEADERS else v)
        for k, v in headers.items()
    }


def redact_payload(value: Any, key: str | None = None) -> Any:
    """递归脱敏结构化载荷（query/body/response JSON）。"""
    if _disabled():
        return value
    if key is not None and _SENSITIVE_KEY_RE.search(str(key)):
        return fingerprint(value)
    if isinstance(value, dict):
        return {k: redact_payload(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_payload(v, key) for v in value]
    if isinstance(value, str):
        # 非敏感键的字符串值也可能内嵌 token/手机号/邮箱，做文本级兜底脱敏
        return redact_text(value)
    return value


def redact_text(text: str) -> str:
    """对原始文本响应体做正则脱敏（非结构化 body）。"""
    if not text or _disabled():
        return text
    out = text
    for pattern, repl in _TEXT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_body_text(text: str, limit: int) -> str:
    """截断并按 JSON/文本两种形态脱敏响应体。"""
    snippet = text[:limit] if text else ""
    if not snippet:
        return snippet
    if _disabled():
        return snippet
    try:
        parsed = json.loads(text)
        return json.dumps(redact_payload(parsed), ensure_ascii=False)[:limit]
    except (ValueError, TypeError):
        return redact_text(snippet)


def redact_scalar(name: str, value: Any) -> Any:
    """按字段名脱敏单个标量（extract 结果等）。"""
    if _disabled():
        return value
    if name and _SENSITIVE_KEY_RE.search(str(name)):
        return fingerprint(value)
    return value
