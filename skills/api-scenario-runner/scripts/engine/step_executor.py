"""Step 执行器 — HTTP 请求 + Retry 循环 + 断言编排 + 失败分类。"""
from __future__ import annotations

import datetime as dt
import json
import logging
import random
import re
import threading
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
from .db_helper import DbHelper, _sanitize_identifier, run_db_asserts
from .extractor import extract_vars
from .redact import redact_body_text, redact_headers, redact_payload
from .security_check import _step_safety_check
from .variable_pool import VariablesPool

log = logging.getLogger("engine.step")

_IDEMPOTENT_METHODS = {"GET", "HEAD", "OPTIONS"}
_VAR_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class RequestThrottle:
    """T1：全局请求节流（可选）。发起请求前强制最小间隔 + 随机抖动。

    默认 min_interval_ms=jitter_ms=0 时 `wait()` 立即返回 0，完全不改变行为。
    等待时长由调用方从 step 计时里扣除，避免污染 duration/超时口径。
    """

    def __init__(self, min_interval_ms: float = 0, jitter_ms: float = 0,
                 clock=None, sleep=None, uniform=None) -> None:
        self.min_interval_ms = max(0.0, float(min_interval_ms or 0))
        self.jitter_ms = max(0.0, float(jitter_ms or 0))
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._uniform = uniform or random.uniform
        self._lock = threading.Lock()
        self._next_allowed_ms = 0.0

    @property
    def enabled(self) -> bool:
        return self.min_interval_ms > 0 or self.jitter_ms > 0

    def wait(self) -> float:
        """按需等待，返回实际等待毫秒数（0 表示未等待）。"""
        if not self.enabled:
            return 0.0
        with self._lock:
            now_ms = self._clock() * 1000.0
            delay_ms = max(0.0, self._next_allowed_ms - now_ms)
            if self.jitter_ms > 0:
                delay_ms += self._uniform(0.0, self.jitter_ms)
            if delay_ms > 0:
                self._sleep(delay_ms / 1000.0)
            # 下一允许时刻从"本次实际发起时刻"起算，间隔不会被请求耗时吃掉
            self._next_allowed_ms = self._clock() * 1000.0 + self.min_interval_ms
            return delay_ms

    def reset(self) -> None:
        with self._lock:
            self._next_allowed_ms = 0.0


# 进程级当前节流器（由 engine_runner 按 CLI 参数配置；默认关闭）
_THROTTLE = RequestThrottle()


def configure_throttle(min_interval_ms: float = 0, jitter_ms: float = 0) -> RequestThrottle:
    """配置全局请求节流器（默认参数等价于关闭）。"""
    global _THROTTLE
    _THROTTLE = RequestThrottle(min_interval_ms, jitter_ms)
    return _THROTTLE


def current_throttle() -> RequestThrottle:
    return _THROTTLE


# K1（借鉴 AI 接口测试平台第 4/5 篇）：环境受阻归因档。
# 502/503/504 与网关/代理返回的错误页属"环境或上游未就绪"，不是被测接口缺陷；
# 仅在 500 且响应体带网关/代理特征时降级，带业务异常栈的 500 仍判 real_bug。
_ENV_GATEWAY_STATUS = {502, 503, 504}
_ENV_GATEWAY_MARKERS = (
    "bad gateway", "service unavailable", "gateway timeout",
    "no healthy upstream", "upstream connect error",
)
_ENV_PROXY_MARKERS = ("nginx", "openresty", "tengine", "haproxy", "envoy")
_ENV_HTML_MARKERS = ("<html", "<!doctype html")
_ENV_PATH_MISROUTE_MARKERS = ("no handler found", "no mapping for", "whitelabel error page")


def _expects_5xx(expected_status: Any) -> bool:
    """期望本身声明 5xx（负向契约允许）时不按环境受阻降级。"""
    values = expected_status if isinstance(expected_status, list) else [expected_status]
    ints = [v for v in values if isinstance(v, int)]
    return bool(ints) and all(500 <= v < 600 for v in ints)


def _env_blocked_verdict(http_resp: dict, actual_status: Any,
                         expected_status: Any) -> dict | None:
    """环境受阻归类（纯规则）：命中返回 classification，未命中返回 None。"""
    if _expects_5xx(expected_status):
        return None
    body = str(http_resp.get("body_truncated") or "")
    lower = body.lower()
    ctype = str(http_resp.get("content_type") or "").lower()
    snippet = body[:160].replace("\n", " ")
    is_html = "text/html" in ctype or any(m in lower for m in _ENV_HTML_MARKERS)
    gateway_marked = any(m in lower for m in _ENV_GATEWAY_MARKERS)
    proxy_marked = any(m in lower for m in _ENV_PROXY_MARKERS)

    if actual_status in _ENV_GATEWAY_STATUS:
        return {
            "category": "environment_unavailable",
            "evidence": [f"status={actual_status}（网关/上游不可用，非接口缺陷）",
                         f"body: {snippet}" if snippet else "body: <空>"],
            "confidence": 0.92,
        }
    if isinstance(actual_status, int) and 500 <= actual_status < 600 \
            and (gateway_marked or proxy_marked):
        return {
            "category": "environment_unavailable",
            "evidence": [f"status={actual_status}，响应含网关/代理特征",
                         f"body: {snippet}"],
            "confidence": 0.90,
        }
    if actual_status == 200 and is_html and (proxy_marked or gateway_marked):
        return {
            "category": "environment_unavailable",
            "evidence": ["HTTP 200 但响应为网关/代理 HTML 页，非接口 JSON",
                         f"body: {snippet}"],
            "confidence": 0.85,
        }
    if actual_status == 404 and any(m in lower for m in _ENV_PATH_MISROUTE_MARKERS):
        return {
            "category": "param_invalid",
            "evidence": ["404 且响应为'未找到处理器/白标错误页'（路径前缀或路由不匹配）",
                         f"body: {snippet}"],
            "confidence": 0.75,
        }
    return None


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


# 第零批（假绿修复）：正向步骤的字段级业务断言操作符。
# 这些断言失败代表「响应字段与契约不一致」，属被测服务业务缺陷；
# not_exists 归负向/可选字段语义，由 _classify_failure 的负向分支处理，不在此列。
_BUSINESS_FIELD_OPERATORS = {
    "eq", "ne", "in", "gt", "ge", "lt", "le", "contains", "regex",
    "exists", "type", "len_eq", "len_gt", "len_ge", "len_le", "count_eq",
}


def _classify_failure(sr: dict, step: dict, prev_steps: list[dict],
                      env_blocked_heuristic: bool = True) -> dict:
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

    # K1：环境受阻归因（默认开启，--no-env-blocked-heuristic 关闭）。
    # 必须晚于前置步骤传染判定、早于 real_bug 判定，避免网关不可用污染缺陷率。
    if env_blocked_heuristic:
        _env = _env_blocked_verdict(http_resp, actual_status, expected_status)
        if _env:
            return _env

    # 业务码包装的鉴权失败：不少服务把鉴权错误包成 HTTP 200 + 非 0 业务码
    # （如 code=40101 / msg="未认证或 token 无效"）。此时响应体明确是鉴权语义，
    # 属用例/环境缺凭据（auth_missing），不得判成被测服务业务缺陷。
    # 仅对非负向、非推断步骤生效，且必须有业务码 + 鉴权关键字双重证据。
    if actual_status is not None and 200 <= actual_status < 400 \
            and not ("negative" in (step.get("tags") or [])
                     or "inference" in (step.get("tags") or [])):
        _body_obj: dict | None = None
        if isinstance(body_text, str) and body_text.lstrip().startswith("{"):
            try:
                _parsed = json.loads(body_text)
                if isinstance(_parsed, dict):
                    _body_obj = _parsed
            except ValueError:
                _body_obj = None
        if _body_obj is None and isinstance(body_text, str):
            # 截断的响应体可能不是合法 JSON，用关键字兜底提取 code/msg
            _mc = re.search(r'"code"\s*:\s*"?(-?\d+)"?', body_text)
            _mm = re.search(r'"(?:msg|message)"\s*:\s*"([^"]{0,120})"', body_text)
            if _mc and _mm:
                _body_obj = {"code": _mc.group(1), "msg": _mm.group(1)}
        if _body_obj is not None:
            _bcode = _body_obj.get("code")
            _bmsg = str(_body_obj.get("msg") or _body_obj.get("message")
                        or _body_obj.get("error") or "")
            _auth_msg_pats = (
                r"未认证", r"未登录", r"未授权", r"登录(?:失效|已过期|超时)",
                r"token.{0,10}(?:无效|过期|失效|缺失|非法|错误)",
                r"unauthori[sz]ed", r"authentication\s+required", r"access\s+denied",
                # 权限不足同样属于凭证/角色配置问题（账号角色与接口要求不匹配）
                r"需要.{0,10}角色", r"权限不足", r"无权限", r"没有权限",
                r"forbidden", r"permission\s+denied", r"insufficient\s+permission",
            )
            # 请求侧输入不合法（参数校验 / 请求体解析 / 凭据错误）：
            # 正向场景出现这类业务码说明用例构造的请求不满足接口契约，服务端拒绝是正确行为，
            # 不得归类为被测服务业务缺陷（否则 40001/40002/40004 全被误报成 real_bug）。
            _param_msg_pats = (
                r"参数.{0,6}(?:错误|非法|无效|不合法|缺失|不能为空|校验)",
                r"不能为空", r"必填", r"长度必须", r"长度应在", r"格式应",
                r"格式错误", r"格式不正确", r"类型错误", r"校验失败",
                r"^\s*[A-Za-z_][\w]*\s*[:：]",       # 字段级校验（username: ...）
                # 中文业务校验消息（缺字段 / 非法枚举值 / 必填约束 / 值不存在等）
                r"缺少", r"缺失", r"非法", r"无效", r"不合法",
                r"必须(?:为|是|包含|大于|小于|等于|在|以|提供)",
                r"不能超过", r"超出.{0,6}(?:范围|限制|长度)", r"应为",
                r"不支持", r"不存在", r"未找到", r"重复", r"已存在",
                r"未知.{0,10}(?:开关|参数|状态|类型|枚举)",
                r"invalid\s+param", r"validation", r"must\s+not\s+be",
                r"请求体类型", r"JSON\s*解析错误", r"json\s*parse",
                r"parse\s+error", r"malformed", r"bad\s+request",
                r"unsupported\s+media\s+type", r"method\s+not\s+allowed",
            )
            _cred_msg_pats = (
                r"用户名或密码错误", r"密码错误", r"账号不存在", r"用户不存在",
                r"bad\s+credentials", r"login\s+failed", r"invalid\s+password",
            )
            _non_success = _bcode is not None and not (
                isinstance(_bcode, bool) or _bcode == 0 or _bcode == "0")
            if _non_success and any(re.search(p, _bmsg, re.I) for p in _auth_msg_pats):
                return {
                    "category": "auth_missing",
                    "evidence": [
                        f"HTTP {actual_status} 但业务码={_bcode!r} 提示鉴权/权限失败：{_bmsg[:80]}",
                        "鉴权凭证/角色缺失属于用例或环境问题，不判被测服务业务缺陷",
                    ],
                    "confidence": 0.85,
                }
            if _non_success and any(re.search(p, _bmsg, re.I) for p in _cred_msg_pats):
                return {
                    "category": "auth_missing",
                    "evidence": [
                        f"HTTP {actual_status} 但业务码={_bcode!r} 提示登录凭据错误：{_bmsg[:80]}",
                        "账号/密码不匹配属于测试数据问题，不判被测服务业务缺陷",
                    ],
                    "confidence": 0.85,
                }
            if _non_success and any(re.search(p, _bmsg, re.I) for p in _param_msg_pats):
                return {
                    "category": "param_invalid",
                    "evidence": [
                        f"HTTP {actual_status} 但业务码={_bcode!r} 提示请求参数/协议不合法：{_bmsg[:80]}",
                        "请求侧输入不合法属用例构造问题（非服务端缺陷），服务端拒绝为正确行为",
                    ],
                    "confidence": 0.82,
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
            # B5：assertion_engine 产出的类型是 "schema"，历史判断写的是 "json_schema"，
            # 导致 schema 断言失败永远走不到该分类分支（死代码）；两种写法都兼容。
            if a.get("type") in ("schema", "json_schema"):
                return {
                    "category": "env_drift",
                    "evidence": [f"schema 断言失败: {(a.get('error') or a.get('details') or '')[:200]}"],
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

    # 第零批（假绿修复）：HTTP 状态符合预期、仅字段断言失败 → 业务缺陷。
    # 此前这类失败一律落到 unknown 观察项，聚合阶段被降级为 passed_with_skips、退出码 0，
    # 使「期望业务码 0、实际 1001」「期望金额 100、实际 99」等真实业务错误被吞成绿灯。
    # 环境受阻/鉴权/参数校验/前置传染已在上方各分支先行拦截；
    # 负向步骤（服务端本该拒绝）与推断型步骤的失败语义不同，不在此列。
    _tags = step.get("tags") or []
    _is_negative_step = "negative" in _tags or "inference" in _tags
    _status_matched = expected_status is None or (
        isinstance(expected_status, int) and actual_status == expected_status
    ) or (
        isinstance(expected_status, list) and actual_status in expected_status
    )
    if not _is_negative_step and step.get("evidence_kind", "fact") != "inference" \
            and _status_matched:
        _field_fails = [
            a for a in sr.get("assertions", [])
            if not a.get("passed", True)
            and a.get("type") in ("jsonpath", "header")
            and a.get("operator", "eq") in _BUSINESS_FIELD_OPERATORS
        ]
        if _field_fails:
            return {
                "category": "real_bug",
                "evidence": [
                    f"{a.get('path') or a.get('name')} {a.get('operator', 'eq')} "
                    f"期望 {a.get('expected')!r}，实际 {a.get('actual')!r}"
                    for a in _field_fails[:3]
                ] + [f"共 {len(_field_fails)} 条业务字段断言失败"
                     f"（HTTP {actual_status} 符合预期，响应字段与契约不一致）"],
                "confidence": 0.85,
            }

    # N2（第零批遗漏）：HTTP 断言通过、但 DB 断言失败 → 接口返回成功而落库状态与契约
    # 不一致，属被测服务业务缺陷。此前这类失败只落 unknown 观察项，场景被降级为
    # passed_with_skips 且退出码 0，真实数据缺陷被吞成绿灯。
    _db_failed = [r for r in (sr.get("db_results") or [])
                  if r.get("state") == "failed" and r.get("operator")]
    if _db_failed and not _is_negative_step \
            and step.get("evidence_kind", "fact") != "inference" and _status_matched:
        return {
            "category": "real_bug",
            "evidence": [
                f"DB 断言失败: {r.get('table') or '-'} {r.get('operator')} "
                f"期望 {r.get('expected')!r}，实际 {r.get('actual')!r}"
                for r in _db_failed[:3]
            ] + [f"共 {len(_db_failed)} 条 DB 断言失败"
                 f"（HTTP {actual_status} 与接口断言已通过，落库数据与契约不一致）"],
            "confidence": 0.85,
        }

    return {
        "category": "unknown",
        "evidence": [f"status={actual_status}", f"expected={expected_status}"],
        "confidence": 0.30,
    }


def _header_lookup(headers: dict | None, name: str) -> str:
    for k, v in (headers or {}).items():
        if str(k).lower() == name.lower():
            return str(v)
    return ""


def _drop_header(headers: dict, name: str) -> None:
    for k in list(headers.keys()):
        if str(k).lower() == name.lower():
            headers.pop(k, None)


def _do_http_request(method: str, url: str, headers: dict, query: dict,
                     body: Any, timeout: float) -> requests.Response:
    headers = dict(headers or {})
    query = dict(query or {})
    kwargs: dict[str, Any] = {"headers": headers, "params": query, "timeout": timeout}
    content_type = _header_lookup(headers, "Content-Type").lower()
    upload_method = method.upper() in ("POST", "PUT", "PATCH")

    # P0-3: 文件上传接口（@RequestParam MultipartFile）需要 multipart/form-data。
    # file 可能在 body 或 query 中，检测后转为 multipart 上传测试文件。
    file_field = None
    if isinstance(body, dict) and "file" in body and len(body) <= 3:
        file_field = body.get("file")
    elif "file" in query:
        file_field = query.get("file")
        query = {k: v for k, v in query.items() if k != "file"}
        kwargs["params"] = query

    if upload_method and "multipart/form-data" in content_type:
        # consumes=multipart/form-data：把 body 拆成文件 part（文件名样式/文件类字段）
        # 与普通表单 part；Content-Type 交给 requests 重新生成带 boundary 的头。
        files: dict[str, Any] = {}
        data: dict[str, Any] = {}
        body_dict = body if isinstance(body, dict) else ({"body": body} if body is not None else {})
        for k, v in body_dict.items():
            if v in (None, ""):
                continue
            sv = str(v)
            if (re.search(r"\.(txt|json|xml|csv|png|jpg|bin)$", sv, re.I)
                    or any(tok in str(k).lower() for tok in ("file", "avatar", "docs", "image", "upload"))):
                files[k] = (sv, b"test file content for api verification", "application/octet-stream")
            else:
                data[k] = sv
        if not files:
            files = {"file": ("test.txt", b"test file content for api verification", "text/plain")}
        _drop_header(headers, "Content-Type")
        kwargs["headers"] = headers
        kwargs["files"] = files
        if data:
            kwargs["data"] = data
    elif file_field is not None and upload_method:
        import io
        file_name = file_field if isinstance(file_field, str) and file_field else "test.txt"
        file_bytes = io.BytesIO(b"test file content for api verification")
        kwargs["files"] = {"file": (file_name, file_bytes, "text/plain")}
        _drop_header(headers, "Content-Type")
        kwargs["headers"] = headers
    elif body is not None and upload_method:
        if "application/x-www-form-urlencoded" in content_type:
            # 表单提交：必须走 urlencoded 编码，发 JSON 会被服务端按内容类型拒绝
            kwargs["data"] = body if isinstance(body, dict) else {"data": body}
        elif ("application/xml" in content_type or "text/xml" in content_type
              or "text/plain" in content_type):
            kwargs["data"] = (json.dumps(body, ensure_ascii=False)
                              if isinstance(body, (dict, list)) else body)
        elif isinstance(body, (dict, list)):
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


def _run_data_prechecks(prechecks: list[dict], db_helper: DbHelper,
                        vars_pool: VariablesPool) -> dict:
    """D8：发请求前的只读数据自检（唯一键是否已存在 / 外键是否可解析）。

    DB 不可用时整体跳过并告警，绝不阻断主流程（未配库项目行为不变）。
    """
    if not db_helper.connect():
        return {"results": [], "blocked": [], "skipped": "DB 未连接，数据自检跳过"}
    results: list[dict] = []
    blocked: list[dict] = []
    for pc in prechecks:
        if not isinstance(pc, dict):
            continue
        kind = pc.get("kind")
        table = _sanitize_identifier(pc.get("table") or "")
        column = _sanitize_identifier(pc.get("column") or "")
        field = pc.get("field") or ""
        if kind not in ("unique_absent", "fk_exists") or not table or not column:
            continue
        value = vars_pool.resolve("${" + field + "}") if field else None
        if value is None or "$" in str(value) or value == "":
            results.append({"kind": kind, "field": field, "state": "unavailable",
                            "detail": "字段值未解析，自检跳过"})
            continue
        rows = db_helper.query(f"SELECT COUNT(*) AS cnt FROM {table} WHERE {column} = %s",
                               (value,))
        if rows and "cnt" in rows[0]:
            count = int(rows[0].get("cnt") or 0)
        else:
            count = len(rows)
        ok = count == 0 if kind == "unique_absent" else count > 0
        entry = {"kind": kind, "field": field, "table": table, "column": column,
                 "count": count, "state": "verified" if ok else "failed"}
        results.append(entry)
        if not ok:
            detail = (f"唯一键已存在：{table}.{column} 命中 {count} 行（重复创建会 409）"
                      if kind == "unique_absent"
                      else f"外键不存在：{table}.{column} 无匹配行（服务端会因父记录缺失拒绝）")
            blocked.append({**entry, "detail": detail})
    return {"results": results, "blocked": blocked}


def execute_step(step: dict, base_url: str, vars_pool: VariablesPool,
                 auth_handler: AuthHandler, db_helper: DbHelper,
                 evidence_kind: str = "fact", phase: str = "steps",
                 failed_producers: set[str] | None = None,
                 env_blocked_heuristic: bool = True,
                 allow_extract_deep_search: bool = False,
                 throttle: "RequestThrottle | None" = None,
                 require_db_anchor: bool = True) -> dict:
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

    # D8：执行前的数据自检（唯一键是否已存在 / 外键是否可解析）。
    # 只读检查；DB 不可用时跳过告警，不阻断主流程。
    precheck_cfg = step.get("data_precheck") or []
    if precheck_cfg:
        pc = _run_data_prechecks(precheck_cfg, db_helper, vars_pool)
        step_report["data_precheck"] = {"results": pc["results"], "blocked": pc["blocked"]}
        if pc.get("skipped"):
            step_report["data_precheck"]["skipped"] = pc["skipped"]
            log.warning("D8 数据自检跳过（不阻断）: %s", pc["skipped"])
        if pc["blocked"]:
            step_report["status"] = "blocked"
            step_report["evidence_state"] = "blocked"
            step_report["precheck_failed"] = True
            step_report["needs_input"] = True
            step_report["failure_classification"] = {
                "category": "data_precheck_failed",
                "evidence": [b.get("detail", "") for b in pc["blocked"]],
                "confidence": 0.9,
            }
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
    _throttle = throttle if throttle is not None else _THROTTLE
    throttle_wait_ms = 0.0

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
            # T1：发起请求前的最小间隔 + 抖动（默认关闭，等待不计入 step 计时）
            _wait_ms = _throttle.wait()
            if _wait_ms:
                throttle_wait_ms += _wait_ms
            resp = _do_http_request(method, base_url + resolved_path, send_headers, req_query,
                                    req_body, timeout_ms / 1000.0)
            last_response = resp
            # 失败根因诊断（diagnose.py）需要请求上下文复现失败；仅记录脱敏后的
            # 请求头/查询/请求体，供失败明细持久化，不影响执行逻辑。
            # P0-1：此处曾用未脱敏的 req_query / req_body 覆盖上方写入的脱敏值，
            # 导致密码、token 等明文落入 execution_report.json；三处统一走脱敏函数。
            step_report["request_headers"] = _redact_headers(send_headers)
            step_report["request_query"] = redact_payload(req_query)
            step_report["request_body"] = redact_payload(req_body)
        except requests.RequestException as exc:
            last_exception = str(exc)
            # S6：非幂等方法（POST/PATCH 等）在网络异常下无法判断服务端是否已处理，
            # 重试可能重复造数；一律不重试，直接按 environment_unavailable 记录。
            if method in _IDEMPOTENT_METHODS and attempt < max_attempts:
                time.sleep(interval_ms / 1000.0)
                continue
            if attempt < max_attempts and method not in _IDEMPOTENT_METHODS:
                log.warning("非幂等接口 %s %s 网络异常，不重试（避免重复造数）: %s",
                            method, path, exc)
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
                # M5：非幂等方法收到 5xx 说明服务端可能已提交（只是响应失败），
                # 重试会重复建单/重复扣款；仅幂等方法允许按 on_error_only 重试。
                if method in _IDEMPOTENT_METHODS:
                    time.sleep(interval_ms / 1000.0)
                    continue
                log.warning("非幂等接口 %s %s 收到 %s，不重试（服务端可能已提交）",
                            method, path, resp.status_code)
            break

    step_report["retry"]["total_ms"] = round(
        max(0.0, (time.time() - start_ts) * 1000 - throttle_wait_ms), 1)
    # T1：节流等待单独留痕，不污染 duration/性能趋势（默认关闭时不输出）
    if throttle_wait_ms:
        step_report["throttle_wait_ms"] = round(throttle_wait_ms, 1)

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
        except Exception as exc:
            # 响应不是合法 JSON 时该步无法产出上下文，后续依赖会走 dependency_unresolved；
            # 这里留痕，便于区分「接口坏了」和「场景串联断了」
            log.debug("步骤 %s 响应无法解析为 JSON，跳过上下文产出: %s", api_id, exc)

    all_assertions: list[dict] = []
    all_assertions.append(run_status_assertion(resp, assertions, vars_pool))
    all_assertions.extend(run_jsonpath_assertions(resp, assertions, vars_pool))
    all_assertions.extend(run_header_assertions(resp, assertions))
    all_assertions.append(run_schema_assertion(resp, assertions))

    extract_results = extract_vars(resp, step.get("extract"), vars_pool, producer=step_name,
                                   allow_deep_search=allow_extract_deep_search)
    step_report["extract_results"] = extract_results
    # K6：深搜兜底候选只留痕（默认不注入），仅在存在时输出
    _fallback = [r.get("fallback_candidate") for r in extract_results
                 if r.get("fallback_candidate")]
    if _fallback:
        step_report["fallback_candidates"] = _fallback

    required_failed = [r for r in extract_results
                       if not r.get("extracted") and r.get("required", True)]
    if required_failed:
        all_assertions.append({
            "type": "extract_required", "passed": False,
            "error": "; ".join(f"{r.get('name')}: {r.get('error', '')}" for r in required_failed),
        })

    db_results = run_db_asserts(db_helper, db_asserts, vars_pool,
                                require_anchor=require_db_anchor)
    step_report["db_results"] = db_results

    # Z1/Z2：数据侧取证记账。unavailable（未连库/驱动缺失/锚定值缺失）不计通过；
    # R2：默认要求锚定，未锚定的弱证据也记 unavailable + unanchored，供门禁/报告识别。
    _db_unavailable = [r for r in db_results if r.get("state") == "unavailable"]
    _anchor_declared = any(isinstance(da, dict) and isinstance(da.get("anchor"), dict)
                           and da.get("anchor") for da in (db_asserts or []))
    _db_anchor_required = [r for r in db_results if r.get("anchor_required")]
    if _db_unavailable or _anchor_declared or _db_anchor_required:
        _data_evidence: dict = {}
        if _db_unavailable:
            _data_evidence["unavailable"] = [
                {"table": r.get("table"), "reason": r.get("details", "")}
                for r in _db_unavailable
            ]
        if _anchor_declared or _db_anchor_required:
            _data_evidence["anchored"] = sum(1 for r in db_results if r.get("anchored"))
            _data_evidence["unanchored"] = sum(
                1 for r in db_results
                if r.get("anchor_required") or (_anchor_declared and not r.get("anchored")))
        step_report["data_evidence"] = _data_evidence

    assertion_passed = all(a.get("passed", True) for a in all_assertions)
    # 三态口径：只有 failed 参与失败判定，unavailable 既不判失败也不判通过
    db_failed = any(r.get("state") == "failed" for r in db_results)
    step_report["assertions"] = all_assertions

    if assertion_passed and not db_failed and _db_unavailable:
        # 断言通过但数据侧取证不可用 → 无法证明数据落地，记 not_verified
        step_report["status"] = "not_verified"
        step_report["evidence_state"] = "executed"
        step_report["failure_classification"] = {
            "category": "data_evidence_unavailable",
            "evidence": [f"{len(_db_unavailable)} 条 db_asserts 取证不可用（DB 未连接/锚定值未解析）",
                         "HTTP 断言已通过，但数据侧无法证明，不计入通过"],
            "confidence": 0.95,
        }
    elif assertion_passed and not db_failed:
        step_report["status"] = "passed"
        step_report["evidence_state"] = "executed"
    elif evidence_kind == "inference":
        step_report["status"] = "failed_inference_assertion"
        step_report["evidence_state"] = "executed"
        # P0-5: 负向推断步骤的失败是"被测服务未按预期拒绝非法输入"，
        # 属于被测服务缺陷，不应被后续步骤当作前置失败传染（test_fragile）。
        step_report["failure_classification"] = _classify_failure(
            step_report, step, [], env_blocked_heuristic=env_blocked_heuristic)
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
