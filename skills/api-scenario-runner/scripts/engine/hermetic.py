"""先桩后真接入（N20）。

新接口先 hermetic（MockTransport 桩）跑绿验证"用例结构对"，再实连暴露业务问题。
写进接入规范：接入流程 = 结构自检（hermetic）→ 实连验证（real）。

设计原则：
- 纯标准库，零第三方依赖，保持"源码级、零重型依赖"。
- 桩是**结构校验器**，不模拟业务逻辑：它不伪造业务码，只验证
  用例骨架（method/path/headers/body 形状/断言字段）是否能被解析并执行，
  防止"结构错却实连失败、分不清是用例错还是业务错"。
- 桩响应由用例自身声明的 `stub_response` 提供（缺省为 200 空 JSON）；
  断言用桩响应校验——若断言在桩响应上就失败，说明断言字段写错
  （用例结构问题），而非业务问题。
- dry_run=True 时只校验不落盘。

用法（接入规范）：
    # 1. hermetic 桩校验（结构对 + 断言字段能命中桩响应）
    from engine.hermetic import hermetic_validate
    result = hermetic_validate(scenario, stub_responses={...})
    # 2. 桩绿后再实连（真实 runner）
"""
from __future__ import annotations

import json
from typing import Any

# 桩校验通过状态
_STUB_OK = 200


class HermeticResult:
    """桩校验结果：结构是否自洽 + 断言字段是否命中桩响应。"""

    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []
        self.structure_ok = True
        self.assertions_ok = True
        self.details: list[str] = []

    def add_step(self, name: str, ok: bool, kind: str, detail: str) -> None:
        self.steps.append({"name": name, "ok": ok, "kind": kind, "detail": detail})
        if not ok:
            if kind == "structure":
                self.structure_ok = False
            else:
                self.assertions_ok = False
            self.details.append(detail)

    @property
    def passed(self) -> bool:
        return self.structure_ok and self.assertions_ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "structure_ok": self.structure_ok,
            "assertions_ok": self.assertions_ok,
            "steps": self.steps,
            "details": self.details,
        }


def _lookup_jsonpath(doc: Any, path: str) -> tuple[bool, Any]:
    """最小 JSONPath 桩查找：支持 $.a.b / $.a[0] / $['a'] 形式的点+下标。

    桩校验只做"字段能否命中"，不做完整 JSONPath 求值；命中即结构自洽。
    """
    if not path or path == "$":
        return True, doc
    expr = path
    if expr.startswith("$."):
        expr = expr[2:]
    elif expr.startswith("$["):
        expr = expr[2:]
    cur = doc
    i = 0
    parts: list[str] = []
    while i < len(expr):
        ch = expr[i]
        if ch == ".":
            i += 1
            continue
        if ch == "[":
            j = expr.find("]", i)
            if j == -1:
                return False, None
            inner = expr[i + 1:j].strip("'\"")
            parts.append(inner)
            i = j + 1
            continue
        j = i
        while j < len(expr) and expr[j] not in ".[":
            j += 1
        parts.append(expr[i:j])
        i = j
    for p in parts:
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        elif isinstance(cur, list) and p.isdigit() and int(p) < len(cur):
            cur = cur[int(p)]
        else:
            return False, None
    return True, cur


def _parse_body(body: Any) -> Any:
    """body 可能是 dict/list 或 JSON 字符串；统一为可查结构。"""
    if isinstance(body, str):
        try:
            return json.loads(body)
        except (ValueError, TypeError):
            return body
    return body


def _normalize_assertions(raw: Any) -> tuple[list[dict], list[str]]:
    """把场景 assertions（runner 的 dict 契约或历史 list 写法）归一化为断言项列表。"""
    items: list[dict] = []
    issues: list[str] = []
    if raw is None:
        return items, issues
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                items.append(item)
            else:
                issues.append(f"断言项不是对象: {item!r}")
        return items, issues
    if not isinstance(raw, dict):
        return items, [f"assertions 类型非法: {type(raw).__name__}"]

    status = raw.get("status_code")
    if status is not None:
        if isinstance(status, bool):
            issues.append(f"status_code 断言非法: {status!r}")
        elif isinstance(status, int):
            items.append({"type": "status_code", "expected": status})
        elif isinstance(status, dict) and status.get("operator") == "in" \
                and isinstance(status.get("expected"), list):
            items.append({"type": "status_code", "operator": "in",
                          "expected": status["expected"]})
        else:
            issues.append(f"status_code 断言形态非法: {status!r}")

    for jp in raw.get("jsonpath") or []:
        if not isinstance(jp, dict):
            issues.append(f"jsonpath 断言项不是对象: {jp!r}")
            continue
        path = jp.get("path") or jp.get("jsonpath") or ""
        if not isinstance(path, str) or not path.startswith("$"):
            issues.append(f"jsonpath 断言缺少合法 path: {jp!r}")
            continue
        items.append({"type": "jsonpath", **jp, "path": path})

    for header in raw.get("header") or []:
        if not isinstance(header, dict) or not header.get("name"):
            issues.append(f"header 断言缺少 name: {header!r}")
            continue
        items.append({"type": "header", **header})

    schema = raw.get("schema")
    if schema is not None and not isinstance(schema, (dict, bool)):
        issues.append("schema 断言必须是对象")

    return items, issues


def hermetic_validate(scenario: dict, stub_responses: dict[str, Any] | None = None,
                      base_url: str = "http://stub") -> HermeticResult:
    """对单个场景做桩结构校验（先桩后真接入标准的第一步）。

    stub_responses: {step_name: {"code": int, "body": {...}}} 可选；仅在提供桩响应时
        才会做"断言值 vs 桩响应"比对，否则只做结构自检（避免用缺省 200 误伤
        合法的 201/204 期望）。
    返回 HermeticResult（structure_ok / assertions_ok / passed）。
    """
    result = HermeticResult()
    stub_responses = stub_responses or {}

    for step in scenario.get("steps", []):
        name = step.get("name", "")
        method = (step.get("method") or "").upper()
        path = step.get("path", "")

        # ── 结构自检：骨架可解析 ────────────────────────────────────────
        if not method or method not in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"):
            result.add_step(name, False, "structure",
                            f"{name}: method 缺失或非法 '{method}'")
            continue
        if not path or not path.startswith("/"):
            result.add_step(name, False, "structure",
                            f"{name}: path 缺失或非绝对路径 '{path}'")
            continue

        raw_assertions = step.get("assertions") if step.get("assertions") is not None \
            else step.get("asserts")
        assertion_items, assertion_issues = _normalize_assertions(raw_assertions)
        if assertion_issues:
            for issue in assertion_issues:
                result.add_step(name, False, "structure", f"{name}: {issue}")
            continue

        # body 形状：真实场景放在 request.body（兼容历史 step.body）
        request = step.get("request") if isinstance(step.get("request"), dict) else {}
        body = request.get("body", step.get("body"))
        if body is not None and not isinstance(body, (dict, list, str)):
            result.add_step(name, False, "structure",
                            f"{name}: body 形状无法序列化 ({type(body).__name__})")
            continue

        # ── 断言字段自检：仅在提供桩响应时比对值 ──────────────────────
        stub = stub_responses.get(name)
        has_stub = stub is not None
        stub_code = (stub or {}).get("code", _STUB_OK)
        stub_body_provided = has_stub and "body" in (stub or {})
        stub_body = _parse_body((stub or {}).get("body", {}))

        step_failed = False
        for item in assertion_items:
            item_type = str(item.get("type") or item.get("kind") or "")
            operator = item.get("operator") or item.get("op") or "eq"
            if item_type in ("status_code", "code", "http_code", "status"):
                if not has_stub:
                    continue
                expected = item.get("expected") if "expected" in item \
                    else (item.get("equals") if "equals" in item else item.get("value"))
                if expected is None:
                    continue
                if operator == "in":
                    if stub_code not in expected:
                        step_failed = True
                        result.add_step(name, False, "assertion",
                                        f"{name}: 状态码断言期望 {expected} 不含桩响应 {stub_code}")
                elif str(expected) != str(stub_code):
                    step_failed = True
                    result.add_step(name, False, "assertion",
                                    f"{name}: 状态码断言期望 {expected} ≠ 桩响应 {stub_code}")
            elif item_type in ("jsonpath", "json_path", "body"):
                if not stub_body_provided:
                    continue
                jp = item.get("path") or item.get("jsonpath") or ""
                found, _ = _lookup_jsonpath(stub_body, jp)
                if not found and operator != "not_exists":
                    step_failed = True
                    result.add_step(name, False, "assertion",
                                    f"{name}: JSONPath '{jp}' 命中不到桩响应（结构错或 stub_body 缺该字段）")

        if not step_failed:
            result.add_step(name, True, "structure", f"{name}: 桩校验通过")
    return result
