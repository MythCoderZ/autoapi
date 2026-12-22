#!/usr/bin/env python3
"""api-negative-scenario-modeler v5 — 从 enriched_registry.negative_scenarios 生成负向 + 回归 scenario YAML。

用法:
    python neg_modeler.py --registry enriched_registry.json --odg odg.json --output out_dir
            [--change-context cc.json] [--focus "POST /api/users/*"]

产出: scenarios/negative/*.yaml  scenarios/regression/*.yaml  negative_injection_report.md
"""
from __future__ import annotations

import argparse
import fnmatch
import glob as glob_mod
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("neg_modeler")

# 环境依赖校验：bootstrap 位于 api-test-pipeline/（编排层），子项目单独运行也引用之。
# 与 modeler 一致：导入期不 sys.exit（会杀掉导入方），只记录标志，由 main() 以 rc=3 退出。
_DEPS_OK = True
try:
    _root = Path(__file__).resolve().parent.parent.parent  # API 根
    sys.path.insert(0, str(_root / "api-test-pipeline"))
    from bootstrap import ensure_deps
    if not ensure_deps():
        log.error("核心依赖缺失且自动安装失败，请手动安装：pip install PyYAML")
        _DEPS_OK = False
except ImportError:
    log.error("bootstrap 缺失，无法校验依赖；请确认 api-test-pipeline 包含 bootstrap.py")
    _DEPS_OK = False


def _load_json(fp: str) -> dict:
    with open(fp, encoding="utf-8") as f:
        return json.load(f)


def _save_yaml(fp: str, obj: Any) -> None:
    class _StrDumper(yaml.SafeDumper):
        def ignore_aliases(self, data): return True
    def _str_presenter(dumper, data):
        if "\n" in data:
            return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
        return dumper.represent_scalar("tag:yaml.org,2002:str", data)
    _StrDumper.add_representer(str, _str_presenter)
    with open(fp, "w", encoding="utf-8") as f:
        yaml.dump(obj, f, allow_unicode=True, sort_keys=False, Dumper=_StrDumper, default_flow_style=False)


def _sanitize_id(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", s)


def _api_key(intf: dict) -> str:
    """接口唯一键：method + full_path 的短哈希，避免 controller+method 命名冲突。"""
    import hashlib
    raw = f"{intf.get('method', '')} {intf.get('full_path', '')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


def _split_endpoint(endpoint: str) -> tuple[str, str]:
    parts = (endpoint or "").strip().split(" ", 1)
    if len(parts) == 2:
        return parts[0].upper(), parts[1]
    return "POST", endpoint or "/login"


# ── 核心: 为每个接口生成 N1~N8 负向场景 ─────────────────────────────

def _call_graph_edges(odg: dict | None) -> list[dict]:
    """统一调用图边来源：优先 odg.lightweight_call_graph.edges，缺失时回退 odg.edges。

    历史上 focus 上游扩展读 odg.edges、回归场景读 lightweight_call_graph.edges，
    odg.json 只带其中一种时两者结论不一致（回归无边、focus 却能扩展），这里统一。
    """
    odg = odg or {}
    edges = (odg.get("lightweight_call_graph") or {}).get("edges") or []
    if not edges:
        edges = odg.get("edges") or []
    return edges


def _focus_regex(pattern: str) -> "re.Pattern[str] | None":
    """编译 focus 模式；非法正则返回 None，调用方退化为字面量子串匹配。"""
    try:
        return re.compile(pattern)
    except re.error as exc:
        log.warning("  focus 模式不是合法正则，按字面量匹配: %s (%s)", pattern, exc)
        return None


def build_negative_scenarios(registry: dict, odg: dict,
                             focus_apis: list[str] | None,
                             business_rules: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    """返回 (negative_scenarios, regression_scenarios)。"""
    intfs = registry["interfaces"]
    if focus_apis:
        focus_set = set(focus_apis)
        patterns = [(raw, _focus_regex(raw)) for raw in focus_apis]
        intfs = [
            i for i in intfs
            if i["id"] in focus_set
            or any((rx.search(i["id"]) if rx else raw in i["id"]) for raw, rx in patterns)
        ]

    negative_scenarios = []
    regression_scenarios = []

    for intf in intfs:
        neg_sc = _build_interface_negative_scenario(intf, registry, business_rules)
        if neg_sc:
            negative_scenarios.append(neg_sc)

    edges = _call_graph_edges(odg)
    for intf in intfs:
        reg_sc = _build_interface_regression_scenario(intf, edges, registry)
        if reg_sc:
            regression_scenarios.append(reg_sc)

    return negative_scenarios, regression_scenarios


def _inject_exception_neg_rules(intf: dict, limit: int = 3) -> list[dict]:
    """把 GlobalExceptionHandler 映射注入为 N7 规则：按异常类型去重并限流（P2-7）。

    只注入**可被接口输入形状确定性触发**的异常，避免产生必然落空的假设性断言
    （如对全 optional 的 DTO 发送 {} 无法触发 ConstraintViolation/NotReadable）。
    """
    exc_mappings = intf.get("exception_mappings") or []
    method = intf.get("method", "").upper()
    request = intf.get("request") or {}
    body_fields = request.get("body_fields") or []
    has_body = method in ("POST", "PUT", "PATCH") and bool(body_fields)
    # 有无可触发校验/反序列化异常的字段（含必填/约束字段）
    has_validate_target = any(f.get("required") or f.get("constraints") for f in body_fields) or \
        any(_is_strict_scalar_type(f.get("type", "")) for f in body_fields)
    has_strict_field = any(_is_strict_scalar_type(f.get("type", "")) for f in body_fields)

    injected = []
    seen: set[tuple[str, int]] = set()
    for em in exc_mappings:
        fqcn = em.get("exception_fqcn", "")
        status = em.get("status_code", 400)
        key = (fqcn, status)
        if key in seen:
            continue
        seen.add(key)
        if len(injected) >= limit:
            break
        short = fqcn.split(".")[-1] if fqcn else "UnknownException"

        # P3-x: 异常触发条件门控 —— 静态分析无法确定"任意 body 触发 X 异常"。
        # 仅当接口输入形状确实可能触发该类异常时才注入，否则断言必然落空（假失败）。
        if short in ("HttpMessageNotReadableException", "HttpMediaTypeNotSupportedException"):
            # 反序列化/媒体类型错误：需有 body 且存在可被解析失败的形态
            if not (has_body and (has_validate_target or has_strict_field)):
                continue
        elif short in ("ConstraintViolationException", "MethodArgumentNotValidException",
                       "BindException", "MethodArgumentTypeMismatchException"):
            # 校验类异常：需有可校验字段（必填/约束/强类型标量）
            if not (has_body and has_validate_target):
                continue
        elif short in ("MaxUploadSizeExceededException", "MaxRequestSizeExceededException"):
            # 上传/请求体大小异常：需有 multipart 或 body 输入
            if not (has_body or request.get("query_params")):
                continue
        elif short in ("AccessDeniedException", "AuthenticationException",
                       "BadCredentialsException", "AuthenticationCredentialsNotFoundException"):
            # 鉴权类异常：触发条件是无/非法 token —— 这已由 N2_001/002/003 覆盖。
            # 本步骤携带合法 auth_ref（有效 token），必然无法触发该类异常，断言必然落空，
            # 只产生假失败。跳过，避免与 N2 冗余。
            continue
        elif short in ("BusinessException", "ServiceException", "DuplicateKeyException",
                       "IllegalArgumentException", "IllegalStateException",
                       "RuntimeException", "Exception", "Throwable"):
            # 业务/通用异常：由业务逻辑在特定领域状态下抛出（重复创建、记录不存在等），
            # 静态分析无法用"干净合法请求"确定性触发。N4_001/N5_00x 已在特定状态下
            # 触发并校验其映射，此处用合法 body+token 只会得到成功响应，必然落空。
            # 跳过，避免产生必然落空的假失败。
            continue
        # 其他异常：保留。若为特定业务异常，弱断言仍有映射验证价值。

        rule_code = f"N7_EXC_{short}"
        injected.append({
            "rule": rule_code,
            "description": f"GlobalExceptionHandler 映射：{short} → HTTP {status}",
            "expected_status": status,
            "evidence_kind": "inference",
            "exception_fqcn": fqcn,
            "advice_method": em.get("advice_method", ""),
            "auto_injected": True,
        })
    return injected


def _inject_request_layer_neg_rules(intf: dict) -> list[dict]:
    """pro H：请求层基础规范负向规则（陷阱库可自动化项）。

    仅补充 N1~N8 未覆盖、且可确定性触发的请求层规范：
    - N9_001 Content-Type 与 body 不匹配：有 JSON body 的写接口，声明
      Content-Type: text/plain 发送 JSON 体，断言服务端返回 415/400。
    - N10_001 必选请求头缺失：接口声明了必填 header（required=true 且无默认值），
      省略该头，断言服务端返回 400/422/业务码非成功。
    不可自动化项（CORS 配置、环境混淆、URI 过长、重定向）不生成场景，仅列入人工清单。
    """
    method = intf.get("method", "").upper()
    request = intf.get("request") or {}
    body_fields = request.get("body_fields") or []
    headers = request.get("headers") or []
    injected: list[dict] = []

    # N9_001：Content-Type 与 body 不匹配（仅写方法且有 body 字段）
    if method in ("POST", "PUT", "PATCH") and body_fields:
        injected.append({
            "rule": "N9_001",
            "description": "Content-Type 与 body 不匹配（声明 text/plain 发送 JSON 体）",
            "expected_status": 415,
            "evidence_kind": "inference",
            "auto_injected": True,
        })

    # N10_001：必选请求头缺失（接口声明了 required 且无 defaultValue 的 header）
    required_headers = []
    for h in headers:
        if not isinstance(h, dict):
            continue
        if not h.get("required"):
            continue
        ann = h.get("annotation") or ""
        if "defaultValue" in ann:
            continue
        name = h.get("name") or h.get("header_name")
        if name:
            required_headers.append(name)
    if required_headers:
        injected.append({
            "rule": "N10_001",
            "description": f"必选请求头缺失（省略 {required_headers[0]}）",
            "expected_status": 400,
            "evidence_kind": "inference",
            "auto_injected": True,
            "missing_header": required_headers[0],
        })
    return injected


def _inject_blank_variant_neg_rules(intf: dict) -> list[dict]:
    """Z3：@NotBlank/@NotEmpty 字段传「空串 / 空白串」（字段存在 ≠ 字段缺失）。

    与 N1_001（字段缺失）分开编号与计数，避免同一规则重复计入负向覆盖；
    仅 @NotNull（允许空串）的字段不生成，否则会产生系统性假失败。
    """
    request = intf.get("request") or {}
    fields = [bf for bf in (request.get("body_fields") or [])
              if isinstance(bf, dict) and bf.get("blank_constraint")]
    targets: list[dict] = []
    for bf in fields:
        fname = bf.get("json_name") or bf.get("name")
        if fname:
            targets.append({"field": fname, "constraint": bf.get("blank_constraint")})
    if not targets:
        return []
    rules: list[dict] = []
    for variant, value, label in (("empty", "", "空串"), ("whitespace", " ", "空白串")):
        rules.append({
            "rule": "N1_004",
            "variant": variant,
            "description": f"必填字段传{label}（字段存在但值为{label}）",
            "expected_status": 400,
            "evidence_kind": "inference",
            "auto_injected": True,
            "blank_fields": targets,
            "blank_value": value,
        })
    return rules


def _is_rule_applicable(intf: dict, nr: dict, registry: dict | None = None) -> bool:
    """P0-5: 检查负向规则是否适用于当前接口，避免无效负向断言。"""
    rule = nr.get("rule", "")
    method = intf.get("method", "").upper()
    request = intf.get("request") or {}
    body_fields = request.get("body_fields") or []
    query_params = request.get("query_params") or []
    path_params = request.get("path_params") or []
    has_body = method in ("POST", "PUT", "PATCH") and bool(body_fields)
    has_params = bool(body_fields or query_params or path_params)
    # P1-1: 鉴权接口判定 —— 与 detector 的 auth_required 保持一致
    is_auth = bool(intf.get("auth_required", True))

    # 真正"必填"的参数：required=true 且无 defaultValue 才可能因缺失被拒绝。
    # P4-x: @RequestParam(defaultValue=..) 或 required=false 的参数由 Spring 自动
    # 填充默认值，缺失时不会拒绝 —— 对这类接口发"缺失参数"必然被接受（假失败）。
    def _truly_required(params: list) -> bool:
        for pp in params:
            if not isinstance(pp, dict):
                continue
            if not pp.get("required"):
                continue
            ann = pp.get("annotation") or ""
            if "defaultValue" in ann:
                continue
            return True
        return False

    # N1_001 缺失必填参数：必须存在真正必填的参数
    if rule == "N1_001" and not _truly_required(body_fields + path_params + query_params):
        return False
    # N1_002 path 非法值：必须有 path 参数
    if rule == "N1_002" and not path_params:
        return False
    # N1_003 query 缺失/非法：必须存在真正必填的 query 参数。
    # 若全部 query 参数都有 defaultValue/required=false，缺失不会被拒绝（假失败）。
    if rule == "N1_003" and not _truly_required(query_params):
        return False
    # Z3：N1_004 空串/空白串变体 —— 必须有 body 且存在 @NotBlank/@NotEmpty 字段
    if rule == "N1_004":
        if not has_body or not nr.get("blank_fields"):
            return False
    # P2-2: N2 鉴权类规则 —— 公开接口（auth_required=False）无法拒绝 → 不适用。
    # 用 _is_auth_rule 显式判定（回退 N2 前缀），避免子规则号变动时门控失效。
    if _is_auth_rule(nr) and not is_auth:
        return False
    # N3_001/N3_002 非法 body / 格式错误：必须有 body
    if rule in ("N3_001", "N3_002", "N3_003") and not has_body:
        return False
    # N3_001 类型错误：需存在可触发反序列化失败的字段。若 body 全为 String/枚举
    # （Jackson 对字符串强转或对未知字段忽略），"类型错误"无法被确定性触发，
    # 生成只会产生假失败（服务端接受非法输入实为正常行为）。
    if rule == "N3_001" and not _pick_type_violation_field(body_fields):
        return False
    # N4_001 重复创建：仅 POST 有意义
    if rule == "N4_001" and method != "POST":
        return False
    # N5_001 更新不存在记录：仅 PUT/PATCH 且有路径参数
    if rule == "N5_001" and not (method in ("PUT", "PATCH") and path_params):
        return False
    # N5_002 删除不存在记录：仅 DELETE 且有路径参数
    if rule == "N5_002" and not (method == "DELETE" and path_params):
        return False
    # N5_003 查询不存在记录：仅 GET 且有路径参数
    if rule == "N5_003" and not (method == "GET" and path_params):
        return False
    # N6_001 跨用户数据隔离：必须有路径参数（如 {id}）指向用户资源，且要求鉴权
    if rule == "N6_001" and not (path_params and is_auth):
        return False
    # N7_001 请求体过大：必须有 body，且服务端需配置了请求体/上传大小上限，
    # 否则"过大"请求会被正常接受，规则必然落空（假失败）。
    if rule == "N7_001":
        if not has_body:
            return False
        proj = (registry or {}).get("project") or {}
        size_limit = proj.get("request_size_limit") or ""
        if not size_limit:
            return False
    # N7_002 无 body：必须有 body 才能"缺失"
    if rule == "N7_002" and not has_body:
        return False
    # N8_001 方法不支持：需存在同路径已注册方法（由 analyzer 保证 method_override 存在）
    if rule == "N8_001" and not nr.get("method_override"):
        return False
    # N7_EXC_* 由 GlobalExceptionHandler 注入：GET/DELETE 无 body 时无法触发
    # 反序列化/校验类异常，断言必然落空
    if rule.startswith("N7_EXC_") and not has_body:
        return False
    # pro H：N9_001 Content-Type 不匹配 —— 必须有 body 才能"不匹配"
    if rule == "N9_001" and not has_body:
        return False
    # pro H：N10_001 必选头缺失 —— 必须声明了必填 header
    if rule == "N10_001" and not nr.get("missing_header"):
        return False
    return True


# ── 业务状态机反例（声明式规则）──────────────────────────────────────
# patterns/bad-cases.md 的 N1~N10 覆盖校验/鉴权/内容类型/幂等语义，不覆盖
# 「已支付订单不可取消」「重复审批」这类业务状态迁移风险。这里提供声明式入口：
# 业务方用 YAML 声明 API + 前置状态 + 期望拒绝，由 neg_modeler 转成负向 step。
_BIZ_STATE_RULE = "BIZ_STATE"


def load_business_state_rules(path: str | None) -> list[dict]:
    """读取业务状态机反例规则；文件缺失/格式错误一律 fail closed（抛 ValueError）。"""
    if not path:
        return []
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"business_state_rules 文件不存在: {path}")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"business_state_rules 解析失败: {path} ({exc})") from exc
    rules = raw.get("rules") if isinstance(raw, dict) else raw
    if rules is None:
        return []
    if not isinstance(rules, list):
        raise ValueError("business_state_rules 需为 {rules: [...]} 或规则数组")
    out: list[dict] = []
    for idx, rule in enumerate(rules):
        if not isinstance(rule, dict) or not (rule.get("api") or rule.get("api_pattern")):
            raise ValueError(f"business_state_rules 第 {idx + 1} 条缺少 api 字段")
        # 数值字段在加载期校验，避免运行到 step 生成时才抛未捕获异常
        for field in ("expected_status", "expected_biz_code"):
            if field not in rule or rule[field] is None:
                continue
            try:
                int(rule[field])
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"business_state_rules 第 {idx + 1} 条 {field} 需为整数: {rule[field]!r}"
                ) from exc
        out.append(rule)
    return out


def _biz_rule_matches_intf(rule: dict, intf: dict) -> bool:
    pattern = str(rule.get("api") or rule.get("api_pattern") or "").strip()
    if not pattern:
        return False
    api_id = str(intf.get("id") or "")
    target = f"{intf.get('method', '')} {intf.get('full_path', '')}"
    if pattern in (api_id, target):
        return True
    # api_exact：只按 Method+Path / 接口 id 精确匹配，关掉子串兜底。
    # 否则 "POST /api/orders" 会误命中 /api/orders/{id}/pay 等同前缀接口，
    # 把「下架商品不可下单」的断言塞进支付接口的负向场景里。
    if rule.get("api_exact"):
        return False
    if any(ch in pattern for ch in "*?["):
        return fnmatch.fnmatch(target, pattern) or fnmatch.fnmatch(api_id, pattern)
    return pattern in api_id or pattern in target


def _business_state_neg_rules(rule: dict, intf: dict, idx: int) -> list[dict]:
    """把一条业务状态规则转成 neg_modeler 可消费的负向规则。"""
    if not _biz_rule_matches_intf(rule, intf):
        return []
    rid = str(rule.get("id") or rule.get("rule_id") or f"BS{idx + 1:03d}")
    precondition = str(rule.get("precondition") or "").strip()
    desc = str(rule.get("description") or rule.get("title") or rid)
    if precondition:
        # 前置状态写进 description：runner 不执行任意状态构造，需由 flow/种子数据准备
        desc = f"{desc}（前置状态：{precondition}）"
    return [{
        "rule": _BIZ_STATE_RULE,
        "variant": rid,
        "description": desc,
        "param_override": {
            "path": rule.get("path") or intf["full_path"],
            "method": rule.get("method") or intf["method"],
        },
        "expected_status": int(rule.get("expected_status") or 400),
        "body_override": rule.get("body") or rule.get("body_override") or {},
        "evidence": f"业务状态机规则 {rid}" + (f"；{precondition}" if precondition else ""),
        # 业务规则来自人工声明，属 plan 级证据：可执行但需人工确认前置状态确实成立
        "evidence_kind": "plan",
        "risk_level": rule.get("risk_level") or "P0",
        # 精确业务码：body_code 项目据此断言 $.code == <code>，避免「参数校验失败」
        # 被当成「正确拒绝了状态迁移」的假绿；非 body_code 项目忽略该字段。
        "expected_biz_code": rule.get("expected_biz_code"),
    }]


def business_state_audit(business_rules: list[dict], registry: dict) -> dict:
    """规则覆盖审计：哪些规则命中接口、哪些没命中（需补 api 写法）。"""
    matched: list[dict] = []
    unmatched: list[dict] = []
    for idx, rule in enumerate(business_rules or []):
        rid = str(rule.get("id") or rule.get("rule_id") or f"BS{idx + 1:03d}")
        apis = [i["id"] for i in registry.get("interfaces", [])
                if _biz_rule_matches_intf(rule, i)]
        (matched if apis else unmatched).append(
            {"id": rid, "api": rule.get("api") or rule.get("api_pattern"),
             "matched_apis": apis})
    return {"total": len(business_rules or []), "matched": matched, "unmatched": unmatched}


def _build_interface_negative_scenario(intf: dict, registry: dict,
                                       business_rules: list[dict] | None = None) -> dict | None:
    negs = list(intf.get("negative_scenarios", []) or [])
    negs.extend(_inject_exception_neg_rules(intf))
    # pro H：请求层基础规范负向规则（N9 Content-Type / N10 必选头），仅补 N1~N8 未覆盖项
    negs.extend(_inject_request_layer_neg_rules(intf))
    # Z3：「空串 ≠ 不传字段」—— @NotBlank/@NotEmpty 字段的独立拒绝分支
    negs.extend(_inject_blank_variant_neg_rules(intf))
    # 业务状态机风险（声明式）：人工声明的「已支付不可取消」类规则
    for br_idx, br in enumerate(business_rules or []):
        negs.extend(_business_state_neg_rules(br, intf, br_idx))
    # P0-5: 过滤不适用于当前接口的负向规则
    negs = [nr for nr in negs if _is_rule_applicable(intf, nr, registry)]
    # N8_001 必须带 method_override 才有意义（analyzer 无法找到未注册方法时会置空）
    negs = [nr for nr in negs if nr.get("rule") != "N8_001" or nr.get("method_override")]
    # 同规则去重，避免 N7_EXC_* 重复膨胀 step 数；带 variant 的规则（Z3：N1_004
    # 空串/空白串）按 rule+variant 分开计数，不互相覆盖。
    deduped: dict[str, dict] = {}
    for nr in negs:
        key = f"{nr.get('rule', '')}|{nr.get('variant', '')}"
        deduped.setdefault(key, nr)
    negs = list(deduped.values())
    if not negs:
        return None

    scenario_id = (
        f"neg_{_sanitize_id(intf['controller'])}_"
        f"{intf['method'].lower()}_{_api_key(intf)}"
    )
    auth_flow = registry.get("auth_flow", {})
    login_ep = auth_flow.get("login_endpoint", "")

    roles = []
    variables = [
        {"name": "run_uuid", "value": "", "strategy": "uuid"},
        {"name": "test_username", "value": "test_${rand8}", "strategy": "literal"},
        {"name": "test_password", "value": "Test@1234", "strategy": "literal"},
        {"name": "test_email", "value": "test_${run_uuid}@example.com", "strategy": "literal"},
        {"name": "test_phone", "value": "13800138000", "strategy": "literal"},
    ]
    if intf.get("auth_required") and login_ep:
        login_method, login_path = _split_endpoint(login_ep)
        register_path = ""
        if auth_flow.get("register_endpoint") and not auth_flow.get("register_requires_captcha", True):
            register_path = _split_endpoint(auth_flow["register_endpoint"])[1]
        roles.append({
            "name": "default",
            "auth": {
                "strategy": "auto_login",
                "login_method": auth_flow.get("login_method") or login_method,
                "login_path": auth_flow.get("login_path") or login_path,
                "login_body": {"username": "${test_username}", "password": "${test_password}"},
                "token_extract": {
                    "strategy": "jsonpath",
                    "jsonpath": "$." + (auth_flow.get("token_in_response") or "data.token"),
                },
                "credentials": {"username": "${test_username}", "password": "${test_password}"},
                "token_header": auth_flow.get("token_header") or "Authorization",
                "token_prefix": auth_flow.get("token_prefix", ""),
                "register_path": register_path,
            },
        })
        variables.append({"name": "auto_token", "value": "", "strategy": "literal"})

    # P1-4: 负向路径参数统一变量引用
    for pp in intf["request"].get("path_params", []):
        pname = pp.get("name", "") if isinstance(pp, dict) else pp
        if pname and not any(v["name"] == pname for v in variables):
            variables.append({"name": pname, "value": "1", "strategy": "literal"})

    # P1-7: 大 payload 运行时生成，避免 scenario 内联 1MB（仅写方法才有 body）
    if (intf["method"].upper() in ("POST", "PUT", "PATCH")
            and any(nr.get("rule") == "N7_001" for nr in negs)):
        variables.append({
            "name": "large_payload", "value": "", "strategy": "large_payload", "size": 1000000,
        })

    steps = []
    for idx, nr in enumerate(negs):
        step = _build_negative_step(intf, nr, idx, registry)
        # 断言为空表示该规则在当前接口形态下不适用（如 GET 的 N1_001），跳过
        if not step.get("assertions"):
            continue
        steps.append(step)
    if not steps:
        return None

    return {
        "scenario_id": scenario_id,
        "scenario_type": "negative",
        "description": f"负向场景 — {intf['method']} {intf['full_path']} ({len(negs)} 条 N1~N8 规则)",
        "priority": "P1",
        # P0（Awesome QA Skills）：发现可交接性——负向规则源于源码/经验推断，
        # 责任角色固定为接口负责人，供人工复核证据与验证方法。
        "owner": intf.get("controller", "api-owner"),
        # P0（Awesome QA Skills）：场景级证据状态——负向场景由推断生成，运行前未执行。
        "evidence_state": "not_run",
        "tags": ["negative", _sanitize_id(intf["controller"]), intf["method"].lower()],
        "roles": roles,
        "variables": variables,
        "on_failure": "continue",
        "setup": {"db_cleanup_before": []},
        "teardown": {"db_cleanup_after": []},
        "steps": steps,
    }


def _negative_assertions(registry: dict, expected_status: int, rule_code: str = "") -> dict:
    """负向断言：body_code 项目（HTTP 恒 200 + 业务码）降维到 body code。

    统一包装类项目的 Controller 返回 AjaxResult / CommonResult / Result，
    异常由全局处理器统一转成"HTTP 200/4xx/5xx + 错误业务码"，具体 HTTP 状态
    取决于异常类型与 @ResponseStatus 注解（BusinessException→200，通用
    Exception→500，参数校验→400，未注册方法→500 等），不能按单一 HTTP 4xx/5xx
    或严格 200 断言。判别核心是**业务码非成功**：只要服务端把请求判为拒绝
    （code != success），无论其映射到哪个 HTTP 状态，都视为正确拒绝。
    """
    hs = registry.get("http_status") or {}
    if hs.get("strategy") != "body_code":
        return {"status_code": expected_status}

    rf = registry.get("response_format") or {}
    code_field = rf.get("code_field") or "code"
    success_value = rf.get("success_value")

    # 服务端可能用这些状态表达"拒绝"，均视为正确处理（200 表示业务码拒答，
    # 4xx/5xx 表示参数/权限/服务器异常映射）。不强制单一 HTTP 状态。
    _REJECTION_STATUSES = [200, 400, 401, 403, 404, 405, 413, 415, 422, 500]

    # N1_001 缺失必填参数：GET/DELETE 无 body 时"缺失参数"无从构造（路径参数缺失
    # 会变成另一个路由），该规则不适用，返回空断言由调用方跳过。
    if rule_code == "N1_001":
        return {}

    assertions: dict = {"status_code": {"operator": "in", "expected": _REJECTION_STATUSES}}
    if isinstance(success_value, int) and not isinstance(success_value, bool):
        assertions["jsonpath"] = [{
            "path": f"$.{code_field}", "operator": "ne", "expected": success_value,
            "message": f"业务错误码应不等于成功码 {success_value}（body_code 项目：HTTP 状态由全局异常处理器决定，以业务码判别拒绝）",
        }]
    return assertions


# ── N3_001 类型错误辅助：确定能触发 Jackson 反序列化失败的字段 ─────────

# 这些底层类型在 Jackson 中可被"强类型"校验，传入错误类型会抛
# HttpMessageNotReadableException / MismatchedInputException（而非静默强转或忽略）。
_STRICT_SCALAR_TYPES = {
    "int", "integer", "long", "double", "float", "bigdecimal", "number",
    "boolean", "bool", "bigint", "byte", "short",
}


def _is_strict_scalar_type(type_str: str) -> bool:
    """类型名是否属于"传错类型会抛异常"的强类型标量。"""
    t = (type_str or "").strip().lower()
    # 去掉常见修饰（private final 等）取最后一个 token
    tokens = re.split(r"[\s<>,]", t)
    core = tokens[-1] if tokens else t
    return core in _STRICT_SCALAR_TYPES


def _pick_type_violation_field(body_fields: list[dict]) -> dict | None:
    """从 body_fields 中挑一个可触发类型错误的字段（优先非字符串标量）。"""
    if not body_fields:
        return None
    # 优先选强类型标量（int/long/boolean…），传错类型 Jackson 必然拒绝
    for f in body_fields:
        if _is_strict_scalar_type(f.get("type", "")):
            return f
    # 其次选带校验约束的字段（如 @Size/@Email/@NotBlank），传错类型也可能被拒
    for f in body_fields:
        if f.get("required") or f.get("constraints"):
            return f
    return None


def _wrong_value_for_field(field: dict) -> Any:
    """为指定字段生成一个"必定类型错误"的值。"""
    t = (field.get("type", "") or "").strip().lower()
    if any(k in t for k in ("int", "long", "double", "float", "short", "byte", "bigdecimal", "number", "bigint")):
        return "not_a_number"
    if any(k in t for k in ("boolean", "bool")):
        return "not_a_boolean"
    if any(k in t for k in ("date", "localdate", "localdatetime", "timestamp", "instant")):
        return "not_a_date"
    if any(k in t for k in ("enum", "role", "status")):
        return "NOT_A_VALID_ENUM_VALUE"
    # 字符串：给一个非字符串类型（列表），Jackson 默认拒绝 list→String
    return [1, 2, 3]


def _large_payload_body(body_fields: list[dict]) -> dict:
    """构造"请求体过大"场景：用真实 body 字段承载大 payload（而不是未知字段）。

    未知字段会被 Jackson 忽略，导致"过大"前提失效；必须用接口声明的字段放大。
    """
    if body_fields:
        jn = body_fields[0].get("json_name") or body_fields[0].get("name")
        if jn:
            return {jn: "${large_payload}"}
    # 无字段则用通用占位键；若服务端未配置上限，此规则在 _is_rule_applicable 不适用
    return {"value": "${large_payload}"}


def _minimal_valid_body(body_fields: list[dict]) -> dict:
    """pro H：构造最小合法 body（用于 N9_001 Content-Type 不匹配场景）。

    目的是让 body 本身合法，仅媒体类型错误，从而断言服务端因 Content-Type 拒绝，
    而非因字段缺失/类型错误拒绝（避免与 N1/N3 混淆）。
    """
    body: dict = {}
    for f in body_fields:
        jn = f.get("json_name") or f.get("name")
        if not jn:
            continue
        t = (f.get("type") or "").lower()
        if any(k in t for k in ("int", "long", "short", "byte", "bigdecimal", "double", "float")):
            body[jn] = 1
        elif "bool" in t:
            body[jn] = True
        elif "list" in t or "array" in t or "set" in t:
            body[jn] = []
        elif "map" in t:
            body[jn] = {}
        else:
            body[jn] = "test"
    return body or {"value": "test"}


_N_RULE_TO_VALIDATION: dict[str, str] = {
    "N1": "发送缺失/非法参数请求，断言服务端返回参数校验拒绝（400 或业务码非成功）",
    "N2": "省略或伪造凭证调用，断言服务端返回鉴权拒绝（401/403 或业务码非成功）",
    "N3": "发送非法 JSON/错误类型/缺失 body，断言服务端返回反序列化或媒体类型拒绝（400/415）",
    "N4": "以同一唯一键重复创建，断言服务端返回冲突拒绝（409 或业务码非成功）",
    "N5": "操作必然不存在的记录 id，断言服务端返回资源缺失拒绝（404 或业务码非成功）",
    "N6": "以另一用户凭证访问他人资源，断言服务端返回越权拒绝（403 或业务码非成功）",
    "N7": "发送超限/缺失请求体，断言服务端返回大小限制或体缺失拒绝（413/400）",
    "N8": "以未注册方法调用，断言服务端返回方法不支持拒绝（405 或业务码非成功）",
    "N9": "以错误 Content-Type 发送 body，断言服务端返回媒体类型不支持拒绝（415/400）",
    "N10": "省略必选请求头调用，断言服务端返回请求头缺失拒绝（400/422 或业务码非成功）",
}


def _validation_method_for_rule(rule_code: str) -> str:
    """P1（Awesome QA Skills）：按 N 规则簇给出可执行的验证方法描述。"""
    prefix = (rule_code or "").split("_")[0]
    return _N_RULE_TO_VALIDATION.get(prefix, "执行负向请求并断言服务端拒绝该输入")


def _is_auth_rule(nr: dict) -> bool:
    """P2-2: 判定负向规则是否为「鉴权类」（省略/伪造凭证，需无 token 才能触发）。

    优先使用显式元数据字段 is_auth_rule（analyzer/detector 在规则构造时写入），
    仅对不含该字段的历史/外部规则回退到 N2 前缀匹配，保证向后兼容。解耦字符串
    前缀耦合：N2 子规则号变动（如新增 N2_004）不再影响门控正确性。
    """
    explicit = nr.get("is_auth_rule")
    if explicit is not None:
        return bool(explicit)
    return (nr.get("rule", "") or "").startswith("N2")


def _applicability_for_rule(rule_code: str, registry: dict | None = None) -> str:
    """P2-3: 判定负向规则前提的可满足性（运行期复核依据）。

    - reproducible：前提确定成立，可断言服务端确定性拒绝（默认）。
    - condition_unknown：前提依赖运行期配置，静态分析无法确定是否成立。
      N8_001（未注册方法）需服务端启用 HiddenHttpMethodFilter 或对未映射方法
      返回 4xx；N7_001（请求体过大）需服务端配置请求体大小上限 —— 若未配置，
      过大请求会被正常接受，断言必然落空。这两类交由运行期验证而非直接失败。
    - not_reproducible：前提与目标应用实际行为不符，直接跳过（当前无自动判定
      项，保留扩展点；显式规则元数据可覆盖）。
    """
    if rule_code == "N8_001":
        # Spring 默认不启用 HiddenHttpMethodFilter，X-HTTP-Method-Override 会被
        # 忽略；但直接以未注册方法发送（method_override）时，Spring 对未映射
        # 组合通常返回 405。能否确定性触发取决于容器/框架配置，标记 condition_unknown。
        return "condition_unknown"
    if rule_code == "N7_001":
        # 请求体过大需服务端配置了大小上限；有 registry.request_size_limit 时
        # _is_rule_applicable 已放行，但仍属运行期配置依赖，标记 condition_unknown。
        return "condition_unknown"
    if rule_code == "N9_001":
        # Content-Type 不匹配能否被拒绝取决于服务端是否严格校验媒体类型
        # （部分框架宽松解析），标记 condition_unknown 交由运行期验证。
        return "condition_unknown"
    return "reproducible"


def _negative_step_target(intf: dict, nr: dict) -> tuple[str, bool, str, list]:
    """解析负向 step 的目标方法/路径与可用 body 字段（含路径参数替换）。"""
    rule_code = nr.get("rule", "N?")
    m_override = nr.get("method_override")
    p_override = nr.get("param_override", {})

    method = m_override if m_override else intf["method"]
    body_allowed = method.upper() in ("POST", "PUT", "PATCH")
    path = p_override.get("path") or intf["full_path"]
    path_params = intf["request"].get("path_params", [])
    body_fields = intf["request"].get("body_fields", []) or []
    pnames = [pp.get("name", "") if isinstance(pp, dict) else str(pp) for pp in path_params]
    pnames = [p for p in pnames if p]

    # P1-4: 路径参数统一替换为变量引用（N1_002 用 -1 触发类型/越界异常）
    # P3-x: N5_00x（操作不存在记录）必须使用"必然不存在"的 ID，否则会命中种子/
    # 自增数据（如 id=1 真实存在）导致服务端返回成功，产生假失败。用远大于自增
    # 序列范围的哨兵值，避免与任何真实记录冲突。
    nonexistent = "999999999"
    for pname in pnames:
        if rule_code in ("N5_001", "N5_002", "N5_003"):
            replacement = nonexistent
        elif rule_code == "N1_002":
            replacement = "-1"
        else:
            replacement = "${" + pname + "}"
        # P0-3: Spring 路径变量可能带正则约束，如 {filename:.+}
        path = re.sub(r"\{" + re.escape(pname) + r"(?::[^}]*)?\}", replacement, path)
    # 仍残留未声明的占位符（如 override path）时也替换；跳过已是 ${...} 的部分
    path = re.sub(r"(?<!\$)\{(\w+)\}", r"${\1}", path)
    return method, body_allowed, path, body_fields


def _negative_step_skeleton(intf: dict, nr: dict, idx: int, registry: dict,
                            method: str, path: str) -> dict:
    """构造负向 step 的骨架与通用字段（名称/方法/路径/断言/风险等级/标签等）。"""
    rule_code = nr.get("rule", "N?")
    desc = nr.get("description", rule_code)
    expected_status = nr.get("expected_status", 400)

    assertions = _negative_assertions(registry, expected_status, rule_code)
    biz_code = nr.get("expected_biz_code")
    # 业务状态机反例必须按「期望的业务原因」拒绝：body_code 项目把默认的
    # 「code != success」收紧为「code == expected_biz_code」。否则前置状态没造出来、
    # 请求被参数校验挡掉（40001）也会算通过，正是这类规则要抓的假绿。
    if rule_code == _BIZ_STATE_RULE and biz_code is not None \
            and (registry.get("http_status") or {}).get("strategy") == "body_code":
        code_field = (registry.get("response_format") or {}).get("code_field") or "code"
        assertions["jsonpath"] = [{
            "path": f"$.{code_field}", "operator": "eq", "expected": int(biz_code),
            "message": (f"业务状态机反例应返回业务码 {biz_code}；其他错误码说明前置状态未成立或"
                        "拒绝原因不符，不能算正确拒绝"),
        }]

    step = {
        "name": f"neg_{rule_code}_{idx}",
        "method": method,
        "path": path,
        "description": f"[{rule_code}] {desc}",
        "_api_id": intf.get("id", f"{intf['method']} {intf['full_path']}"),
        "request": {
            "headers": {"Content-Type": "application/json"},
        },
        "assertions": assertions,
        "on_failure": "continue",
        # P1-5: 负向规则是基于源码/经验的推断，失败只记录不判定；
        # 业务状态机规则（BIZ_STATE）由人工声明，允许标注 plan 级证据。
        "evidence_kind": nr.get("evidence_kind") or "inference",
        # P0（Awesome QA Skills）：负向规则是待验证的推断候选，运行前标记 not_run，
        # 并给出风险等级（负向规则默认 P1，N2 鉴权/N5-N6 参数破坏 P0）。
        # P2-2: 优先读显式 risk_level 元数据，回退到 N2/N5/N6 前缀（向后兼容）。
        "risk_level": nr.get("risk_level")
                     or ("P0" if rule_code.startswith(("N2", "N5", "N6")) else "P1"),
        "evidence_state": "not_run",
        # P1（Awesome QA Skills）：发现可交接性——每个负向 step 声明其验证方法与关闭条件，
        # 让下一位同事能从发现回到来源、执行一项能改变结论的动作。
        "validation_method": _validation_method_for_rule(rule_code),
        "close_condition": (
            f"接口对 {rule_code} 负向输入返回业务码 {biz_code}（前置状态已由 flow/种子数据准备）"
            if rule_code == _BIZ_STATE_RULE and biz_code is not None
            else f"接口对 {rule_code} 负向输入返回拒绝（业务码非成功或 4xx/5xx）"
        ),
        "tags": ["negative", rule_code],
        # P2-3: 负向规则前提可满足性 —— 运行期复核依据。
        # reproducible: 前提成立，可确定性触发拒绝；condition_unknown: 依赖运行期
        # 配置（如服务端请求体大小上限、HiddenHttpMethodFilter 是否启用），静态分析
        # 无法确定，需运行期验证；not_reproducible: 前提与目标应用行为不符，跳过。
        "applicability": _applicability_for_rule(rule_code, registry),
        # P2-2: 透传显式鉴权元数据到步骤，供下游门控/审计溯源，避免仅靠字符串前缀。
        "is_auth_rule": _is_auth_rule(nr),
    }
    # N8_001: 直接以"未注册方法"发送，验证服务端对不支持方法返回 4xx/业务错误。
    # 不再使用 X-HTTP-Method-Override 头 —— Spring 默认不启用 HiddenHttpMethodFilter，
    # 该头会被忽略导致请求等价于原方法正常调用（假成功），无法测到"方法不支持"。
    # step["method"] 已由 _negative_step_target 设为 m_override（未注册方法），
    # 此处无需回退或附加头。
    return step


def _negative_body_for_body_rule(nr: dict, body_fields: list) -> tuple[object, str | None]:
    """has_body_rule 族（N3/N7/N9）的请求体构造，返回 (body, Content-Type 覆盖值)。"""
    rule = nr.get("rule")
    if rule == "N3_002":
        return "{invalid json", None
    if rule == "N7_001":
        # 请求体过大：应基于真实 body 字段放大，而非塞入未知字段 data。
        # 优先用接口第一个 body 字段承载大 payload，未知字段会被 Jackson
        # 忽略导致"过大"前提失效。若服务端未配置请求体大小上限，此规则
        # 无法确定性触发（见 _is_rule_applicable 对 N7_001 的处理）。
        return _large_payload_body(body_fields), None
    if rule == "N3_001":
        # 类型错误：必须对已知字段传错误类型。未知字段 {invalid:true} 会被
        # Jackson 忽略（未配置 FAIL_ON_UNKNOWN_PROPERTIES），服务端仍成功，
        # 属假失败。这里对能触发反序列化失败的字段传错误类型值。
        vf = _pick_type_violation_field(body_fields)
        if vf:
            return {vf.get("json_name") or vf.get("name"): _wrong_value_for_field(vf)}, None
        # 无严格字段（全 String）则 N3_001 不适用，_is_rule_applicable
        # 已过滤；此处兜底用首个字段列表值，Jackson 拒绝 list→String。
        first = body_fields[0] if body_fields else {}
        jn = first.get("json_name") or first.get("name") or "value"
        return {jn: [1, 2, 3]}, None
    if rule == "N9_001":
        # Content-Type 与 body 不匹配：发送合法 JSON 体但声明 text/plain，
        # 断言服务端因媒体类型不支持而拒绝（415/400）。
        return _minimal_valid_body(body_fields), "text/plain"
    return {}, None


def _apply_negative_step_body(step: dict, intf: dict, nr: dict,
                              body_allowed: bool, body_fields: list) -> None:
    """按规则族填充负向 step 的请求体（body）及相关请求头。"""
    # P2-3: GET/DELETE 不生成 body
    if not body_allowed:
        return
    rule = nr.get("rule", "")
    if rule == _BIZ_STATE_RULE:
        # 业务状态机反例：请求体由业务规则声明（通常为触发状态迁移的合法业务参数）
        step["request"]["body"] = dict(nr.get("body_override") or {})
    elif rule == "N1_004":
        # Z3：字段照常出现，仅把值置为空串/空白串，命中"存在但空白"的拒绝分支
        blank_body: dict = {}
        for tgt in nr.get("blank_fields") or []:
            fname = tgt.get("field") if isinstance(tgt, dict) else str(tgt)
            if fname:
                blank_body[fname] = nr.get("blank_value", "")
        step["request"]["body"] = blank_body
    elif rule in ("N3_001", "N3_002", "N7_001", "N9_001"):
        body, content_type = _negative_body_for_body_rule(nr, body_fields)
        if content_type:
            step["request"]["headers"]["Content-Type"] = content_type
        step["request"]["body"] = body
    elif rule in ("N1_001", "N3_003", "N7_002"):
        # 缺失/空 body 类规则：body 置空（或缺失），触发"无 body"拒绝
        step["request"]["body"] = None
    elif rule == "N8_001":
        # N8_001 方法不支持：method 已直接改为未注册方法，请求体形态无关，
        # 保持最小 body（空对象）即可，目的是验证服务端对不支持的方法返回拒绝。
        step["request"]["body"] = {}
    elif intf["request"].get("body_type"):
        if rule == "N3_003":
            del step["request"]["headers"]["Content-Type"]
            step["request"]["headers"]["Accept"] = "text/plain"
        else:
            step["request"]["body"] = {}


def _apply_negative_step_header_break(step: dict, nr: dict) -> None:
    """pro H：N10_001 必选请求头缺失 —— 从请求头中移除该必填头。"""
    if nr.get("rule") == "N10_001":
        missing = nr.get("missing_header")
        if missing:
            step["request"]["headers"].pop(missing, None)


def _build_negative_step(intf: dict, nr: dict, idx: int, registry: dict) -> dict:
    """负向 step 构造入口：目标解析 → 骨架与通用字段 → 鉴权注入 → body → 请求头破坏。"""
    method, body_allowed, path, body_fields = _negative_step_target(intf, nr)
    step = _negative_step_skeleton(intf, nr, idx, registry, method, path)

    # P2-2: 鉴权类规则判定解耦 —— 优先读显式 is_auth_rule 元数据（由 analyzer/
    # detector 在规则构造时写入），仅对历史/外部规则回退到 N2 前缀匹配，避免
    # 字符串前缀耦合导致 N2 子规则号变动时误注入合法 token（未授权前提失效）。
    if intf.get("auth_required") and not _is_auth_rule(nr):
        step["auth_ref"] = "auto_token"

    _apply_negative_step_body(step, intf, nr, body_allowed, body_fields)
    _apply_negative_step_header_break(step, nr)
    return step


def _build_interface_regression_scenario(intf: dict, call_edges: list[dict], registry: dict) -> dict | None:
    relevant_edges = [e for e in call_edges
                      if e.get("to") == intf["id"]
                      and e.get("type") in ("auth_required", "db_write", "fk_reference", "param_match")]
    if not relevant_edges:
        return None

    intf_by_id = {i["id"]: i for i in registry["interfaces"]}

    scenario_id = (
        f"regression_{_sanitize_id(intf['controller'])}_"
        f"{intf['method'].lower()}_{_api_key(intf)}"
    )
    auth_flow = registry.get("auth_flow", {})
    login_ep = auth_flow.get("login_endpoint", "")

    roles = []
    variables = [
        {"name": "run_uuid", "value": "", "strategy": "uuid"},
        {"name": "test_username", "value": "test_${rand8}", "strategy": "literal"},
        {"name": "test_password", "value": "Test@1234", "strategy": "literal"},
        {"name": "test_email", "value": "test_${run_uuid}@example.com", "strategy": "literal"},
        {"name": "test_phone", "value": "13800138000", "strategy": "literal"},
    ]
    if login_ep:
        login_method, login_path = _split_endpoint(login_ep)
        register_path = ""
        if auth_flow.get("register_endpoint") and not auth_flow.get("register_requires_captcha", True):
            register_path = _split_endpoint(auth_flow["register_endpoint"])[1]
        roles.append({
            "name": "default",
            "auth": {
                "strategy": "auto_login",
                "login_method": auth_flow.get("login_method") or login_method,
                "login_path": auth_flow.get("login_path") or login_path,
                "login_body": {"username": "${test_username}", "password": "${test_password}"},
                "token_extract": {
                    "strategy": "jsonpath",
                    "jsonpath": "$." + (auth_flow.get("token_in_response") or "data.token"),
                },
                "credentials": {"username": "${test_username}", "password": "${test_password}"},
                "token_header": auth_flow.get("token_header") or "Authorization",
                "token_prefix": auth_flow.get("token_prefix", ""),
                "register_path": register_path,
            },
        })
        variables.append({"name": "auto_token", "value": "", "strategy": "literal"})

    steps = []
    for idx, e in enumerate(relevant_edges):
        caller = intf_by_id.get(e.get("from", ""))
        if caller:
            step_method = caller.get("method", "GET")
            step_path = caller.get("full_path", "/health")
            step_desc = f"调用者回归验证 — {e['from']} (caller) → {e['to']} (target), edge_type={e['type']}"
        else:
            step_method = "GET"
            step_path = "/health"
            step_desc = f"调用者回归验证 — {e['from']} → {e['to']} (caller 不在接口注册表里, fallback /health)"

        # 回归步骤同样替换路径参数，避免请求字面量 {id}
        if caller:
            for pp in caller.get("request", {}).get("path_params", []):
                pname = pp.get("name", "") if isinstance(pp, dict) else str(pp)
                if not pname:
                    continue
                step_path = re.sub(r"\{" + re.escape(pname) + r"(?::[^}]*)?\}", "${" + pname + "}", step_path)
                if not any(v["name"] == pname for v in variables):
                    variables.append({"name": pname, "value": "1", "strategy": "literal"})

        step = {
            "name": f"regression_caller_{idx}_{_sanitize_id(e['from'])}",
            "description": step_desc,
            "method": step_method,
            "path": step_path,
            "_api_id": e.get("from", ""),
            "assertions": {"status_code": _default_regression_status(step_method, registry)},
            "on_failure": "continue",
            # P1-1: 回归调用链步骤为推断证据（源码调用图推断，未证实），显式写出。
            "evidence_kind": "inference",
            # P1（Awesome QA Skills）：回归调用链发现同样可交接——声明验证方法与关闭条件。
            "validation_method": f"重放调用者 {e['from']} 请求并断言目标接口 {e['to']} 不受影响（成功或业务码成功）",
            "close_condition": f"调用者 {e['from']} 回归验证通过且目标接口 {e['to']} 行为与基线一致",
            "tags": ["regression", "caller_propagation", e.get("type", "")],
        }
        if caller and caller.get("auth_required"):
            step["auth_ref"] = "auto_token"
        steps.append(step)

    # P0-2: 回归场景必须执行 target 本身，否则只跑了 caller 没跑被影响接口
    target_path = intf.get("full_path", "/health")
    target_pparams = intf.get("request", {}).get("path_params", [])
    for pp in target_pparams:
        pname = pp.get("name", "") if isinstance(pp, dict) else str(pp)
        if not pname:
            continue
        target_path = re.sub(r"\{" + re.escape(pname) + r"(?::[^}]*)?\}", "${" + pname + "}", target_path)
        if not any(v["name"] == pname for v in variables):
            variables.append({"name": pname, "value": "1", "strategy": "literal"})
    target_step = {
        "name": f"regression_target_{_sanitize_id(intf['id'])}",
        "description": f"回归目标接口执行 — {intf['id']}",
        "method": intf.get("method", "GET"),
        "path": target_path,
        "_api_id": intf.get("id", ""),
        "assertions": {"status_code": _default_regression_status(intf.get("method", "GET"), registry)},
        "on_failure": "continue",
        # P1-1: 回归目标步骤为实测事实（真实执行被影响接口），显式写出。
        "evidence_kind": "fact",
        # P1（Awesome QA Skills）：回归目标为实测事实，关闭条件即"执行通过"。
        "validation_method": f"真实执行目标接口 {intf.get('id', '')} 并断言返回与基线一致",
        "close_condition": f"目标接口 {intf.get('id', '')} 执行通过且响应符合预期",
        "tags": ["regression", "target"],
    }
    # P0-2: target 步骤必须携带真实请求体/查询参数，否则 POST 接口会因空 body 返回 500
    target_req = _build_target_request(intf)
    if target_req:
        target_step["request"] = target_req
    if intf.get("auth_required"):
        target_step["auth_ref"] = "auto_token"
    steps.append(target_step)

    return {
        "scenario_id": scenario_id,
        "scenario_type": "regression",
        "description": f"调用图回归链路 — {intf['id']} ({len(relevant_edges)} 个 caller)",
        "priority": "P1",
        # P0（Awesome QA Skills）：回归场景由源码调用图推断生成，运行前未执行。
        "evidence_state": "not_run",
        "tags": ["regression", "caller_propagation"],
        "roles": roles,
        "variables": variables,
        "on_failure": "continue",
        "setup": {"db_cleanup_before": []},
        "teardown": {"db_cleanup_after": []},
        "steps": steps,
    }


_MAP_KEY_NUMERIC_RE = re.compile(
    r"(?:amount|price|total|fee|cost|balance|money|paymentamount|version|page|size|limit|"
    r"count|num|quantity|qty|age|stock|offset|delayms|timeoutms|durationms|timeout|"
    r"seconds|millis)$", re.I)
_MAP_KEY_ARRAY_NAMES = ("items", "list", "events", "orders", "records", "rows", "tags", "ids", "users")
_MAP_KEY_OBJECT_NAMES = ("customer", "address", "payment", "metadata", "config", "payload",
                         "extra", "params", "filter", "data", "options")
# 已知语义键的合法默认值：避免占位串触发服务端枚举/日期解析异常（被兜底成 500）。
_MAP_KEY_SCALAR_TEMPLATES = {
    "channel": "ALIPAY",
    "currency": "CNY",
    "occurredat": "2026-12-21T10:00:00+08:00",
}
# 嵌套对象/数组的最小合法模板：避免空对象/空数组导致嵌套字段为 null 触发 NPE。
_MAP_KEY_OBJECT_TEMPLATES = {
    "customer": {
        "name": "test customer",
        "phone": "13800138000",
        "address": {"province": "广东省", "city": "深圳市", "zip": "518000"},
    },
    "address": {"province": "广东省", "city": "深圳市", "zip": "518000"},
    "payment": {"method": "WALLET"},
}
_MAP_KEY_ARRAY_TEMPLATES = {
    # 兼容两类常见批量项契约：{sku,quantity,unitPrice}（订单明细）与 {name,quantity,price}（批量创建）
    "items": [{"name": "test item", "sku": "SKU-001", "quantity": 1, "unitPrice": 1, "price": 1}],
}


def _clone_placeholder(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _clone_placeholder(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_placeholder(v) for v in value]
    return value


def _map_key_placeholder(name: str) -> Any:
    """Map<String,Object> 请求体键的占位值（与 modeler._map_body_placeholder 同口径）。

    服务端常对 Map body 字段强转（(Number) get("version") / (List) get("items") /
    (Map) get("customer")），统一给字符串会 ClassCastException 兜底 500。
    """
    low = (name or "").lower()
    if low in _MAP_KEY_SCALAR_TEMPLATES:
        return _MAP_KEY_SCALAR_TEMPLATES[low]
    if low in _MAP_KEY_OBJECT_TEMPLATES:
        return _clone_placeholder(_MAP_KEY_OBJECT_TEMPLATES[low])
    if low in _MAP_KEY_ARRAY_TEMPLATES:
        return _clone_placeholder(_MAP_KEY_ARRAY_TEMPLATES[low])
    if low.endswith("id") or low.endswith("key"):
        return "test${rand4}"
    if low.endswith(("url", "link", "website", "callback")):
        return "https://example.com/${rand4}"
    if low.endswith("email"):
        return "test${rand4}@example.com"
    if low.endswith(("phone", "mobile", "tel")):
        return "13800138000"
    if _MAP_KEY_NUMERIC_RE.search(low):
        return 1
    if low.endswith("ids") or low in _MAP_KEY_ARRAY_NAMES:
        return []
    if low in _MAP_KEY_OBJECT_NAMES:
        return {}
    return "test${rand4}"


def _build_target_request(intf: dict) -> dict:
    """P0-2: 为回归 target 步骤构建最小合法请求（body/query），避免空请求触发 500。"""
    method = (intf.get("method") or "GET").upper()
    req: dict = {}
    request = intf.get("request", {}) or {}
    body_fields = request.get("body_fields") or []
    body_type = (request.get("body_type") or "").strip()
    has_declared_body = body_type and body_type not in ("void", "Void")
    consumes = [str(c).lower() for c in (request.get("consumes") or [])]

    def _pick_content_type() -> str:
        # 请求带 Content-Type 才能匹配 @PostMapping(consumes=...)：即使无 @RequestBody
        # （如仅 @RequestParam 的 POST），缺媒体类型也会被 Spring 以 415 拒绝。
        if any("multipart/form-data" in c for c in consumes):
            return "multipart/form-data"
        if any("application/x-www-form-urlencoded" in c for c in consumes):
            return "application/x-www-form-urlencoded"
        if any("xml" in c for c in consumes):
            return "application/xml"
        if any("text/plain" in c for c in consumes):
            return "text/plain"
        return "application/json"

    if method in ("POST", "PUT", "PATCH") and (body_fields or has_declared_body):
        body: dict = {}
        for bf in body_fields:
            if not isinstance(bf, dict) or bf.get("ignored"):
                continue
            fname = bf.get("name", "")
            ftype = (bf.get("type") or "string").lower()
            if not fname or fname in ("id", "serialVersionUID"):
                continue
            if bf.get("source") == "map_body_key":
                body[fname] = _map_key_placeholder(fname)
                continue
            if ftype in ("integer", "int", "long", "number"):
                body[fname] = 1
            elif ftype in ("boolean", "bool"):
                body[fname] = False
            elif ftype in ("array", "list"):
                body[fname] = []
            else:
                body[fname] = "test${rand4}"
        # body_type 存在但无 DTO 字段（@RequestBody Map）：仍要带 JSON body + Content-Type，
        # 否则 consumes=application/json 的接口会因缺请求体/媒体类型被 Spring 兜底 500。
        if not body:
            body = {"name": "test${rand4}", "description": "test"}
        req["body"] = body
    if method in ("POST", "PUT", "PATCH"):
        req["headers"] = {"Content-Type": _pick_content_type()}
    query_params = intf.get("request", {}).get("query_params") or []
    if query_params:
        query: dict = {}
        for qp in query_params:
            qname = qp.get("name", "") if isinstance(qp, dict) else str(qp)
            qtype = (qp.get("type") or "string").lower() if isinstance(qp, dict) else "string"
            qrequired = bool(qp.get("required", False)) if isinstance(qp, dict) else False
            if not qname:
                continue
            # 可选 query 参数交给服务端默认值：为 status/businessFail 等可选参数塞占位值
            # 会触发 40001 业务校验或切到故障分支（测试构造副作用，不是接口缺陷）。
            if not qrequired:
                continue
            # P0-2: 按参数类型给合法值，避免把 "testxxxx" 传给 int 参数导致 500
            if qtype in ("integer", "int", "long", "number"):
                query[qname] = 1
            elif qtype in ("boolean", "bool"):
                query[qname] = False
            elif qtype in ("object", "map"):
                # P0-2: 分页等对象参数（如 Pageable 的 page/size）实际是数值
                query[qname] = 1
            else:
                query[qname] = "test${rand4}"
        if query:
            req["query"] = query
    # 文件上传接口（@RequestParam MultipartFile）：回归 target 同样必须发送文件 part，
    # 否则服务端因缺文件参数拒绝（回归链路假失败）。runner 依据 body 中的文件键转 multipart 上传。
    file_params = intf.get("request", {}).get("file_params") or []
    if method in ("POST", "PUT", "PATCH") and file_params:
        mp_body: dict = {}
        for fp in file_params:
            fname = fp.get("name", "") if isinstance(fp, dict) else str(fp)
            if not fname:
                continue
            mp_body[fname] = "test.txt"
        if mp_body:
            req["body"] = mp_body
            # 文件上传必须声明 multipart/form-data，否则 runner 按 JSON 发送会被拒绝
            req.setdefault("headers", {})["Content-Type"] = "multipart/form-data"
    return req


def _default_regression_status(method: str, registry: dict | None = None) -> int:
    """回归链路状态码：优先 registry.http_status，其次 200（不臆断 201/204）。"""
    hs = (registry or {}).get("http_status") or {}
    default = hs.get("default_success")
    if isinstance(default, int) and not isinstance(default, bool):
        return default
    return 200


# ── OWASP API Security Top 10 (2023) 映射 ─────────────────────────────
# 借鉴 OWASP Automated Threat Framwork (OATF) 的思路, 把每条 N1~N8 规则
# 映射到对应的 OWASP API Top 10 攻击类别, 用于构建 TRACEABILITY 矩阵。
# 详见: https://owasp.org/API-Security/editions/2023 edition/0x00-top10

_OWASP_API_TOP10 = {
    "API1": "Broken Object Level Authorization (BOLA)",
    "API2": "Broken Authentication",
    "API3": "Broken Object Property Level Authorization",
    "API4": "Unrestricted Resource Consumption",
    "API5": "Broken Function Level Authorization (BFLA)",
    "API6": "Unrestricted Access to Sensitive Business Flows",
    "API7": "Server-Side Request Forgery (SSRF)",
    "API8": "Security Misconfiguration",
    "API9": "Improper Inventory Management",
    "API10": "Unsafe Consumption of APIs",
}

# B7：按 OWASP API Security Top 10 (2023) 语义重映射。
# 旧表把 N1（参数校验）/N3（类型错误）错挂到 API7（SSRF），并把 API3/API5 描述混为
# 同一个 BFLA；这里按"参数/属性校验 → API3、鉴权 → API2、功能级越权 → API5、
# 资源归属 → API1、请求体/资源消耗 → API4、协议/头/Content-Type → API8"修正。
_N_RULE_TO_OWASP: dict[str, list[str]] = {
    "N1": ["API3"],
    "N2": ["API2"],
    "N3": ["API3"],
    "N4": ["API8"],
    "N5": ["API1"],
    "N6": ["API1", "API5"],
    "N7": ["API4"],
    "N8": ["API5", "API8"],
    "N9": ["API8"],
    "N10": ["API8"],
}


def _registry_rule_hits(registry: dict) -> set[tuple[str, str]]:
    return {
        (intf.get("id", ""), (nr or {}).get("rule", ""))
        for intf in registry.get("interfaces", []) or []
        for nr in intf.get("negative_scenarios", []) or []
        if (nr or {}).get("rule")
    }


def _landed_rule_hits(negative_scenarios: list[dict]) -> set[tuple[str, str]]:
    """从最终负向场景 step 的 tags 提取已落地 (接口, 规则) 命中。"""
    hits: set[tuple[str, str]] = set()
    for sc in negative_scenarios or []:
        for st in (sc or {}).get("steps") or []:
            if not isinstance(st, dict):
                continue
            api_id = st.get("_api_id") or st.get("api_id")
            rule = next((str(t) for t in (st.get("tags") or [])
                         if re.match(r"^N\d", str(t))), "")
            if api_id and rule:
                hits.add((api_id, rule))
    return hits


def _collect_rule_hits(registry: dict, negative_scenarios: list[dict]) -> list[tuple[str, str]]:
    """B6：优先以最终生效的负向场景为准，避免"统计 698 条规则、实际只生成 287 步"的脱节。

    有场景产物时用场景标签（含注入的 N7_EXC_* / N9 / N10 / N1_004）；
    无场景产物（如仅清单模式）时回退到 registry 规则。
    """
    landed = _landed_rule_hits(negative_scenarios)
    return sorted(landed or _registry_rule_hits(registry))


def generate_traceability_matrix(registry: dict, negative_scenarios: list[dict]) -> dict:
    """构建 TRACEABILITY 矩阵 — N规则 × OWASP API Top10 × 覆盖接口。"""
    matrix: dict[str, dict[str, list[str]]] = {}
    for n_prefix, owasp_codes in _N_RULE_TO_OWASP.items():
        matrix[n_prefix] = {oc: [] for oc in owasp_codes}

    rule_hits = _collect_rule_hits(registry, negative_scenarios)
    injected_hits = len(_landed_rule_hits(negative_scenarios) - _registry_rule_hits(registry))
    for intf_id, rule in rule_hits:
        for n_prefix, owasp_codes in _N_RULE_TO_OWASP.items():
            if rule.startswith(n_prefix):
                for oc in owasp_codes:
                    if intf_id not in matrix[n_prefix][oc]:
                        matrix[n_prefix][oc].append(intf_id)

    coverage: dict[str, int] = {}
    for oc in _OWASP_API_TOP10:
        total = 0
        for n_prefix, owasp_codes in _N_RULE_TO_OWASP.items():
            if oc in owasp_codes:
                total += len(matrix[n_prefix].get(oc, []))
        coverage[oc] = total

    return {
        "owasp_api_top10": _OWASP_API_TOP10,
        "n_rule_to_owasp": _N_RULE_TO_OWASP,
        "matrix": matrix,
        "coverage_per_owasp": coverage,
        "total_interfaces": len(registry["interfaces"]),
        "total_rule_hits": len(rule_hits),
        "injected_rule_hits": injected_hits,
        "generated_from": "api-negative-scenario-modeler",
    }


def render_traceability_md(traceability: dict) -> str:
    lines = ["# TRACEABILITY Matrix — N规则 ↔ OWASP API Top 10\n"]
    lines.append("## N 规则 → OWASP 映射\n")
    lines.append("| N 规则簇 | OWASP Top 10 | 覆盖接口数 | 覆盖接口 |")
    lines.append("|----------|-------------|-----------|---------|")
    for n_prefix, owasp_codes in traceability["n_rule_to_owasp"].items():
        for oc in owasp_codes:
            covered = traceability["matrix"].get(n_prefix, {}).get(oc, [])
            short_intfs = ", ".join(covered[:5]) + (" ..." if len(covered) > 5 else "")
            lines.append(f"| {n_prefix}* | {oc} ({_OWASP_API_TOP10.get(oc, '')}) | {len(covered)} | {short_intfs or '-'} |")
        else:
            if not owasp_codes:
                lines.append(f"| {n_prefix}* | — | 0 | — |")

    lines.append("\n## OWASP Top 10 覆盖率\n")
    lines.append("| OWASP ID | 描述 | 被覆盖接口总数 |")
    lines.append("|----------|------|---------------|")
    for oc, desc in traceability["owasp_api_top10"].items():
        cov = traceability["coverage_per_owasp"].get(oc, 0)
        bar = "█" * min(20, cov // 5) if cov > 0 else ""
        lines.append(f"| {oc} | {desc} | {cov} {bar} |")

    lines.append(f"\n> Matrix 自动生成, 共 {traceability['total_interfaces']} 个接口参与。")
    return "\n".join(lines)


# ── 注入报告 ────────────────────────────────────────────────────────

def generate_injection_report(registry: dict, negative_scenarios: list[dict],
                               traceability: dict | None = None) -> str:
    total_intfs = len(registry["interfaces"])
    # B6：统计口径以最终生效规则为准（含 _inject_* 注入规则），与产物对齐
    rule_hits = _collect_rule_hits(registry, negative_scenarios)
    total_neg_rules = len(rule_hits)
    landed = _landed_rule_hits(negative_scenarios)
    registry_hits = _registry_rule_hits(registry)
    # B6：registry 存在重复接口条目时场景会重复生成同一 scenario_id（落盘互相覆盖），
    # 统计必须按 scenario_id 去重，否则"步骤数/文件数"与磁盘产物对不上。
    unique_scenes: dict[str, dict] = {}
    for sc in negative_scenarios or []:
        unique_scenes.setdefault(sc.get("scenario_id"), sc)
    steps_total = sum(len(sc.get("steps") or []) for sc in unique_scenes.values())
    rules_by_code: dict[str, int] = {}
    for _intf_id, code in rule_hits:
        code = code or "?"
        rules_by_code[code] = rules_by_code.get(code, 0) + 1

    lines = [
        "# 负向场景注入报告\n",
        f"- 接口总数: {total_intfs}",
        f"- 注册表规则命中（去重）: {len(registry_hits)}",
        f"- 已落地规则命中: {len(landed)}（负向步骤 {steps_total} 条，含注入规则 N7_EXC_*/N9/N10/N1_004）",
        f"- 注入规则命中（注册表之外）: {len(landed - registry_hits)}",
        f"- 平均每接口: {total_neg_rules / max(total_intfs, 1):.1f}",
        f"- 产出负向场景文件: {len(unique_scenes)}\n",
        "## N1~N10 规则分布\n",
    ]
    for code, count in sorted(rules_by_code.items()):
        lines.append(f"- {code}: {count} 次")
    lines.append("\n## 接口级负向清单\n")
    by_intf: dict[str, list[str]] = {}
    for intf_id, code in rule_hits:
        by_intf.setdefault(intf_id, []).append(code)
    for intf_id in sorted(by_intf):
        lines.append(f"\n### {intf_id}\n")
        for code in sorted(set(by_intf[intf_id])):
            lines.append(f"- [{code}]")

    if traceability:
        lines.append("\n## OWASP TRACEABILITY 摘要\n")
        for oc, cov in traceability["coverage_per_owasp"].items():
            desc = traceability["owasp_api_top10"].get(oc, "")
            lines.append(f"- **{oc}** {desc}: {cov} 个接口被覆盖")
        lines.append(f"\n> 完整矩阵见 `traceability_matrix.md` / `.json`")
    return "\n".join(lines)


# ── focus_apis 解析 ─────────────────────────────────────────────────

def parse_focus_apis(focus_arg: str | None, change_context: dict | None) -> list[str] | None:
    if focus_arg:
        if "," in focus_arg:
            return [f.strip() for f in focus_arg.split(",") if f.strip()]
        return [focus_arg]
    if change_context and change_context.get("api_references"):
        return change_context["api_references"]
    return None


# ── 主入口 ──────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="api-negative-scenario-modeler v5")
    ap.add_argument("--registry", required=True, help="enriched_registry.json")
    ap.add_argument("--odg", required=True, help="odg.json")
    ap.add_argument("--change-context", default=None, help="change_context.json")
    ap.add_argument("--focus", default=None, help="聚焦接口")
    ap.add_argument("--business-state-rules", default=None,
                    help="业务状态机反例规则 YAML（声明式，如「已支付订单不可取消」）；"
                         "格式示例见 patterns/business_state_rules.example.yaml，"
                         "具体规则由使用方按项目维护，不传则不加此类用例")
    ap.add_argument("--output", required=True, help="输出目录")
    args = ap.parse_args()

    # 依赖门禁（rc=3）：导入期只记录标志，这里统一退出
    if not _DEPS_OK:
        log.error("依赖校验未通过，终止负向建模（rc=3）")
        return 3

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    # handoff 契约: scenarios/negative/*.yaml + scenarios/regression/*.yaml
    negative_dir = out_dir / "scenarios" / "negative"
    regression_dir = out_dir / "scenarios" / "regression"
    negative_dir.mkdir(parents=True, exist_ok=True)
    regression_dir.mkdir(parents=True, exist_ok=True)

    registry = _load_json(args.registry)
    odg = _load_json(args.odg)

    change_context = None
    if args.change_context and os.path.isfile(args.change_context):
        change_context = _load_json(args.change_context)

    focus_apis = parse_focus_apis(args.focus, change_context)
    # change_driven 增强: 把变更接口在 ODG 上的上游 caller 也追加进 focus_apis，
    # 确保回归场景能覆盖"改了 A → 调 A 的 B 也要回归"。全量模式（无 change_context.api_references）跳过。
    if change_context and change_context.get("api_references"):
        change_set = set(change_context["api_references"])
        # 与回归场景共用同一份调用图边，避免两处数据源不一致
        odg_edges = _call_graph_edges(odg)
        caller_ids: set[str] = set()
        for edge in odg_edges:
            if edge.get("to") in change_set:
                caller_ids.add(edge.get("from"))
        caller_ids.discard(None)
        # 只追加 direct 变更的 callers（间接变更已在 api_references 里），避免无限扩展
        direct_only = {
            r.get("id") for r in (change_context.get("api_references_with_source") or [])
            if r.get("source") == "direct"
        } or change_set
        direct_callers: set[str] = set()
        for edge in odg_edges:
            if edge.get("to") in direct_only:
                direct_callers.add(edge.get("from"))
        direct_callers.discard(None)
        extra = sorted(direct_callers - change_set)
        if extra:
            if focus_apis is None:
                focus_apis = list(change_set) + extra
            else:
                focus_apis = list(dict.fromkeys(list(focus_apis) + extra))
            log.info("  change_driven 追加 %d 个 ODG 上游 caller 到 focus_apis 做回归覆盖: %s",
                     len(extra), extra[:5])
    log.info("focus_apis: %s", focus_apis if focus_apis else "全量")

    log.info("构建负向 + 回归场景")
    try:
        business_rules = load_business_state_rules(args.business_state_rules)
    except ValueError as exc:
        log.error("业务状态机规则不可用（fail closed，rc=3）: %s", exc)
        return 3
    if business_rules:
        log.info("  业务状态机反例规则 %d 条", len(business_rules))
    negative, regression = build_negative_scenarios(registry, odg, focus_apis,
                                                    business_rules)
    if business_rules:
        audit = business_state_audit(business_rules, registry)
        (out_dir / "business_state_rules.json").write_text(
            json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
        for item in audit["unmatched"]:
            log.warning("  业务规则未命中任何接口（需检查 api 写法）: %s ← %s",
                        item["id"], item["api"])

    def _unique_by_id(scenes: list[dict]) -> list[dict]:
        """B6：registry 重复接口会生成同 scenario_id 的重复场景，落盘只需一次。"""
        seen: set[str] = set()
        unique: list[dict] = []
        for sc in scenes:
            sid = str(sc.get("scenario_id") or "")
            if sid in seen:
                continue
            seen.add(sid)
            unique.append(sc)
        return unique

    negative = _unique_by_id(negative)
    regression = _unique_by_id(regression)

    for sc in negative:
        fp = negative_dir / f"{sc['scenario_id']}.yaml"
        _save_yaml(str(fp), sc)
        log.info("  ✓ %s", fp.name)
    for sc in regression:
        fp = regression_dir / f"{sc['scenario_id']}.yaml"
        _save_yaml(str(fp), sc)
        log.info("  ✓ %s", fp.name)

    traceability = generate_traceability_matrix(registry, negative)
    trace_json_path = out_dir / "traceability_matrix.json"
    with open(trace_json_path, "w", encoding="utf-8") as f:
        json.dump(traceability, f, ensure_ascii=False, indent=2)
    log.info("  ✓ %s", trace_json_path.name)

    trace_md_path = out_dir / "traceability_matrix.md"
    with open(trace_md_path, "w", encoding="utf-8") as f:
        f.write(render_traceability_md(traceability))
    log.info("  ✓ %s", trace_md_path.name)

    report_md = generate_injection_report(registry, negative, traceability=traceability)
    report_path = out_dir / "negative_injection_report.md"
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report_md)

    log.info("✓ 负向 %d 个 + 回归 %d 个 + injection_report.md + traceability_matrix", len(negative), len(regression))
    return 0


if __name__ == "__main__":
    sys.exit(main())
