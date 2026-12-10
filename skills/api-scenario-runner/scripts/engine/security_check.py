"""安全红线检查 — 生产环境标识禁止 + 危险方法路径组合 + YAML JWT 硬编码扫描。"""
from __future__ import annotations

import os
import re
from typing import Any

_FORBIDDEN_ENV_HINTS = ("prod", "production", "real", "live")

# 常见后台系统的敏感资源（不做 /api 前缀假设，避免误放过 /system/user 等路径）
_SENSITIVE_RESOURCE = (
    r"(?:users?|user|roles?|role|menus?|menu|depts?|dept|posts?|post|"
    r"dicts?|dict|configs?|config|settings?|setting|permissions?|permission|"
    r"accounts?|account|admins?|admin|orgs?|org|tenants?|tenant|datasources?|datasource)"
)
_SENSITIVE_PATH_RE = re.compile(rf"(?:^|/)(?:system|admin|internal|manage|manager)?/?{_SENSITIVE_RESOURCE}(?:/|$)", re.I)
_ADMIN_PATH_RE = re.compile(r"/(?:system|admin|internal|manage|manager)/", re.I)

_FORBIDDEN_METHOD_PATHS = [
    (re.compile(r"DELETE", re.I), re.compile(r"/api/users(/|$)")),
    (re.compile(r"POST", re.I), re.compile(r"/api/admin/")),
    (re.compile(r"PUT", re.I), re.compile(r"/api/config/")),
    (re.compile(r".*"), re.compile(r"/actuator/(env|configprops|beans|mappings|heapdump|threaddump)")),
    (re.compile(r".*"), re.compile(r"/_metrics$")),
]


def _env_safety_check(base_url: str) -> list[str]:
    warnings: list[str] = []
    host = base_url.lower()
    for hint in _FORBIDDEN_ENV_HINTS:
        if hint in host:
            warnings.append(f"base_url '{base_url}' 包含疑似生产环境标识 '{hint}'")
    return warnings


def _extra_dangerous_patterns() -> list[re.Pattern]:
    raw = os.environ.get("API_EXTRA_DANGEROUS_PATHS", "")
    return [re.compile(p.strip(), re.I) for p in raw.split(",") if p.strip()]


def _step_safety_check(method: str, path: str) -> list[str]:
    warnings: list[str] = []
    m_upper = method.upper()
    for forbidden_method_re, forbidden_path_re in _FORBIDDEN_METHOD_PATHS:
        if forbidden_method_re.match(m_upper) and forbidden_path_re.search(path):
            warnings.append(f"禁止的方法+路径组合: {m_upper} {path}")

    # P2-4: 放宽到常见后台资源路径（DELETE 用户/角色/字典/配置等）
    if m_upper == "DELETE" and (_SENSITIVE_PATH_RE.search(path) or _ADMIN_PATH_RE.search(path)):
        warnings.append(f"高危组合: DELETE 敏感后台资源 {path}（请确认测试环境与数据可恢复）")
    if m_upper in ("PUT", "PATCH") and _ADMIN_PATH_RE.search(path):
        warnings.append(f"高危组合: {m_upper} 后台管理资源 {path}（请确认测试环境与数据可恢复）")

    for extra in _extra_dangerous_patterns():
        if extra.search(path):
            warnings.append(f"自定义高危路径命中: {m_upper} {path} (pattern={extra.pattern})")
    return warnings


def _yaml_token_scan(yaml_text: str) -> list[str]:
    warnings: list[str] = []
    for match in re.finditer(r'(Bearer\s+eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+)', yaml_text):
        warnings.append(f"scenario yaml 中硬编码了 JWT Token: {match.group(1)[:30]}...")
    return warnings
