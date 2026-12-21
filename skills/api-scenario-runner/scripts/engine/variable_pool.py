"""变量池 — ${var} 替换, 内置 timestamp/uuid, 策略化生成, ctx: 跨步骤上下文引用。"""
from __future__ import annotations

import copy
import datetime as dt
import json
import logging
import re
import threading
import time
import uuid
from typing import Any

log = logging.getLogger("engine.variable_pool")


class VariablesPool:
    """变量池: 支持 ${var} 替换, 内置 timestamp/uuid 等, 支持策略化生成。"""

    _BUILTIN_GENERATORS = {
        "timestamp": lambda: dt.datetime.now().strftime("%Y%m%d%H%M%S"),
        "iso_timestamp": lambda: dt.datetime.now().isoformat(timespec="milliseconds"),
        "uuid": lambda: str(uuid.uuid4()),
        "rand4": lambda: uuid.uuid4().hex[:4],
        "rand8": lambda: uuid.uuid4().hex[:8],
        "ts": lambda: dt.datetime.now().strftime("%Y%m%d%H%M%S"),
    }

    # P0-7: 占位符识别需覆盖 ctx 引用（producer api_id 可能含 ':' 与 '{pathVar}'）
    _PLACEHOLDER_RE = re.compile(r"\$\{ctx:[^}]*\}|\$\{[A-Za-z_][^}]*\}")

    def __init__(self) -> None:
        self._vars: dict[str, Any] = {}
        self._generators: dict[str, Any] = {}
        self._context_responses: dict[str, Any] = {}
        self._provenance: dict[str, str] = {}
        self._lock = threading.RLock()

    def set(self, name: str, value: Any, source: str | None = None) -> None:
        with self._lock:
            self._vars[name] = value
            if source:
                self._provenance[name] = source

    def provenance(self) -> dict[str, str]:
        """变量名 → 产出该变量的 step 名，用于依赖链归因。"""
        with self._lock:
            return dict(self._provenance)

    def invalidate(self, name: str) -> None:
        """把变量标记为不可用（值已被证伪，避免继续污染下游 step）。"""
        with self._lock:
            self._vars.pop(name, None)
            self._provenance.pop(name, None)

    def clear(self, name: str) -> None:
        with self._lock:
            self._vars.pop(name, None)
            self._provenance.pop(name, None)

    def collect_unresolved(self, value: Any) -> list[str]:
        """收集 resolve 之后仍残留的 ${var} / ${ctx:...} 占位符。"""
        found: list[str] = []

        def _walk(v: Any) -> None:
            if isinstance(v, str):
                found.extend(m.group(0) for m in self._PLACEHOLDER_RE.finditer(v))
            elif isinstance(v, dict):
                for item in v.values():
                    _walk(item)
            elif isinstance(v, list):
                for item in v:
                    _walk(item)

        _walk(value)
        return found

    def get(self, name: str, default: Any = None) -> Any:
        if name in self._vars:
            return self._vars[name]
        if name in self._BUILTIN_GENERATORS:
            return self._BUILTIN_GENERATORS[name]()
        return default

    def has(self, name: str) -> bool:
        return name in self._vars or name in self._BUILTIN_GENERATORS

    def set_context_response(self, producer_api: str, response_body: Any) -> None:
        with self._lock:
            self._context_responses[producer_api] = response_body

    def has_context_response(self, producer_api: str) -> bool:
        """生产者是否已执行并记录了响应（用于区分"未执行"与"执行了但无目标字段"）。"""
        with self._lock:
            return producer_api in self._context_responses

    def _resolve_ctx(self, producer_api: str, response_field: str, transform: str = "direct") -> Any:
        from .jsonpath_engine import jsonpath_get
        body = self._context_responses.get(producer_api)
        if body is None:
            return None
        field = response_field.replace("response.", "")
        value = jsonpath_get(body, "$." + field)[1]
        if value is None and "." in field:
            value = body
            for part in field.split("."):
                if isinstance(value, dict):
                    value = value.get(part)
                else:
                    value = None
                    break
        # P0-3: analyzer 启发式可能生成 data.apiId，但实际响应字段为 data.id。
        # 当 apiId 未找到时，回退尝试 id。
        if value is None and field.endswith("apiId"):
            alt_field = field[:-5] + "id"  # ...apiId -> ...id
            value = jsonpath_get(body, "$." + alt_field)[1]
            if value is None and "." in alt_field:
                value = body
                for part in alt_field.split("."):
                    if isinstance(value, dict):
                        value = value.get(part)
                    else:
                        value = None
                        break
        if value is None:
            return None
        if transform == "direct":
            return value
        if transform == "to_int":
            try:
                return int(float(value))
            except (ValueError, TypeError):
                return value
        if transform == "to_str":
            return str(value)
        return value

    def resolve(self, value: Any) -> Any:
        if isinstance(value, str):
            # 纯占位符（如 "${success_code}"）保留原始类型，避免数字被转成字符串
            m = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", value.strip())
            if m:
                resolved = self.get(m.group(1))
                if resolved is not None:
                    return resolved
            return self._resolve_string(value)
        if isinstance(value, dict):
            return {k: self.resolve(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.resolve(item) for item in value]
        return value

    # P0-7: producer api_id 可能含 ':' 和 '{pathVar}'，贪婪匹配到最后一个 ':'
    # 注意：producer_api 本身可能以 ":" 结尾（如 "POST /api/x@XController:39"），
    # 因此字段名部分必须允许以数字开头（"39:data.id" 中的 "39" 属于 api_id）。
    _CTX_RE = re.compile(r'\$\{ctx:(.+):([A-Za-z_][\w.]*)(?:\|([^}]*))?\}')

    def _resolve_string(self, s: str, _depth: int = 0) -> Any:
        if _depth > 10:
            return s

        ctx_pattern = self._CTX_RE
        ctx_matches = list(ctx_pattern.finditer(s))
        for m in ctx_matches:
            producer_api = m.group(1)
            response_field = m.group(2)
            transform = m.group(3) or "direct"
            ctx_value = self._resolve_ctx(producer_api, response_field, transform)
            if ctx_value is None:
                continue
            if isinstance(ctx_value, (dict, list)):
                ctx_value = json.dumps(ctx_value, ensure_ascii=False)
            s = s.replace(m.group(0), str(ctx_value))

        pattern = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}')
        matches = pattern.findall(s)

        result = s
        changed = False
        for var_name in matches:
            resolved = self.get(var_name)
            if resolved is None:
                # P0-2：未声明变量保留 ${var} 占位符原样返回，由
                # step_executor 的依赖硬校验判 blocked / dependency_unresolved，
                # 不得兜底为 "1" 后把错误请求发往服务端（可能误改误删他人数据）。
                continue
            if isinstance(resolved, (dict, list)):
                resolved = json.dumps(resolved, ensure_ascii=False)
            resolved_str = str(resolved)
            result = result.replace(f"${{{var_name}}}", resolved_str)
            changed = True

        # 仅在确有替换且仍残留占位符时递归展开嵌套引用；
        # 未解析占位符不触发无意义递归（避免深度上限内的空转）。
        if changed and (pattern.search(result) or ctx_pattern.search(result)):
            result = self._resolve_string(result, _depth + 1)

        # P0-7: 兼容旧场景中的 {timestamp}（无 $ 前缀）
        if "{timestamp}" in result:
            result = result.replace("{timestamp}", self._BUILTIN_GENERATORS["timestamp"]())
        # 路径模板残留的 {var}：仅在变量池确有该变量时才替换，
        # 未识别的路径参数保留占位符（P0-2：不再兜底为 "1"）。
        for _pv in re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", result):
            _pv_val = self.get(_pv)
            if _pv_val is None:
                continue
            result = result.replace("{" + _pv + "}", str(_pv_val))
        return result

    def apply_generator(self, name: str, spec: dict) -> Any:
        """按生成策略构造变量并写入池（N25 A 档：临时构造、现用现弃）。

        spec 与 variables[]/fixtures[] 条目同构，复用同一套策略语义。
        """
        strategy = spec.get("strategy", "literal")
        if strategy == "timestamp":
            fmt = spec.get("format", "%Y%m%d%H%M%S")
            value = dt.datetime.now().strftime(fmt)
        elif strategy == "uuid":
            value = str(uuid.uuid4())
        elif strategy == "random_int":
            value = str(int(time.time() * 1000) % 999999 + 1)
        elif strategy == "random_string":
            value = uuid.uuid4().hex[:8]
        elif strategy == "large_payload":
            size = spec.get("size", 1000000)
            try:
                size = max(1, int(size))
            except (TypeError, ValueError):
                size = 1000000
            value = "x" * size
        else:
            value = self.resolve(spec.get("value", ""))
        self.set(name, value)
        return value

    def load_from_scenario(self, variables: list[dict] | None) -> None:
        if not variables:
            return
        for v in variables:
            self.apply_generator(v.get("name", ""), v)

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self._vars)

    def clear_token_vars(self) -> None:
        for key in list(self._vars.keys()):
            if any(kw in key.lower() for kw in ("token", "auth", "password", "secret")):
                del self._vars[key]
