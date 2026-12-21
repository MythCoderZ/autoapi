"""鉴权处理 — 四种策略: static / auto_login / extract_reuse / permitAll。"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import requests

from .jsonpath_engine import jsonpath_get
from .redact import redact_text
from .variable_pool import VariablesPool

log = logging.getLogger("engine.auth")


class AuthHandler:
    def __init__(self, vars_pool: VariablesPool,
                 token_header: str = "Authorization",
                 token_prefix: str = "Bearer ",
                 base_url: str = "",
                 roles: list[dict] | None = None) -> None:
        self.vars = vars_pool
        self.token_header = token_header
        self.token_prefix = token_prefix
        self.base_url = base_url.rstrip("/") if base_url else ""
        self.roles_config = {r["name"]: r for r in (roles or []) if "name" in r}
        self._token_cache: dict[str, str] = {}
        self._login_count: dict[str, float] = {}
        # S4：注册诊断（role/path/status/passed/reason），登录失败时用于区分
        # "账号未注册成功" 与 "令牌提取失败"
        self.register_diagnostics: list[dict[str, Any]] = []

    def resolve(self, auth_ref: str | None) -> dict[str, str]:
        if not auth_ref:
            return {}

        role_auth = (self.roles_config.get(auth_ref) or {}).get("auth", {}) or {}
        header = role_auth.get("token_header") or self.token_header
        prefix = role_auth.get("token_prefix", self.token_prefix)

        if auth_ref.startswith(("Bearer ", "Basic ")):
            return {header: auth_ref}

        resolved = self.vars.get(auth_ref)
        # P0-1: auto_token 等变量初始值为空字符串 ''，不能当作有效 token，
        # 必须回退到 _try_auto_login 进行自动登录。
        if resolved is not None and resolved != "":
            if isinstance(resolved, str):
                return {header: prefix + resolved
                        if not resolved.startswith(("Bearer ", "Basic ")) else resolved}

        token = self._try_auto_login(auth_ref)
        if token:
            return {header: prefix + token}

        return {}

    def _resolve_role_config(self, role_name: str) -> dict | None:
        """按角色名查找 auth 配置，兼容 'auto_token_<role>' 形式的 auth_ref。

        P4-z: modeler 为额外角色（如 ADMIN）生成的 auth_ref 形如 auto_token_admin，
        而 roles_config 以 name='admin' 注册。需剥离 'auto_token_' 前缀匹配角色配置，
        否则 ADMIN 接口会回退到默认账号（USER）导致 403。
        """
        if role_name in self.roles_config:
            return self.roles_config[role_name]
        for prefix in ("auto_token_", "token_", "role_"):
            if role_name.startswith(prefix):
                stripped = role_name[len(prefix):]
                if stripped in self.roles_config:
                    return self.roles_config[stripped]
        return None

    def _try_auto_login(self, role_name: str) -> str:
        if role_name in self._token_cache:
            return self._token_cache[role_name]

        # P0-1: auth_ref 可能是 token 变量名（auto_token）而非角色名，回退到第一个角色配置
        role = self._resolve_role_config(role_name)
        if not role:
            role = next(iter(self.roles_config.values()), None)
            if not role:
                log.warning("auto_login: 未找到角色 '%s' 的 auth 配置", role_name)
                return ""

        auth = role.get("auth", {})
        strategy = auth.get("strategy", "auto_login")
        credentials = auth.get("credentials") or {}

        if strategy == "static":
            token = auth.get("token") or credentials.get("token", "")
            if token:
                self.cache_token(role_name, token)
            return token

        if strategy == "manual":
            token = auth.get("token", "") or self.vars.get(role_name + "_token") or ""
            if token:
                self.cache_token(role_name, token)
            return token

        login_path = auth.get("login_path") or credentials.get("login_path") or "/api/auth/login"
        login_method = auth.get("login_method", "POST").upper()
        body_template = auth.get("login_body") or {
            "username": credentials.get("username", ""),
            "password": credentials.get("password", ""),
        }

        body = self.vars.resolve(body_template) if isinstance(body_template, dict) else body_template
        # 已有账号注入：环境变量优先于自动生成的测试账号（register 不可用时使用）
        if isinstance(body, dict):
            env_username = os.environ.get("API_TEST_USERNAME")
            env_password = os.environ.get("API_TEST_PASSWORD")
            if env_username:
                body["username"] = env_username
            if env_password:
                body["password"] = env_password

        # P0-1: 若提供了 register_path，先注册再登录（负向/回归场景无 prep_register 时使用）
        register_path = auth.get("register_path") or ""
        if register_path and not (os.environ.get("API_TEST_USERNAME") and os.environ.get("API_TEST_PASSWORD")):
            self._try_register(register_path, body, role_name)

        try:
            resp = requests.request(
                login_method,
                self.base_url + login_path,
                json=body if isinstance(body, (dict, list)) else None,
                data=body if not isinstance(body, (dict, list)) else None,
                timeout=10,
            )
        except requests.RequestException as exc:
            log.warning("auto_login '%s' HTTP 失败: %s%s", role_name, exc, self._register_hint())
            return ""

        if resp.status_code >= 400:
            log.warning("auto_login '%s' 返回 HTTP %s%s", role_name, resp.status_code,
                        self._register_hint())
            return ""

        token = self._extract_token(resp, auth)
        if not token:
            log.warning("auto_login '%s' 无法从响应中提取 token%s", role_name,
                        self._register_hint())
            return ""

        self.cache_token(role_name, token)
        self._login_count[role_name] = time.time()
        return token

    def _try_register(self, register_path: str, login_body: dict, role_name: str) -> dict:
        """用登录凭证注册测试账号（幂等：已存在时忽略）。

        S4：注册失败不再只留 info 日志。返回诊断记录并累积到
        `register_diagnostics`，登录失败时可定位是"注册没成功"还是"令牌提取失败"。
        """
        record: dict[str, Any] = {"role": role_name, "path": register_path,
                                  "status": None, "passed": False, "reason": ""}
        if not isinstance(login_body, dict):
            record["reason"] = "login_body 非 dict，跳过注册"
            self.register_diagnostics.append(record)
            return record
        reg_body = dict(login_body)
        # 补充注册可能需要的额外字段
        if "email" not in reg_body:
            reg_body["email"] = self.vars.resolve("${test_email}") or "test@example.com"
        if "phone" not in reg_body:
            reg_body["phone"] = self.vars.resolve("${test_phone}") or "13800138000"
        if "nickname" not in reg_body:
            reg_body["nickname"] = self.vars.resolve("${test_username}") or "test"
        try:
            resp = requests.post(self.base_url + register_path, json=reg_body, timeout=10)
            record["status"] = resp.status_code
            if resp.status_code < 400:
                record["passed"] = True
                log.info("register '%s' -> HTTP %s", role_name, resp.status_code)
            elif resp.status_code == 409 or "exist" in resp.text.lower() \
                    or "已存在" in resp.text or "重复" in resp.text:
                record["passed"] = True
                record["reason"] = "账号已存在（幂等）"
                log.info("register '%s' 账号已存在（HTTP %s），继续登录", role_name,
                         resp.status_code)
            else:
                # S4：响应原文可能回显 token/凭证，落日志前先脱敏
                record["reason"] = redact_text((resp.text or "")[:200])
                log.warning("register '%s' 失败 HTTP %s: %s", role_name,
                            resp.status_code, record["reason"])
        except requests.RequestException as exc:
            record["reason"] = str(exc)
            log.warning("register '%s' HTTP 失败（登录将依赖已有账号或 "
                        "API_TEST_USERNAME/API_TEST_PASSWORD 注入）: %s", role_name, exc)
        self.register_diagnostics.append(record)
        return record

    def _register_hint(self) -> str:
        """S4：登录失败时附带注册阶段的诊断信息（无失败注册则为空串）。"""
        for record in reversed(self.register_diagnostics):
            if not record.get("passed"):
                return (f"；注册阶段失败（HTTP {record.get('status')}）："
                        f"{record.get('reason') or '未知原因'}")
        return ""

    def _extract_token(self, resp: requests.Response, auth: dict) -> str:
        extract = auth.get("token_extract") or {}
        strategy = extract.get("strategy", "jsonpath")

        if strategy == "header":
            header_name = extract.get("header_name", "Authorization")
            token = resp.headers.get(header_name, "")
            if token.startswith(self.token_prefix):
                token = token[len(self.token_prefix):]
            return token.strip()

        try:
            body = resp.json()
        except (ValueError, json.JSONDecodeError):
            body = None

        if strategy == "jsonpath":
            jsonpath_expr = extract.get("jsonpath", "$.data.token")
            if body is not None:
                found, value = jsonpath_get(body, jsonpath_expr)
                if found and value is not None:
                    return str(value)
        elif strategy == "body_field":
            field = extract.get("field", "token")
            if isinstance(body, dict):
                value = body.get(field)
                if value is not None:
                    return str(value)
                for sub_key in ("data", "result"):
                    sub = body.get(sub_key)
                    if isinstance(sub, dict):
                        v = sub.get(field)
                        if v is not None:
                            return str(v)

        auth_field = extract.get("auth_field", "")
        if auth_field and body is not None:
            found, value = jsonpath_get(body, auth_field)
            if found and value is not None:
                return str(value)

        if resp.headers.get("Authorization"):
            token = resp.headers["Authorization"]
            if token.startswith(self.token_prefix):
                token = token[len(self.token_prefix):]
            return token.strip()

        if isinstance(body, dict):
            for field in ("token", "access_token", "accessToken", "data.token", "data.accessToken"):
                found, value = jsonpath_get(body, "$." + field)
                if found and value:
                    return str(value)

        return ""

    def cache_token(self, role_name: str, token: str) -> None:
        self._token_cache[role_name] = token

    def refresh_token(self, role_name: str | None) -> str:
        """阶段3 自愈：强制重登并清缓存，返回新 token（可能为空串）。

        与 resolve 不同：不走 _token_cache，直接清掉后重新 _try_auto_login，
        用于「token 过期导致 401/403」或「上游鉴权抖动」的自愈恢复。
        """
        if not role_name:
            return ""
        # 清掉角色缓存，强制下次解析重新登录
        self._token_cache.pop(role_name, None)
        # 兼容 'auto_token_<role>' 前缀：同时清掉真实角色名缓存
        for prefix in ("auto_token_", "token_", "role_"):
            if role_name.startswith(prefix):
                self._token_cache.pop(role_name[len(prefix):], None)
        token = self._try_auto_login(role_name)
        if token:
            self._login_count[role_name] = time.time()
        return token
