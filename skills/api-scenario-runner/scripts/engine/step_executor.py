"""Step 执行器 — HTTP 请求 + Retry 循环 + 断言编排 + 失败分类。"""
from __future__ import annotations

import datetime as dt
import logging
import re
import time
from typing import Any

import requests

from .assertion_engine import (
    _safe_truncate,
    run_header_assertions,
    run_jsonpath_assertions,
    run_schema_assertion,
    run_status_assertion,
)
from .auth_handler import AuthHandler
from .db_helper import DbHelper, run_db_asserts
from .extractor import extract_vars
from .redact import redact_body_text, redact_headers, redact_payload
from .security_check import _step_safety_check
from .variable_pool import VariablesPool

log = logging.getLogger("engine.step")

_IDEMPOTENT_METHODS = {"GET", "HEAD", "OPTIONS"}
_VAR_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _redact_headers(headers: dict | None) -> dict:
    """兼容旧调用：统一委托 redact 模块（敏感头仅保留指纹）。"""
    return redact_headers(headers)


def _collect_var_refs(value: Any) -> list[str]:
    refs: list[str] = []

    def _walk(v: Any) -> None:
        if isinstance(v, str):
            refs.extend(_VAR_REF_RE.findall(v))
        elif isinstance(v, dict):
            for item in v.values():
                _walk(item)
        elif isinstance(v, list):
            for item in v:
                _walk(item)

    _walk(value)
    return sorted(set(refs))


def _classify_failure(sr: dict, step: dict, prev_steps: list[dict]) -> dict:
    if sr.get("failure_classification"):
        return sr["failure_classification"]
    http_resp = sr.get("http_response", {})
    actual_status = http_resp.get("status_code")
    assertions = step.get("assertions") or {}
    expected_status = assertions.get("status_code") if isinstance(assertions, dict) else None
    if isinstance(expected_status, dict):
        # 集合断言 {operator: in, expected: [...]}：取列表用于后续分类
        expected_status = expected_status.get("expected")
    if expected_status is None:
        expected_status = step.get("expected_status")
    body_text = http_resp.get("body_truncated", "") or ""

    for ps in prev_steps:
        if ps.get("status") in ("failed", "failed_inference_assertion"):
            # 负向推断步骤失败是被测服务缺陷，不构成后续步骤的前置失败
            if (ps.get("failure_classification") or {}).get("category") == "real_bug":
                continue
            return {
                "category": "test_fragile",
                "evidence": [f"前置 step '{ps.get('name')}' 失败"],
                "confidence": 0.85,
            }

    if actual_status in (401, 403):
        auth_pats = [
            r"unauthorized", r"forbidden", r"accessdenied", r"authentication",
            r"expired", r"invalid.?token", r"token.*not.?found",
            r"AccessDeniedException", r"AuthenticationException",
        ]
        if any(re.search(p, body_text, re.I) for p in auth_pats):
            return {
                "category": "auth_missing",
                "evidence": [f"status={actual_status}", "body 含 auth 关键字"],
                "confidence": 0.90,
            }

    if actual_status == 400:
        param_pats = [
            r"InvalidParameterException", r"MethodArgumentNotValidException",
            r"ConstraintViolationException", r"MissingServletRequestParameterException",
            r"MethodArgumentTypeMismatchException", r"validation",
            r"bad.?request", r"type.?mismatch", r"field.*(required|invalid)",
        ]
        if any(re.search(p, body_text, re.I) for p in param_pats):
            return {
                "category": "param_invalid",
                "evidence": [f"status={actual_status}", "body 含 validation 关键字"],
                "confidence": 0.80,
            }

    for a in sr.get("assertions", []):
        if not a.get("passed", True):
            if a.get("type") == "json_schema":
                return {
                    "category": "env_drift",
                    "evidence": [f"schema 断言失败: {a.get('error', '')[:200]}"],
                    "confidence": 0.75,
                }

    if expected_status is not None and actual_status is not None:
        # 负向推断步骤（tags 含 negative/inference）：断言的是"服务端拒绝非法输入"，
        # 只要业务码非成功即达成目的。HTTP 状态由全局异常处理器决定（可能 200/4xx/5xx），
        # 不应据此判定被测服务缺陷。
        is_negative = "negative" in (step.get("tags") or []) or \
            "inference" in (step.get("tags") or [])
        if is_negative:
            code_asserts = [a for a in sr.get("assertions", [])
                            if a.get("type") == "jsonpath" and a.get("operator") == "ne"]
            if code_asserts and all(a.get("passed") for a in code_asserts):
                return {
                    "category": "test_fragile",
                    "evidence": [f"负向步骤 HTTP {actual_status}，业务码已非成功",
                                 "HTTP 状态由全局异常处理器决定，不作为缺陷依据"],
                    "confidence": 0.70,
                }
            # 集合断言（如方法覆盖 405 允许 200/4xx）：状态在允许集合内即视为达成目的
            if isinstance(expected_status, list) and actual_status in expected_status:
                return {
                    "category": "test_fragile",
                    "evidence": [f"负向步骤 HTTP {actual_status} 在允许集合 {expected_status} 内"],
                    "confidence": 0.65,
                }
        # P0-5: 负向推断步骤（如 N8_001 方法不支持）期望 4xx，实际 5xx 说明服务端
        # 未做方法/参数校验而是抛未捕获异常，属于被测服务缺陷而非测试脆弱。
        if isinstance(expected_status, int) and 400 <= expected_status < 500 and actual_status >= 500:
            return {
                "category": "real_bug",
                "evidence": [f"expected {expected_status} got {actual_status}",
                             "服务端未按预期返回 4xx，抛出未处理异常"],
                "confidence": 0.75,
            }
        if isinstance(expected_status, int):
            if 200 <= expected_status < 300 and actual_status >= 500:
                return {
                    "category": "real_bug",
                    "evidence": [f"expected {expected_status} got {actual_status}"],
                    "confidence": 0.85,
                }
        elif isinstance(expected_status, list):
            if actual_status >= 500:
                ok_ranges = [s for s in expected_status if 200 <= s < 300]
                if not ok_ranges:
                    return {
                        "category": "real_bug",
                        "evidence": [f"expected {expected_status} got {actual_status}"],
                        "confidence": 0.80,
                    }

    # 负向推断步骤：HTTP 状态符合预期但业务码仍为成功 → 服务端未拒绝非法输入
    if actual_status is not None and expected_status is not None \
            and isinstance(expected_status, int) and actual_status == expected_status:
        for a in sr.get("assertions", []):
            if a.get("passed", True) or a.get("type") != "jsonpath":
                continue
            if a.get("operator") in ("ne", "not_exists"):
                return {
                    "category": "real_bug",
                    "evidence": [f"HTTP {actual_status} 符合预期，但 {a.get('path')} "
                                 f"仍为 {a.get('actual')}（期望 {a.get('operator')} {a.get('expected')}）",
                                 "服务端未拒绝非法输入"],
                    "confidence": 0.8,
                }

    return {
        "category": "unknown",
        "evidence": [f"status={actual_status}", f"expected={expected_status}"],
        "confidence": 0.30,
    }


def _do_http_request(method: str, url: str, headers: dict, query: dict,
                     body: Any, timeout: float) -> requests.Response:
    kwargs: dict[str, Any] = {"headers": headers, "params": query, "timeout": timeout}
    # P0-3: 文件上传接口（@RequestParam MultipartFile）需要 multipart/form-data。
    # file 可能在 body 或 query 中，检测后转为 multipart 上传测试文件。
    file_field = None
    if isinstance(body, dict) and "file" in body and len(body) <= 3:
        file_field = body.get("file")
    elif isinstance(query, dict) and "file" in query:
        file_field = query.get("file")
        query = {k: v for k, v in query.items() if k != "file"}
        kwargs["params"] = query
    if file_field is not None and method in ("POST", "PUT", "PATCH"):
        import io
        file_name = file_field if isinstance(file_field, str) and file_field else "test.txt"
        file_bytes = io.BytesIO(b"test file content for api verification")
        kwargs["files"] = {"file": (file_name, file_bytes, "text/plain")}
        headers.pop("Content-Type", None)
        kwargs["headers"] = headers
    elif body is not None and method in ("POST", "PUT", "PATCH"):
        if isinstance(body, (dict, list)):
            kwargs["json"] = body
        else:
            kwargs["data"] = body
    if method.upper() == "GET":
        kwargs.pop("json", None)
        kwargs.pop("data", None)
    return requests.request(method.upper(), url, **kwargs)


def _quick_assert(response: requests.Response, assertion: dict, vars_pool: VariablesPool) -> bool:
    if not assertion:
        return True
    assertions_copy = assertion

    if "status_code" in assertions_copy:
        result = run_status_assertion(response, assertions_copy, vars_pool)
        if not result.get("passed"):
            return False

    if "jsonpath" in assertions_copy:
        for r in run_jsonpath_assertions(response, assertions_copy, vars_pool):
            if not r.get("passed"):
                return False

    return True


def execute_step(step: dict, base_url: str, vars_pool: VariablesPool,
                 auth_handler: AuthHandler, db_helper: DbHelper,
                 evidence_kind: str = "fact", phase: str = "steps",
                 failed_producers: set[str] | None = None) -> dict:
    failed_producers = failed_producers or set()
    step_name = step.get("name", "unnamed")
    method = step.get("method", "GET").upper()
    path = step.get("path", "/")
    timeout_ms = step.get("timeout_ms", 2000)
    retry_cfg = step.get("retry")
    auth_ref = step.get("auth_ref")
    assertions = step.get("assertions") or {}
    db_asserts = step.get("db_asserts")

    consumed_vars = _collect_var_refs({
        "path": path,
        "request": step.get("request") or {},
        "param_override": step.get("param_override") or {},
    })

    step_report: dict = {
        "name": step_name,
        "phase": phase,
        "api_id": step.get("_api_id", ""),
        "method": method,
        "path": path,
        "evidence_kind": evidence_kind,
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "security_warnings": _step_safety_check(method, path),
        "retry": {"attempts": 1, "total_ms": 0},
        "assertions": [],
        "extract_results": [],
        "db_results": [],
        "consumed_vars": {},
        "status": "pending",
        # P0（Awesome QA Skills）：证据状态。区分 executed / error / blocked / not_run，
        # 避免把环境异常(未发请求)或跳过写成"通过/失败"的混淆口径。
        "evidence_state": "not_run",
    }

    resolved_path = vars_pool.resolve(path)
    # 路径模板残留的 {var}：仅当变量池中确有该变量时才替换。
    # P1-14：不再用默认值 "1" 隐式兜底，未识别的路径参数进入 blocked（需 fixture 显式提供）。
    for _pv in re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", resolved_path):
        if vars_pool.has(_pv):
            resolved_path = resolved_path.replace("{" + _pv + "}", str(vars_pool.get(_pv)))
    request = vars_pool.resolve(step.get("request") or {})
    req_headers = request.get("headers", {})
    req_query = request.get("query", {})
    req_body = request.get("body")

    param_override = vars_pool.resolve(step.get("param_override") or {})
    if param_override:
        path_over = param_override.get("path") or {}
        query_over = param_override.get("query") or {}
        body_over = param_override.get("body") or {}

        for k, v in path_over.items():
            resolved_path = resolved_path.replace("{" + k + "}", str(v))

        if query_over:
            req_query = {**req_query, **query_over}

        if body_over:
            if req_body is None:
                req_body = body_over
            elif isinstance(req_body, dict) and isinstance(body_over, dict):
                req_body = {**req_body, **body_over}
            else:
                req_body = body_over

    provenance = vars_pool.provenance()
    step_report["consumed_vars"] = {name: provenance.get(name, "") for name in consumed_vars}
    step_report["path"] = resolved_path

    # P1-14：路径参数未解析 → 不发请求，标 blocked（而非把字面量 {id} 打到服务端）
    missing_path_vars = sorted(set(re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", resolved_path)))
    if missing_path_vars:
        step_report["status"] = "blocked"
        step_report["evidence_state"] = "blocked"
        step_report["precheck_failed"] = True
        step_report["missing_vars"] = missing_path_vars
        step_report["failure_classification"] = {
            "category": "path_param_unresolved",
            "evidence": [f"路径参数未解析: {', '.join(missing_path_vars)}",
                         "未发请求：需 fixture/上游步骤显式提供路径参数，禁止默认值兜底"],
            "confidence": 0.95,
        }
        step_report["assertions"].append({
            "type": "path_param_precheck", "passed": False,
            "error": f"未解析路径参数: {', '.join(missing_path_vars)}",
        })
        step_report["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        return step_report

    # 失败根因诊断（diagnose.py）需要请求上下文复现失败；在依赖校验前记录脱敏后的
    # 请求头/查询/请求体，使 blocked/error 等未发请求的失败也带上下文，不影响执行逻辑。
    step_report["request_headers"] = _redact_headers(req_headers)
    step_report["request_query"] = redact_payload(req_query)
    step_report["request_body"] = redact_payload(req_body)

    # 依赖链硬校验：变量未解析就不发请求，避免把字面量 "${x}" 打到服务端后误判成业务 bug
    unresolved = vars_pool.collect_unresolved({
        "path": resolved_path,
        "request": {"headers": req_headers, "query": req_query, "body": req_body},
    })
    if unresolved:
        missing = sorted({m for item in unresolved for m in re.findall(r"\$\{ctx:(.+)\}|\$\{([^}]+)\}", item) for m in m if m})
        # P0-7: 生产者返回业务错误（如无权限/资源不存在）时，其响应中不存在目标字段，
        # 依赖链断裂属于前置条件不满足，而非接口缺陷，标记 skipped 不计入失败。
        producer_failed = False
        for item in unresolved:
            for pm in re.finditer(r"\$\{ctx:(.+):[^:|}]+\|?[^}]*\}", item):
                producer_api = pm.group(1)
                if producer_api in failed_producers:
                    producer_failed = True
                # P0-7: 生产者已执行但响应中无该字段（如业务拒绝、data 为 null），
                # 同样属于前置条件不满足，而非接口缺陷。
                elif vars_pool.has_context_response(producer_api):
                    producer_failed = True
        # 生产者已执行且返回成功，但字段确实不存在 → 场景建模错误（字段名猜错），
        # 不是被测服务缺陷，也不是依赖跳过。
        if not producer_failed:
            for item in unresolved:
                for pm in re.finditer(r"\$\{ctx:(.+):[^:|}]+\|?[^}]*\}", item):
                    if vars_pool.has_context_response(pm.group(1)):
                        producer_failed = True
                        break
        if producer_failed:
            step_report["status"] = "skipped"
            step_report["precheck_failed"] = True
            step_report["missing_vars"] = missing
            step_report["failure_classification"] = {
                "category": "dependency_skipped",
                "evidence": [f"未解析变量: {', '.join(missing)}", "生产者步骤未产出该字段（前置条件不满足），跳过"],
                "confidence": 0.9,
            }
            step_report["assertions"].append({
                "type": "dependency_precheck", "passed": True,
                "details": f"依赖未满足，跳过: {', '.join(missing)}",
            })
            step_report["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            return step_report
        step_report["status"] = "blocked"
        step_report["evidence_state"] = "blocked"
        step_report["precheck_failed"] = True
        step_report["missing_vars"] = missing
        step_report["failure_classification"] = {
            "category": "dependency_unresolved",
            "evidence": [f"未解析变量: {', '.join(missing)}", "请求未发送（依赖链断裂，而非接口缺陷）"],
            "confidence": 0.95,
        }
        step_report["assertions"].append({
            "type": "dependency_precheck", "passed": False,
            "error": f"变量未解析: {', '.join(missing)}",
        })
        step_report["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        return step_report

    expected_status = step.get("expected_status")
    if expected_status is not None and "status_code" not in assertions:
        assertions = {**assertions, "status_code": expected_status}

    auth_headers = auth_handler.resolve(auth_ref)
    merged_headers = {**auth_headers, **req_headers}

    if retry_cfg and method not in _IDEMPOTENT_METHODS and retry_cfg.get("on_error_only", True):
        log.warning("非幂等接口 %s %s 启用了 retry (可能重复执行产生脏数据)", method, path)

    start_ts = time.time()
    max_attempts = retry_cfg.get("max_attempts", 1) if retry_cfg else 1
    interval_ms = retry_cfg.get("interval_ms", 1000) if retry_cfg else 1000
    on_error_only = retry_cfg.get("on_error_only", True) if retry_cfg else True
    poll_until = retry_cfg.get("poll_until") if retry_cfg else None

    last_response: requests.Response | None = None
    last_exception: str | None = None

    for attempt in range(1, max_attempts + 1):
        step_report["retry"]["attempts"] = attempt
        try:
            # 方法覆盖（N8_001 等）：用 X-HTTP-Method-Override 头声明目标方法，
            # 实际仍以原方法发送，避免被路由到同路径的其他已注册方法。
            # 注意：Spring 默认不启用该头，服务端可能忽略；此时请求等价于"原方法
            # 正常调用"，断言只校验"未返回 5xx"，不强制 4xx。
            send_headers = merged_headers
            override = step.get("method_override")
            if override and override.upper() != method:
                send_headers = {**merged_headers, "X-HTTP-Method-Override": override.upper()}
            resp = _do_http_request(method, base_url + resolved_path, send_headers, req_query,
                                    req_body, timeout_ms / 1000.0)
            last_response = resp
            # 失败根因诊断（diagnose.py）需要请求上下文复现失败；仅记录脱敏后的
            # 请求头/查询/请求体，供失败明细持久化，不影响执行逻辑。
            step_report["request_headers"] = _redact_headers(send_headers)
            step_report["request_query"] = req_query
            step_report["request_body"] = req_body
        except requests.RequestException as exc:
            last_exception = str(exc)
            if attempt < max_attempts:
                time.sleep(interval_ms / 1000.0)
                continue
            break

        if poll_until and not on_error_only:
            poll_assertion = poll_until.get("assertion", {})
            poll_ok = _quick_assert(resp, poll_assertion, vars_pool)
            if poll_ok:
                break
            if attempt < max_attempts:
                time.sleep(interval_ms / 1000.0)
                continue
            break

        if on_error_only:
            if resp.status_code >= 500 and attempt < max_attempts:
                time.sleep(interval_ms / 1000.0)
                continue
            break

    step_report["retry"]["total_ms"] = round((time.time() - start_ts) * 1000, 1)

    if last_response is None:
        # P0（Awesome QA Skills）：环境异常（连接失败/超时/未收到响应）不是被测服务缺陷，
        # 不得写成 failed 误判为断言失败，拆为独立 error 状态并标记 evidence_state。
        step_report["status"] = "error"
        step_report["evidence_state"] = "error"
        step_report["assertions"].append({
            "type": "http_request", "passed": False, "error": last_exception or "unknown",
        })
        step_report["failure_classification"] = {
            "category": "environment_unavailable",
            "evidence": [last_exception or "unknown", "未收到 HTTP 响应，属环境/连接异常而非接口缺陷"],
            "confidence": 0.95,
        }
        return step_report

    resp = last_response
    step_report["http_response"] = {
        "status_code": resp.status_code,
        "content_type": resp.headers.get("Content-Type", ""),
        # P1-10：响应体落盘前统一脱敏（JSON 递归 / 文本正则），避免 token、手机号等泄露
        "body_truncated": redact_body_text(resp.text, 500),
    }

    produces = step.get("produces_context")
    api_id = step.get("_api_id") or step.get("api_id") or ""
    if produces and api_id:
        try:
            resp_body = resp.json()
            vars_pool.set_context_response(api_id, resp_body)
            step_report["context_produced"] = api_id
        except Exception:
            pass

    all_assertions: list[dict] = []
    all_assertions.append(run_status_assertion(resp, assertions, vars_pool))
    all_assertions.extend(run_jsonpath_assertions(resp, assertions, vars_pool))
    all_assertions.extend(run_header_assertions(resp, assertions))
    all_assertions.append(run_schema_assertion(resp, assertions))

    extract_results = extract_vars(resp, step.get("extract"), vars_pool, producer=step_name)
    step_report["extract_results"] = extract_results

    required_failed = [r for r in extract_results
                       if not r.get("extracted") and r.get("required", True)]
    if required_failed:
        all_assertions.append({
            "type": "extract_required", "passed": False,
            "error": "; ".join(f"{r.get('name')}: {r.get('error', '')}" for r in required_failed),
        })

    db_results = run_db_asserts(db_helper, db_asserts, vars_pool)
    step_report["db_results"] = db_results

    assertion_passed = all(a.get("passed", True) for a in all_assertions)
    db_passed = all(a.get("passed", True) for a in db_results)
    step_report["assertions"] = all_assertions

    if assertion_passed and db_passed:
        step_report["status"] = "passed"
        step_report["evidence_state"] = "executed"
    elif evidence_kind == "inference":
        step_report["status"] = "failed_inference_assertion"
        step_report["evidence_state"] = "executed"
        # P0-5: 负向推断步骤的失败是"被测服务未按预期拒绝非法输入"，
        # 属于被测服务缺陷，不应被后续步骤当作前置失败传染（test_fragile）。
        step_report["failure_classification"] = _classify_failure(step_report, step, [])
    else:
        step_report["status"] = "failed"
        step_report["evidence_state"] = "executed"

    if step_report["status"] in ("failed", "failed_inference_assertion") and required_failed:
        step_report["failure_classification"] = {
            "category": "dependency_extract_failed",
            "evidence": [f"必需变量提取失败: {', '.join(r.get('name', '') for r in required_failed)}",
                         "下游 step 无法获得真实 ID，串联结果不可信"],
            "confidence": 0.9,
        }

    step_report["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    return step_report
