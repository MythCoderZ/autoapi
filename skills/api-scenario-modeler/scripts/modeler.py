#!/usr/bin/env python3
"""api-scenario-modeler v6 — 从 enriched_registry + odg 生成正向主链路 scenario YAML。

用法:
    python modeler.py --registry enriched_registry.json --odg odg.json --output out_dir
            [--strategy odg_topology|functional_binding|auto]
            [--user-stories stories.yaml]    # functional 模式
            [--focus "POST /api/users/*"]   # change_driven 模式
            [--change-context cc.json]

三种策略:
    odg_topology      全量 ODG 拓扑排序驱动（full / change_driven 模式）
    functional_binding 按 user_stories 挑选 API 子集（functional 模式）
    auto              根据参数自动选择（默认）

产出: scenarios/main/*.yaml  scenarios/pairwise/*.yaml  scenarios/functional/*.yaml
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob as glob_mod
import hashlib
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("modeler")

# 语义上必然需要认证的端点（即使安全配置声明 permitAll）：登出/刷新/当前用户
_AUTH_FORCE_PATHS = ("/logout", "/refresh", "/me")

# 环境依赖校验：bootstrap 位于 api-test-pipeline/（编排层），子项目单独运行也引用之。
# 注意：不在导入期 sys.exit()——那会把导入本模块的进程（测试/编排/复用方）一起杀掉；
# 只记录标志，由 main() 入口统一以 rc=3 退出。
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

# P0-4: 引入 pairwise 组合生成器
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from pairwise import (
        generate_pairwise,
        generate_pairwise_constrained_meta as _pairwise_meta_constrained,
        generate_pairwise_meta as _pairwise_meta,
        load_params_from_registry,
    )
except ImportError:
    generate_pairwise = None
    load_params_from_registry = None

    def _pairwise_meta(params, **_kwargs):
        return {"combinations": [], "degraded": False, "note": ""}

    def _pairwise_meta_constrained(params, **_kwargs):
        return {"combinations": [], "degraded": False, "note": "", "algorithm": "none"}


def _load_json(fp: str) -> dict:
    with open(fp, encoding="utf-8") as f:
        return json.load(f)


def _load_yaml(fp: str) -> Any:
    with open(fp, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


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


# ── 命名辅助 ──────────────────────────────────────────────────────────

def _sanitize_id(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", s)


def _api_key(intf: dict) -> str:
    """接口唯一键：method + full_path 的短哈希，避免 controller+method 命名冲突。"""
    import hashlib
    raw = f"{intf.get('method', '')} {intf.get('full_path', '')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


def _split_endpoint(endpoint: str) -> tuple[str, str]:
    """'POST /login' → ('POST', '/login')。"""
    parts = (endpoint or "").strip().split(" ", 1)
    if len(parts) == 2:
        return parts[0].upper(), parts[1]
    return "POST", endpoint or "/login"


def _sql_column(java_name: str) -> str:
    """Java 驼峰字段 → DB snake_case 列名（deptId → dept_id）。"""
    name = java_name or ""
    if "_" in name:
        return name
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower() or name


def _build_prep_steps(auth_flow: dict, interfaces: list[dict], registry: dict) -> list[dict]:
    """无验证码的 register 接口作为前置注册步骤，使用真实 DTO 字段并校验业务码。"""
    register_ep = auth_flow.get("register_endpoint", "")
    if not register_ep or auth_flow.get("register_requires_captcha", True):
        return []
    # register 已在当前场景 steps 中时不再重复
    if any(f"{i['method']} {i['full_path']}" == register_ep for i in interfaces):
        return []
    method, path = _split_endpoint(register_ep)

    # 从 registry 查找 register 接口，用真实 body_fields 构建请求体
    reg_intf = None
    for i in registry.get("interfaces", []):
        if f"{i.get('method','')} {i.get('full_path','')}" == register_ep:
            reg_intf = i
            break
    if reg_intf:
        body = _build_default_body(reg_intf)
        # 注册账号必须与 auto_login 使用的凭据一致，否则登录必然失败
        body["username"] = "${test_username}"
        body["password"] = "${test_password}"
        if "email" in body:
            body["email"] = "test${rand4}@example.com"
        if "phone" in body:
            body["phone"] = "13800138000"
    else:
        body = {"username": "${test_username}", "password": "${test_password}"}

    # 业务码断言：从 response_format 读取（字段名与成功码均来自源码，不硬编码）
    rf = registry.get("response_format") or {}
    success_code = rf.get("success_value")
    code_field = rf.get("code_field") or "code"
    # 注册可能因账号已存在而返回业务拒绝码（重复执行同一场景时），
    # 这属于前置数据状态而非接口缺陷，允许成功码或已存在类错误码
    error_codes = [c for c in rf.get("error_codes") or [] if isinstance(c, int)]
    assertions = {"status_code": 200}
    if isinstance(success_code, int) and not isinstance(success_code, bool):
        if error_codes:
            assertions["jsonpath"] = [{
                "path": f"$.{code_field}", "operator": "in",
                "expected": [success_code] + error_codes,
                "message": f"$.{code_field} 应为成功({success_code})或已存在等业务拒绝码",
            }]
        else:
            assertions["jsonpath"] = [
                {"path": f"$.{code_field}", "operator": "eq", "expected": success_code}]
    return [{
        "name": "prep_register",
        "method": method,
        "path": path,
        "description": f"前置注册测试账号（{register_ep}）",
        # P1-1: prep 步骤同样必须携带来源接口标识（来自 auth_flow 的 register 端点）
        "_api_id": f"{method} {path}",
        "request": {
            "headers": {"Content-Type": "application/json"},
            "body": body,
        },
        "assertions": assertions,
        "on_failure": "continue",
        "evidence_kind": "inference",
        "tags": ["prep", "register"],
    }]


def _build_db_cleanup(interfaces: list[dict], registry: dict) -> list[str]:
    """P1-3: 只生成能定位主键/唯一键的 DELETE，无法确定条件时留空。"""
    table_map = {t.get("name"): t for t in registry.get("tables", [])}
    seen: set[tuple[str, str]] = set()
    cleanup: list[str] = []
    for intf in interfaces:
        pnames = [
            pp.get("name", "") if isinstance(pp, dict) else str(pp)
            for pp in intf.get("request", {}).get("path_params", [])
        ]
        pnames = [p for p in pnames if p]
        if not pnames:
            continue
        for op in intf.get("db", {}).get("tables_touched", []):
            if not isinstance(op, dict) or op.get("via") == "path_inference":
                continue
            tbl = op.get("table", "")
            meta = table_map.get(tbl)
            if not tbl or not meta:
                continue
            cols = meta.get("columns", [])
            col_names = [c.get("name", "") for c in cols]
            pk = next((c.get("name", "") for c in cols if c.get("pk")), "")
            chosen = None
            for p in pnames:
                if p == pk or p in col_names:
                    chosen = (p, p)
                    break
                for c in col_names:
                    if c.lower().replace("_", "") == p.lower():
                        chosen = (c, p)
                        break
                if chosen:
                    break
            if not chosen:
                continue
            col, param = chosen
            key = (tbl, col)
            if key in seen:
                continue
            seen.add(key)
            cleanup.append(f"DELETE FROM {tbl} WHERE {_sql_column(col)} = ${{{param}}}")
    return cleanup


def _extract_entity_name(path: str) -> str:
    parts = [p for p in path.split("/") if p and not p.startswith("{")]
    if not parts:
        return "resource"
    last = parts[-1]
    if last in ("login", "register", "auth", "health", "actuator", "ping", "status"):
        return parts[-2] if len(parts) > 1 else last
    # 复数还原：ies → y，ses/xes/ches/shes → 去 es，其余 s → 去 s
    if last.endswith("ies"):
        return last[:-3] + "y"
    if last.endswith(("ses", "xes", "ches", "shes")):
        return last[:-2]
    return last[:-1] if last.endswith("s") else last


# ── Step 0: focus_apis 解析 ──────────────────────────────────────────

def _safe_regex(pattern: str) -> "re.Pattern[str] | None":
    """编译用户传入的 focus 模式；非法正则返回 None，由调用方退化为字面量匹配。

    --focus 允许直接写接口 id 或含特殊字符的路径，历史上 re.match/re.search
    遇到非法正则会抛 re.error 让整个建模中断；这里改为告警 + 降级。
    """
    try:
        return re.compile(pattern)
    except re.error as exc:
        log.warning("  focus 模式不是合法正则，按字面量匹配: %s (%s)", pattern, exc)
        return None


def parse_focus_apis(focus_arg: str | None, change_context: dict | None, registry: dict) -> list[str] | None:
    if focus_arg:
        if os.path.isfile(focus_arg):
            with open(focus_arg, encoding="utf-8") as f:
                raw = yaml.safe_load(f) or []
            if isinstance(raw, list):
                return raw
        if "," in focus_arg:
            return [f.strip() for f in focus_arg.split(",") if f.strip()]
        rx = _safe_regex(focus_arg)
        if rx is None:
            ids = [i["id"] for i in registry["interfaces"] if i["id"].startswith(focus_arg)]
        else:
            ids = [i["id"] for i in registry["interfaces"] if rx.match(i["id"])]
        if ids:
            return ids
        return [focus_arg]
    if change_context and change_context.get("api_references"):
        return change_context["api_references"]
    return None


def filter_interfaces(interfaces: list[dict], focus_apis: list[str] | None) -> list[dict]:
    if not focus_apis:
        return interfaces
    focus_set = set(focus_apis)
    # 预编译一次，非法正则退化为字面量子串匹配
    patterns = [(raw, _safe_regex(raw)) for raw in focus_apis]
    matched = []
    for i in interfaces:
        if i["id"] in focus_set:
            matched.append(i)
            continue
        for raw, rx in patterns:
            if (rx.search(i["id"]) if rx else raw in i["id"]):
                matched.append(i)
                break
    return matched


# ── Step 0.7: strategy 自动选择 + user_stories 解析 ─────────────────

def decide_strategy(args_strategy: str | None, user_stories_path: str | None, focus_apis: list[str] | None) -> str:
    if args_strategy and args_strategy != "auto":
        return args_strategy
    if user_stories_path or focus_apis is None and not focus_apis:
        if user_stories_path:
            return "functional_binding"
    if focus_apis:
        return "odg_topology"
    return "odg_topology"


def parse_user_stories(path: str) -> list[dict]:
    if not path or not os.path.isfile(path):
        return []
    raw = _load_yaml(path)
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        stories = raw.get("user_stories", raw.get("stories", []))
        if isinstance(stories, list):
            return stories
    return []


# ── Step 1~3: odg_topology 策略主链路场景生成 ────────────────────────

def _demote_priority_without_db_asserts(scenario: dict) -> None:
    """无 DB 写证据的场景不得冒充 P0（红线一票否决：P0 必须有 DB 断言）。

    纯读接口（GET echo/stat/public）、缓存/文件/令牌类操作没有可断言的落库结果，
    硬塞 db_asserts 只会制造假证据。按证据能力降为 P1，tags 同步，声明与实现一致。
    """
    if str(scenario.get("priority") or "") != "P0":
        return
    if any(st.get("db_asserts") for st in scenario.get("steps") or []):
        return
    scenario["priority"] = "P1"
    scenario["tags"] = ["P1" if t == "P0" else t
                        for t in (scenario.get("tags") or [])]


def generate_odg_topology_scenario(interfaces: list[dict], odg: dict, registry: dict) -> list[dict]:
    """按 entity 分组生成独立 CRUD 链路场景 + 公共 auth 前置场景。

    拆分策略:
      - scenario_auth_setup: register → login (若存在), 仅免鉴权接口, 单独文件
      - scenario_{entity}_crud: 每个 entity 一条完整 CRUD 链路, 节点数可控
      - 好处: 一个 entity 链路失败不会阻塞其他 entity 的场景执行
    """
    topo = odg.get("topological_order", [])
    intf_by_id = {i["id"]: i for i in registry["interfaces"]}
    interfaces_by_id = {i["id"]: i for i in interfaces}

    auth_flow = registry.get("auth_flow", {})
    login_ep = auth_flow.get("login_endpoint", "")
    register_ep = auth_flow.get("register_endpoint", "")

    scenarios = []
    auth_intfs = []
    if register_ep and register_ep in intf_by_id:
        auth_intfs.append(intf_by_id[register_ep])
    if login_ep and login_ep in intf_by_id:
        auth_intfs.append(intf_by_id[login_ep])

    if auth_intfs:
        auth_scenario = _build_scenario_yaml(
            scenario_id="scenario_auth_setup",
            description=f"鉴权前置场景 — register/login ({len(auth_intfs)} 个接口)",
            priority="P0",
            tags=["P0", "auth-setup", "odg_topology"],
            interfaces=auth_intfs,
            registry=registry,
            odg=odg,
        )
        auth_scenario["on_failure"] = "abort"
        _demote_priority_without_db_asserts(auth_scenario)
        scenarios.append(auth_scenario)

    entities: dict[str, list[dict]] = {}
    seen_auth = {i["id"] for i in auth_intfs}
    for intf_id in topo:
        if intf_id not in interfaces_by_id:
            continue
        i = interfaces_by_id[intf_id]
        if i["id"] in seen_auth:
            continue
        entity = _extract_entity_name(i["full_path"])
        entities.setdefault(entity, []).append(i)

    for entity, intfs in entities.items():
        entity_clean = re.sub(r"[^a-zA-Z0-9_]", "_", entity)
        # 同一 entity 名可能由不同路径聚合而来，附加接口集合哈希避免文件互相覆盖
        import hashlib
        group_hash = hashlib.sha1(
            "|".join(sorted(i["id"] for i in intfs)).encode("utf-8")
        ).hexdigest()[:8]
        sc = _build_scenario_yaml(
            scenario_id=f"scenario_{entity_clean}_crud_{group_hash}",
            description=f"{entity} CRUD 主链路 ({len(intfs)} 个接口, 按 ODG 拓扑序)",
            priority="P0",
            tags=["P0", "main-flow", "entity", entity_clean, "odg_topology"],
            interfaces=intfs,
            registry=registry,
            odg=odg,
        )
        sc["on_failure"] = "continue"
        _demote_priority_without_db_asserts(sc)
        scenarios.append(sc)

    if not scenarios and auth_intfs:
        return []
    return scenarios


def generate_auto_business_chains(interfaces: list[dict], odg: dict,
                                  registry: dict) -> list[dict]:
    """按 ODG `resource_nodes`（DDL 证据）把同表 producer 编成多步骤业务链。

    与 `generate_odg_topology_scenario` 的区别：
      - 拓扑策略按 entity 分组（address_crud / pay_crud 各自独立）；
      - 本函数按「同一张 DB 表的写入者」聚合，把 下单→支付→退款→查单
        编进**同一场景**，用 param_flows 做跨步骤变量传递。

    证据纪律：只用 `evidence_kind=ddl` 的资源族；param_flows 里的
    heuristic 边仅用于变量绑定（`_inject_context_refs`），不用于声明
    业务语义。产出定位为「补充覆盖·自动业务链」，不冒充人工业务验收链。
    """
    intf_by_id = {i["id"]: i for i in interfaces}
    topo_index = {iid: idx for idx, iid in enumerate(odg.get("topological_order") or [])}
    scenarios: list[dict] = []

    for rn in (odg.get("resource_nodes") or []):
        if not isinstance(rn, dict) or str(rn.get("evidence_kind") or "") != "ddl":
            continue
        table = str(rn.get("table_name") or "")
        producers = sorted(set(rn.get("produced_by") or []))
        consumers = sorted(set(rn.get("consumed_by") or []))
        # 只保留在 target_interfaces 内的接口
        producers = [p for p in producers if p in intf_by_id]
        consumers = [c for c in consumers if c in intf_by_id]
        if len(producers) < 2:
            continue
        # 业务语义排序：拓扑序 + 生命周期阶段。
        # ODG 拓扑序对同表 producer 不保证业务先后（cancel 可能排在 pay 前），
        # 用路径后缀关键词做阶段加权（DDL 证据之上的语义增强，不引入新证据）。
        def _lifecycle_rank(iid: str) -> tuple[int, int]:
            intf = intf_by_id[iid]
            path = str(intf.get("full_path") or "").lower()
            method = str(intf.get("method") or "").upper()
            has_path_param = bool(re.search(r"\{[^}]+\}", path))
            if method == "GET":
                return (5, topo_index.get(iid, 10**6))  # 消费者（查单）置末
            if method == "POST" and not has_path_param:
                stage = 0          # 创建（POST /api/orders、POST /api/refunds）
            elif any(k in path for k in ("/pay", "/payment", "/confirm")):
                stage = 1          # 支付/确认
            elif any(k in path for k in ("/cancel", "/refund", "/revoke")):
                stage = 2          # 取消/退款（带动作后缀）
            elif method in ("PUT", "PATCH"):
                stage = 1          # 状态更新
            elif method == "DELETE":
                stage = 3
            else:
                stage = 4
            return (stage, topo_index.get(iid, 10**6))
        # 取 1 个 GET 详情消费者（若有）置于链尾，让 param_flows 的 →GET 边生效
        tail_gets = [c for c in consumers
                     if str(intf_by_id[c].get("method") or "").upper() == "GET"
                     and re.search(r"\{[^}]+\}", str(intf_by_id[c].get("full_path") or ""))]
        chain_ids = producers + (tail_gets[:1] if tail_gets else [])
        chain_ids.sort(key=_lifecycle_rank)
        # 复制接口并注入序号：同一 controller+method（如 ordercontroller_post 同时是
        # 下单/支付/取消）在原生成器里会产生重名 step，导致 context/depends_on 歧义。
        chain_intfs = []
        for seq, iid in enumerate(chain_ids, 1):
            clone = dict(intf_by_id[iid])
            clone["controller"] = f"{clone.get('controller', 'api')}_s{seq}"
            chain_intfs.append(clone)
        entity_clean = re.sub(r"[^a-zA-Z0-9_]", "_", table)
        sc = _build_scenario_yaml(
            scenario_id=f"scenario_auto_chain_{entity_clean}",
            description=(f"{table} 自动业务链（{len(chain_intfs)} 步，DDL 证据 producer）"
                         " — 补充覆盖，非人工业务验收"),
            priority="P1",
            tags=["auto_business_chain", "supplementary", "ddl_evidence", entity_clean],
            interfaces=chain_intfs,
            registry=registry,
            odg=odg,
        )
        sc["on_failure"] = "continue"
        sc["evidence_kind"] = "inference"
        sc["chain_source"] = {
            "resource_table": table,
            "evidence_kind": "ddl",
            "producers": producers,
            "tail_consumer": tail_gets[0] if tail_gets else "",
            "note": "producer/consumer 归属来自 ODG DDL 证据；跨步骤变量绑定来自 registry.param_flows（heuristic，仅绑定）",
        }
        # 证据缺口如实暴露：param_flows 没给「下单→支付/取消」等路径参数边时，
        # 步骤 path 保留 literal ${id}（默认 1），runner 能解析但不是本次链路真实产出。
        # 不编造 ctx 绑定，改在产物里显式标注，供人工确认/种子数据替换。
        gaps = []
        for st in sc.get("steps") or []:
            path = str(st.get("path") or "")
            bound = {str(c.get("request_param")) for c in (st.get("consumes_context") or [])}
            for var in _DB_ASSERT_VAR_RE.findall(path):
                if var not in bound:
                    gaps.append({
                        "step": str(st.get("name") or ""),
                        "param": var,
                        "reason": "param_flows 无上游产出边，保留 literal 默认值；非本次链路锚定证据",
                    })
        if gaps:
            sc["evidence_gaps"] = gaps
            sc["description"] = str(sc.get("description") or "") + f" · {len(gaps)} 处路径参数未绑定（见 evidence_gaps）"
        scenarios.append(sc)
    return scenarios


def _inject_context_refs(steps: list[dict], interfaces: list[dict], registry: dict) -> dict:
    """Producer-Consumer Context 注入：param_flows → step 变量引用。

    遍历 registry.param_flows，若 consumer step 在当前 scenario 的 steps 里，
    且 producer step 也在 steps 里（且 producer 顺序靠前），则把 consumer 的
    path/query/body 参数值替换为 ${producer_name.response_field} 引用。
    返回 {injected_count, bindings: [(consumer_step, param, ref_expr)]}。
    """
    param_flows = registry.get("param_flows", [])
    if not param_flows:
        return {"injected_count": 0, "bindings": []}

    intf_id_to_step = {}
    for idx, intf in enumerate(interfaces):
        intf_id_to_step[intf["id"]] = (idx, steps[idx])

    injected = 0
    bindings = []

    for pf in param_flows:
        producer_api = pf.get("from", {}).get("api", "")
        consumer_api = pf.get("to", {}).get("api", "")
        response_field = pf.get("from", {}).get("field", "")
        consumer_param = pf.get("to", {}).get("param", "")
        transform = pf.get("transform", "direct")

        if producer_api not in intf_id_to_step or consumer_api not in intf_id_to_step:
            continue
        p_idx, p_step = intf_id_to_step[producer_api]
        c_idx, c_step = intf_id_to_step[consumer_api]
        if p_idx >= c_idx:
            continue

        ref_expr = f"${{ctx:{producer_api}:{response_field}}}"
        if transform != "direct":
            ref_expr = f"${{ctx:{producer_api}:{response_field}|{transform}}}"

        replaced = _replace_param_in_step(c_step, consumer_param, ref_expr)
        if not replaced:
            # P0-7: analyzer 启发式生成的字段名（如 data.apiId）可能与实际响应不符，
            # 尝试用 <entity>Id 形式回退匹配 consumer 参数名。
            alt_field = _guess_response_field(consumer_param, response_field)
            if alt_field and alt_field != response_field:
                alt_ref = f"${{ctx:{producer_api}:{alt_field}}}"
                if transform != "direct":
                    alt_ref = f"${{ctx:{producer_api}:{alt_field}|{transform}}}"
                if _replace_param_in_step(c_step, consumer_param, alt_ref):
                    ref_expr = alt_ref
                    response_field = alt_field
                    replaced = True
        if replaced:
            injected += 1
            bindings.append((c_step["name"], consumer_param, ref_expr))
            p_step.setdefault("produces_context", []).append({
                "field": response_field, "for_step": c_step["name"],
                "for_param": consumer_param, "transform": transform,
            })
            c_step.setdefault("consumes_context", []).append({
                "ref": ref_expr, "from_producer": producer_api,
                "response_field": response_field, "request_param": consumer_param,
            })
        else:
            # P0-7: consumer 参数不在当前 step 中（如 GET 无 body），
            # 记录为未绑定依赖，供执行阶段跳过而非报"变量未解析"。
            c_step.setdefault("unbound_dependencies", []).append({
                "from_producer": producer_api,
                "response_field": response_field,
                "request_param": consumer_param,
            })

    return {"injected_count": injected, "bindings": bindings}


_DB_ASSERT_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _attach_db_assert_anchors(steps: list[dict]) -> dict:
    """把 db_asserts.where 里的 ${var} 锚定到本场景已声明的上游产出。

    只认 step 的 `consumes_context`：其 `ref` 形如 `${ctx:<producer>:<field>}`，
    是 `_inject_context_refs` 基于 ODG/param_flows 真实绑定注入的。解析出
    from_step / from_field 写进 anchor，runner 的 R2 fail-closed 即可查库验证；
    没有上游绑定的 where（如默认 literal "1"）保持原样，**不编造 anchor**。

    返回 {"anchored": n}，n 为本次补上的 anchor 数。
    """
    anchored = 0
    for step in steps or []:
        binds = step.get("consumes_context") or []
        if not binds:
            continue
        for da in step.get("db_asserts") or []:
            if not isinstance(da, dict) or da.get("anchor") or da.get("query"):
                continue
            where = str(da.get("where") or "")
            var = _DB_ASSERT_VAR_RE.search(where)
            if not var:
                continue
            var_name = var.group(1)
            match = None
            for b in binds:
                if not isinstance(b, dict):
                    continue
                # request_param 是 consumer 侧参数名（与 where 变量同源），
                # 也接受 ref 精确等于 ${var} 的兜底。
                if str(b.get("request_param") or "") == var_name or \
                        str(b.get("ref") or "") == var.group(0):
                    match = b
                    break
            if not match:
                continue
            ref = str(match.get("ref") or "")
            # 与 runner variable_pool._CTX_RE 同口径：producer_api 可含 ':' 与行号，
            # 贪婪匹配到最后一个 ':'，field 是末尾的字段路径（如 data.apiId）。
            ctx_m = re.match(r"^\$\{ctx:(.+):([A-Za-z_][\w.]*)(?:\|([^}]*))?\}", ref)
            if not ctx_m:
                continue
            from_step, from_field = ctx_m.group(1), ctx_m.group(2)
            column = where.split("=", 1)[0].strip() or "id"
            da["anchor"] = {
                "from_step": from_step,
                "from_field": from_field,
                "column": column,
            }
            anchored += 1
    return {"anchored": anchored}


def _infer_insert_pk_evidence(registry: dict) -> dict:
    """从 detector 既有证据推断「表 → 主键列」候选集，供 INSERT 断言补锚。

    证据门槛（缺一不可，全部来自 detector 真实证据，非臆造）：
      1) 至少有一个 UPDATE/DELETE 接口对该表有非 path_inference 的 DB trace，
         且其 path_params 给出主键列名（如 {id} → id）；
      2) 待补锚的创建型接口自身对该表有非 path_inference 的 INSERT trace；
      3) 该创建型接口的响应 DTO body_fields 里存在「同名主键字段」
         （json_name == 主键列，或 <entity>Id 归一到主键列）。

    返回 {table: {"columns": [col,...], "by_id": {接口id: 接口}}}；只做证据归集，
    不修改任何场景数据。证据不齐时调用方保持 fail closed。
    """
    interfaces = [i for i in (registry or {}).get("interfaces", []) if isinstance(i, dict)]
    table_columns: dict[str, set] = {}
    for intf in interfaces:
        for op in (intf.get("db", {}).get("tables_touched") or []):
            if not isinstance(op, dict) or op.get("via") == "path_inference":
                continue
            if str(op.get("operation", "")).upper() not in ("UPDATE", "DELETE"):
                continue
            tbl = str(op.get("table", ""))
            if not tbl:
                continue
            for pp in (intf.get("request", {}).get("path_params") or []):
                name = pp.get("name") if isinstance(pp, dict) else str(pp)
                if name:
                    table_columns.setdefault(tbl, set()).add(str(name))
    return {
        tbl: {"columns": sorted(cols), "by_id": {str(i.get("id", "")): i for i in interfaces}}
        for tbl, cols in table_columns.items()
    }


def _insert_pk_candidate_field(intf: dict, columns: set[str]) -> tuple[str, str]:
    """在响应 DTO 字段里找与主键列对应的字段，返回 (json_name, column)。

    只认 detector 已解析的 body_fields：精确同名优先；<entity>Id 归一到
    「id」列次之。找不到返回 ("", "")，调用方保持 fail closed。
    """
    fields = (intf.get("response") or {}).get("body_fields") or []
    lower_cols = {c.lower(): c for c in columns}
    for f in fields:
        if not isinstance(f, dict):
            continue
        jn = str(f.get("json_name") or f.get("name") or "")
        if not jn or f.get("ignored"):
            continue
        if jn in columns:
            return jn, jn
        low = jn.lower()
        if low.endswith("id") and low[:-2] in lower_cols:
            return jn, lower_cols[low[:-2]]
    return "", ""


def _attach_insert_db_assert_evidence(steps: list[dict], registry: dict) -> dict:
    """为 INSERT 型 db_assert（where:null）补「本次链路自锚」证据。

    创建型接口执行后，响应 DTO 里的主键字段（如 $.data.id）被 extract 注入
    变量池；把该变量作为 db_assert 的 anchor.from_field，runner 的 R2 即可
    用本次真实创建出的 id 查库验证 exists，而不是扫全表或拿历史残留。

    **只有证据齐备才补**：接口自身有 INSERT trace + 同表有 UPDATE/DELETE 的
    主键 path_param + 响应 DTO 有对应字段。证据不齐保持原样（fail closed）。
    变量名带表名前缀避免与 path param 的 `id` 撞名。
    """
    if not steps or not registry:
        return {"anchored": 0, "skipped": 0}
    evidence = _infer_insert_pk_evidence(registry)
    if not evidence:
        return {"anchored": 0, "skipped": 0}
    data_field = str((registry.get("response_format") or {}).get("data_field") or "data")
    anchored = 0
    skipped = 0
    for step in steps:
        intf_id = str(step.get("_api_id") or "")
        extracts = step.get("extract") or []
        for da in step.get("db_asserts") or []:
            if not isinstance(da, dict) or da.get("anchor") or da.get("query"):
                continue
            if str(da.get("operator")) != "exists" or da.get("where") not in (None, ""):
                continue
            table = str(da.get("table") or "")
            ev = evidence.get(table)
            if not ev:
                skipped += 1
                continue
            intf = ev["by_id"].get(intf_id)
            if not intf:
                skipped += 1
                continue
            # 证据1：本接口对该表有真实 INSERT trace（非路径臆测）
            has_insert = any(
                isinstance(o, dict) and str(o.get("table")) == table
                and str(o.get("operation", "")).upper() == "INSERT"
                and o.get("via") != "path_inference"
                for o in (intf.get("db", {}).get("tables_touched") or [])
            )
            if not has_insert:
                skipped += 1
                continue
            # 证据2+3：响应 DTO 字段命中同表主键列
            json_name, column = _insert_pk_candidate_field(intf, set(ev["columns"]))
            if not json_name:
                skipped += 1
                continue
            var = re.sub(r"[^A-Za-z0-9_]", "_", f"created_{table}_{column}")
            # 变量名去重：同名已存在（多表同列或重复注入）时不再追加
            if any(isinstance(e, dict) and str(e.get("name")) == var for e in extracts):
                skipped += 1
                continue
            extracts.append({
                "name": var,
                "source": "body",
                "jsonpath": f"$.{data_field}.{json_name}",
                "required": False,
                "description": f"证据驱动：{table} 创建响应主键 {json_name}，用于 DB 断言自锚",
            })
            step["extract"] = extracts
            da["anchor"] = {
                "from_field": var,
                "column": column,
                "anchor_kind": "self_response_pk",
                "evidence": f"INSERT trace + sibling UPDATE/DELETE path_param + response.body_fields.{json_name}",
            }
            da["where"] = f"{column} = ${{{var}}}"
            anchored += 1
    return {"anchored": anchored, "skipped": skipped}


def _guess_response_field(consumer_param: str, response_field: str) -> str:
    """P0-7: 根据 consumer 参数名推断更可能的响应字段（如 addressId → data.id）。"""
    if not consumer_param:
        return ""
    prefix = response_field.rsplit(".", 1)[0] if "." in response_field else "data"
    cp = consumer_param.lower()
    if cp.endswith("id") and cp != "id":
        return f"{prefix}.id"
    return ""


_CTX_TOKEN_RE = re.compile(r"\$\{ctx:[^}]*\}")


def _replace_param_in_step(step: dict, param_name: str, ref_expr: str) -> bool:
    replaced = False
    path = step.get("path", "")
    dollar_placeholder = "${" + param_name + "}"
    bare_placeholder = "{" + param_name + "}"
    if dollar_placeholder in path:
        step["path"] = path.replace(dollar_placeholder, ref_expr)
        replaced = True
    elif bare_placeholder in path:
        # 保护已注入的 ${ctx:...} 引用：其 producer_api 可能含 {id} 等路径参数，
        # 直接按 {id} 替换会把它二次替换成嵌套 ctx（非法引用，runner 解析失败）。
        ctx_tokens: list[str] = []

        def _stash(m: re.Match) -> str:
            ctx_tokens.append(m.group(0))
            return f"__CTXTOK{len(ctx_tokens) - 1}__"

        guarded = _CTX_TOKEN_RE.sub(_stash, path)
        if bare_placeholder in guarded:
            guarded = guarded.replace(bare_placeholder, ref_expr)
            for idx, tok in enumerate(ctx_tokens):
                guarded = guarded.replace(f"__CTXTOK{idx}__", tok)
            step["path"] = guarded
            replaced = True

    for section in ("query", "body"):
        req = step.get("request", {})
        container = req.get(section, {})
        if isinstance(container, dict) and param_name in container:
            container[param_name] = ref_expr
            replaced = True
    return replaced


def _build_extra_role_configs(auth_flow: dict, interfaces: list[dict], roles: list[dict],
                              role_to_auth_ref: dict[str, str], login_method: str,
                              login_path: str, token_jsonpath: str, default_auth_ref: str,
                              seed_users: list[dict]) -> tuple[list[dict], dict[str, str]]:
    """P4-z: 为接口声明的额外角色（如 /api/admin/** 需 ADMIN）构建登录配置。

    优先用 detector 从 bootstrap/seed 类提取的固定凭证（DataInitializer 预置账号），
    否则回退到默认角色（避免生成无法登录的角色）。角色名统一小写作为 auth_ref。
    返回 (roles, role_to_auth_ref)。
    """
    for intf in interfaces:
        for rr in intf.get("roles") or []:
            role_key = str(rr).lower()
            if role_key in role_to_auth_ref or role_key == "default":
                continue
            seed = next((s for s in seed_users
                         if str(s.get("role", "")).upper() == str(rr).upper()), None)
            if seed:
                roles.append({
                    "name": role_key,
                    "auth": {
                        "strategy": "auto_login",
                        "login_method": auth_flow.get("login_method") or login_method,
                        "login_path": auth_flow.get("login_path") or login_path,
                        "login_body": {"username": seed["username"], "password": seed["password"]},
                        "token_extract": {"strategy": "jsonpath", "jsonpath": token_jsonpath},
                        "credentials": {"username": seed["username"], "password": seed["password"]},
                        "token_header": auth_flow.get("token_header") or "Authorization",
                        "token_prefix": auth_flow.get("token_prefix", ""),
                        "register_path": "",
                    },
                })
                role_to_auth_ref[role_key] = f"auto_token_{role_key}"
            else:
                # 无固定凭证：回退到默认角色（用同一 auto_token），避免生成无法登录的角色
                role_to_auth_ref[role_key] = default_auth_ref
    return roles, role_to_auth_ref


def _build_scenario_yaml(scenario_id: str, description: str, priority: str,
                          tags: list[str], interfaces: list[dict],
                          registry: dict, odg: dict,
                          resource_prep: bool = True,
                          skip_auth: bool = False) -> dict:
    # functional_binding：actor=unauthenticated 时不注入 token/登录/注册前置，
    # 按匿名请求编排（校验服务端确实拒绝匿名访问）。
    auth_flow = {} if skip_auth else registry.get("auth_flow", {})
    auth_intfs = [i for i in interfaces if not i.get("auth_required")]
    has_auth = (not skip_auth) and bool(auth_flow.get("login_endpoint") or auth_intfs)
    # 前置注册步骤（无验证码的 register 接口）；存在时 codegen 不再重复注册
    prep_steps = [] if skip_auth else _build_prep_steps(auth_flow, interfaces, registry)

    # P1-2: 凭证不再用 literal "test-user-{uuid}"（引擎不会替换），改为变量引用
    variables = [
        {"name": "run_uuid", "value": "", "strategy": "uuid"},
        {"name": "test_username", "value": "test_${rand8}", "strategy": "literal"},
        {"name": "test_password", "value": "Test@1234", "strategy": "literal"},
    ]
    auth_token_name = ""
    if has_auth and auth_flow.get("login_endpoint"):
        auth_token_name = "auto_token"
        variables.append({"name": auth_token_name, "value": "", "strategy": "literal"})

    for intf in interfaces:
        path_params = intf["request"].get("path_params", [])
        for pp in path_params:
            pname = pp.get("name", "") if isinstance(pp, dict) else pp
            if pname and not any(v["name"] == pname for v in variables):
                variables.append({"name": pname, "value": "1", "strategy": "literal"})

    roles = []
    # P4-z: 接口所需的额外角色（如 /api/admin/** 需 ADMIN）→ 构建对应角色的登录配置。
    # 优先用 detector 从 bootstrap/seed 类提取的固定凭证（DataInitializer 预置账号），
    # 否则回退到注册默认账号。角色名统一小写作为 auth_ref。
    role_to_auth_ref: dict[str, str] = {}
    seed_users = auth_flow.get("seed_users") or []
    if has_auth:
        # P1-1: 继承 registry.auth_flow，显式写入 login_path / method / token 位置
        login_method, login_path = _split_endpoint(auth_flow.get("login_endpoint", ""))
        token_jsonpath = "$." + (auth_flow.get("token_in_response") or "data.token")
        register_ep = ""
        if (not prep_steps and auth_flow.get("register_endpoint")
                and not auth_flow.get("register_requires_captcha", True)):
            register_ep = _split_endpoint(auth_flow["register_endpoint"])[1]
        roles.append({
            "name": "default",
            "auth": {
                "strategy": "auto_login",
                "login_method": auth_flow.get("login_method") or login_method,
                "login_path": auth_flow.get("login_path") or login_path,
                "login_body": {"username": "${test_username}", "password": "${test_password}"},
                "token_extract": {"strategy": "jsonpath", "jsonpath": token_jsonpath},
                "credentials": {"username": "${test_username}", "password": "${test_password}"},
                "token_header": auth_flow.get("token_header") or "Authorization",
                "token_prefix": auth_flow.get("token_prefix", ""),
                "register_path": register_ep,
            },
        })
        role_to_auth_ref["default"] = auth_token_name or "auto_token"

        # P4-z: 为接口声明的每个额外角色构建登录配置。
        # 资源前置创建接口（如 POST /api/admin/products 需 ADMIN）的角色也要注册，
        # 否则前置步骤用默认 USER token 调 ADMIN 接口 → 403 假失败。
        role_interfaces = list(interfaces)
        if interfaces:
            role_interfaces += _find_resource_producers(registry, interfaces[-1])
        roles, role_to_auth_ref = _build_extra_role_configs(
            auth_flow, role_interfaces, roles, role_to_auth_ref, login_method, login_path,
            token_jsonpath, auth_token_name or "auto_token", seed_users,
        )

    steps = []
    # D6：外键字段收口到 B 档真实数据时，fixture 在场景级统一声明
    scenario_fixtures: list[dict] = []
    for idx, intf in enumerate(interfaces):
        # P0-1: logout/refresh 等端点虽被 security permitAll，但实际需要 token
        if any(p in intf.get("full_path", "").lower() for p in _AUTH_FORCE_PATHS):
            intf["auth_required"] = True
        step = _build_step(intf, auth_token_name, registry, idx, role_to_auth_ref,
                           fixtures_out=scenario_fixtures)
        steps.append(step)

    ctx_result = _inject_context_refs(steps, interfaces, registry)
    if ctx_result["injected_count"] > 0:
        variables.append({"name": "_global_context", "value": {}, "strategy": "context"})

    # P1-2: prep 注册步骤在 roles 构建前已生成，直接前置
    if prep_steps:
        steps = prep_steps + steps
    # P0-3: 资源归属类参数（xxxId 等）需由真实创建步骤产出
    # flow 模式由 flow_inference 精确绑定，禁用启发式资源前置，避免同一接口重复插入
    if resource_prep:
        steps = _inject_resource_prep(interfaces[-1], steps, registry, role_to_auth_ref)
        # 多接口场景：标记已真实产出的路径参数，避免误放宽业务拒绝码断言
        _mark_produced_path_params(interfaces, steps)

    # Z2/R2：把 db_asserts.where 里的 ${var} 锚定到已注入的上游产出。
    # 必须在 context_refs + resource_prep 之后调用，才能看到完整绑定；
    # 无上游产出的 literal where 保持 fail closed，不伪造 anchor。
    _attach_db_assert_anchors(steps)
    # 创建型 INSERT 断言自锚：响应 DTO 主键 → extract → db_assert.anchor。
    # 证据不齐（无 INSERT trace / 无同表主键 path_param / 无响应字段）保持
    # where:null，runner R2 继续 fail closed，不编造锚点。
    _attach_insert_db_assert_evidence(steps, registry)

    # P1-3: 只在能定位主键/唯一键时生成带 WHERE 的清理语句
    db_cleanup_before = _build_db_cleanup(interfaces, registry)
    db_cleanup_after = list(db_cleanup_before)

    result = {
        "scenario_id": scenario_id,
        "description": description,
        "priority": priority,
        "tags": tags,
        "roles": roles,
        "variables": variables,
        "on_failure": "abort",
        "setup": {"db_cleanup_before": db_cleanup_before},
        "teardown": {"db_cleanup_after": db_cleanup_after},
        "steps": steps,
    }
    # D6：外键字段的真实数据 fixture（B 档，只读 SELECT）
    if scenario_fixtures:
        result["fixtures"] = scenario_fixtures
    # P2-1: 自愈机制默认启用 —— 主链路场景注入场景级 self_heal 块，
    # 使瞬态故障（408/409/429/5xx）自动重试，避免被误判为接口缺陷。
    # 负向/回归场景（由 neg_modeler 生成）不注入：其失败是「服务端未按预期
    # 拒绝非法输入」，属真实缺陷，重试会掩盖 N 系列断言的正确性。
    if any(s.get("evidence_kind") == "fact" for s in steps):
        result["self_heal"] = {
            "max_retries": 2,
            "retry_interval_ms": 500,
            "backoff_factor": 2.0,
            "retry_status_codes": [408, 409, 429, 500, 502, 503, 504],
            "retry_on_assertion": False,
            "on_failure_actions": ["refresh_auth", "wait_for_upstream"],
        }
    if ctx_result["injected_count"] > 0:
        result["context_bindings"] = [
            {"consumer_step": c, "param": p, "ref": r}
            for c, p, r in ctx_result["bindings"]
        ]
        result["description"] += f" · {ctx_result['injected_count']} 处 context 注入"
    return result


def _has_path_param(intf: dict) -> bool:
    """接口路径是否含路径变量（{id} 等），用于判断资源归属类业务码是否合法。"""
    return bool(re.search(r"\{[^}]+\}", intf.get("full_path", "")))


def _path_param_has_producer(intf: dict, registry: dict | None = None) -> bool:
    """路径变量是否由前置步骤真实产出（ctx 引用），而非模型臆造的固定值。

    只有"臆造 id"才需要放宽业务拒绝码；真实产出的 id 若仍被拒绝，
    说明接口本身有问题，应保持严格断言。
    """
    produced = {v.get("name") for v in intf.get("_path_param_vars") or []
                if v.get("strategy") == "ctx"}
    if not produced:
        return False
    for pp in (intf.get("request") or {}).get("path_params") or []:
        name = pp.get("name", "") if isinstance(pp, dict) else str(pp)
        if name and name in produced:
            return True
    return False


# A3：用 registry 的隐式约束修正断言（如逻辑删除表）。默认与 CLI --implicit-rules
# 保持一致（开启）；作为库被导入时也走同一默认值，避免两条入口口径不同。
# 继承 --no-implicit-rules 可关闭，恢复历史断言口径。
_IMPLICIT_RULES = True


def _soft_delete_column(table: str, registry: dict | None) -> str:
    """逻辑删除表返回软删除列名；未开启开关或未探测到时返回空串。"""
    if not _IMPLICIT_RULES or not table:
        return ""
    tables = ((registry or {}).get("implicit_constraints") or {}).get("tables") or {}
    info = tables.get(table) or {}
    return str(info.get("soft_delete_column") or "")


def _delete_db_assert(table: str, where_clause: Any, confidence: float,
                      registry: dict | None) -> dict:
    """删除后的 DB 终态断言：物理删除=行消失；逻辑删除=行仍在、标记置位。"""
    soft = _soft_delete_column(table, registry)
    if soft:
        # 逻辑删除项目里断言 not_exists 必然假失败；改为"行仍在"并把标记值列交人工确认
        return {
            "table": table, "operator": "exists", "where": where_clause,
            "confidence": confidence, "soft_delete_column": soft, "need_review": True,
            "description": f"验证 {table} 记录仍存在（逻辑删除列 {soft} 已置位；删除标记值待确认）",
        }
    return {
        "table": table, "operator": "not_exists", "where": where_clause,
        "confidence": confidence,
        "description": f"验证 {table} 表记录已删除",
    }


def _build_step(intf: dict, auth_token_name: str, registry: dict, idx: int,
                role_to_auth_ref: dict[str, str] | None = None,
                fixtures_out: list[dict] | None = None) -> dict:
    step_name = _sanitize_id(intf.get("controller", "api").lower() + "_" + intf.get("method", "get").lower())
    step = {
        "name": step_name,
        "method": intf["method"],
        "path": intf["full_path"],
        "description": f"{intf['controller']} - {intf['method']} {intf['full_path']}",
        "_api_id": intf.get("id", f"{intf['method']} {intf['full_path']}"),
        # P1-1: 正向主链路步骤为已证实的调用事实（Evidence Contract 四色：fact）。
        # 显式写出，供 schema steps.items.required 强制契约。
        "evidence_kind": "fact",
    }

    path_params = intf["request"].get("path_params", [])
    query_params = intf["request"].get("query_params", [])
    file_params = intf["request"].get("file_params", []) or []
    body_type = intf["request"].get("body_type", "")

    has_path_vars = any(isinstance(pp, dict) and pp.get("name") for pp in path_params)
    # 路径模板中的变量即使未被 detector 识别为 path_params，也要转成 ${var} 以便变量池替换
    template_vars = re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\}", intf["full_path"])
    if has_path_vars or template_vars:
        new_path = intf["full_path"]
        for pname in template_vars:
            new_path = re.sub(r"\{" + re.escape(pname) + r"(?::[^}]*)?\}", "${" + pname + "}", new_path)
        step["path"] = new_path

    req = {"headers": {"Content-Type": "application/json"}}
    _fk_unresolved: list[dict] = []
    _precheck_out: list[dict] = []
    if query_params:
        query = {}
        for qp in query_params:
            qname = qp.get("name", "") if isinstance(qp, dict) else qp
            qtype = qp.get("type", "string") if isinstance(qp, dict) else "string"
            qrequired = bool(qp.get("required", False)) if isinstance(qp, dict) else False
            # 可选 query 参数交给服务端默认值：给 status/page/businessFail 这类可选业务
            # 参数塞占位值（test/True）会触发 40001 业务校验或切到故障分支，属于
            # 测试构造副作用（410 起多起假失败均源于此）。
            if not qrequired:
                continue
            # D6/D8：query 里的外键同样不得静默填类型默认值
            if _DATA_CONTRACT and re.search(r"[Ii]d$", qname):
                _qfk = _DB_FK_MAP.get(_to_snake(qname)) if fixtures_out is not None else None
                if _qfk:
                    query[qname] = "${" + qname + "}"
                    fixtures_out.append({
                        "name": qname, "tier": "B", "source": "db", "required": True,
                        "query": (f"SELECT {_sanitize_sql_ident(_qfk.get('ref_column'))} AS val "
                                  f"FROM {_sanitize_sql_ident(_qfk.get('ref_table'))} LIMIT 1"),
                        "column": "val",
                    })
                    _precheck_out.append({
                        "kind": "fk_exists", "field": qname,
                        "table": _qfk.get("ref_table"), "column": _qfk.get("ref_column"),
                    })
                elif _FK_NEEDS_INPUT and fixtures_out is not None:
                    _key = _fk_input_key(intf, qname)
                    query[qname] = "${user_input:" + _key + "}"
                    _fk_unresolved.append({
                        "field": qname, "input_key": _key, "location": "query",
                        "reason": "外键字段无可信来源（未配 --flow-db 或未探测到映射）",
                    })
                else:
                    query[qname] = _scalar_param_value(qtype)
                continue
            query[qname] = _scalar_param_value(qtype)
        req["query"] = query

    # GET/HEAD/DELETE 不带 body；只有写方法且检测到 body 参数才生成
    if intf["method"].upper() in ("POST", "PUT", "PATCH") and body_type and body_type not in ("void", "Void", ""):
        _prov: list[dict] = []
        _consistency: list[dict] = []
        req["body"] = _build_default_body(intf, registry, _prov, fixtures_out, _precheck_out,
                                          _consistency, _fk_unresolved)
        # D3：值来源留痕（字段 → 来源/是否为猜测值）
        if _prov:
            step["data_provenance"] = _prov
        # D5：业务一致性候选（断言引擎暂不支持算术，先随场景留痕待人工确认）
        if _consistency:
            step["consistency_candidates"] = _consistency
    # P1-3: multipart/form-data 文件上传（@RequestParam MultipartFile）。
    # file_params 表示该接口接收文件，必须发送文件 part 才能命中业务逻辑，
    # 否则服务端因缺文件参数而拒绝（主链路假失败）。runner 依据 body 中的
    # "file" 键转换为 multipart 上传。
    if intf["method"].upper() in ("POST", "PUT", "PATCH") and file_params:
        mp_body = {}
        for fp in file_params:
            fname = fp.get("name", "") if isinstance(fp, dict) else str(fp)
            if not fname:
                continue
            mp_body[fname] = "test.txt"
        if mp_body:
            req["body"] = mp_body

    # 请求契约（consumes）与特殊协议：按 consumes 设定 Content-Type 与 body 形态，
    # 避免对 consumes 限定接口发 JSON 触发 415/500，或给文本接口发 JSON 对象。
    consumes = [str(c).lower() for c in (intf["request"].get("consumes") or [])]
    path_lower = str(intf.get("full_path") or "").lower()
    if intf["method"].upper() in ("POST", "PUT", "PATCH"):
        if path_lower.endswith("/jsonrpc"):
            req["body"] = {"jsonrpc": "2.0", "id": 1, "method": "echo", "params": []}
            req["headers"]["Content-Type"] = "application/json"
        elif path_lower.endswith("/xmlrpc") or path_lower.endswith("/text/xml"):
            req["body"] = (
                '<?xml version="1.0"?><methodCall><methodName>echo</methodName>'
                '<params><param><value><string>test</string></value></param></params></methodCall>')
            req["headers"]["Content-Type"] = "application/xml"
        elif any("multipart/form-data" in c for c in consumes):
            req["headers"]["Content-Type"] = "multipart/form-data"
            if not isinstance(req.get("body"), dict):
                req["body"] = {}
        elif any("application/x-www-form-urlencoded" in c for c in consumes):
            req["headers"]["Content-Type"] = "application/x-www-form-urlencoded"
            req["body"] = dict(req.get("query") or {})
        elif any(c in ("application/xml", "text/xml") for c in consumes):
            req["headers"]["Content-Type"] = "application/xml"
            if not isinstance(req.get("body"), (str, bytes)):
                req["body"] = _dict_to_xml_text(req.get("body"))
        elif any(c == "text/plain" for c in consumes):
            req["headers"]["Content-Type"] = "text/plain"
            if isinstance(req.get("body"), dict) or req.get("body") is None:
                req["body"] = "test payload"

    # D8：发请求前的数据自检（唯一键是否已存在 / 外键是否可解析，body + query 合并记账）
    if _precheck_out:
        step["data_precheck"] = _precheck_out
    # D6/D8：外键无证据可解析 → 交 needs_input 门控（runner 默认拒绝发送该步）
    if _fk_unresolved:
        step["needs_input"] = True
        step["input_key"] = _fk_unresolved[0]["input_key"]
        step["unresolved_inputs"] = _fk_unresolved

    step["request"] = req

    if intf.get("auth_required") and auth_token_name:
        # P4-z: 若接口声明了额外角色（如 ADMIN），用对应角色的登录凭证（auto_token_<role>），
        # 否则用默认 auto_token。避免用 USER 凭证去调 ADMIN 接口导致 403 假失败。
        step["auth_ref"] = auth_token_name
        if role_to_auth_ref:
            role_ref = None
            for rr in intf.get("roles") or []:
                rk = str(rr).lower()
                if rk in role_to_auth_ref and role_to_auth_ref[rk] != auth_token_name:
                    role_ref = role_to_auth_ref[rk]
                    break
            if role_ref:
                step["auth_ref"] = role_ref

    assertions = {"status_code": _default_status(intf, registry)}

    # 动态使用项目的响应格式字段（从 registry.response_format 推断）
    resp_fmt = registry.get("response_format", {}) or {}
    code_field = resp_fmt.get("code_field") or "code"
    message_field = resp_fmt.get("message_field") or "message"
    data_field = resp_fmt.get("data_field") or "data"
    detected = resp_fmt.get("detected", False)
    wrapper = resp_fmt.get("wrapper_class", "")
    success_value = _success_value(registry)

    jsonpath_list = []
    # P0-3: 文件下载等端点返回 ResponseEntity<Resource>（二进制流），
    # 不存在 JSON 包装字段，不能断言 $.code / $.message
    resp_type = (intf.get("response") or {}).get("primary_type", "")
    is_binary_response = "Resource" in resp_type or "byte[]" in resp_type or "InputStream" in resp_type
    # detected=false（直接返回对象）时不存在统一包装字段，不能断言 $.code / $.message
    # 只有响应是统一包装类型（如 Result<...>）才有 $.code/$.msg；String/XML/text/Map
    # 等非包装响应（含 JSON-RPC 原始报文）不能套 JSONPath code 断言，否则必假失败。
    _is_wrapped_response = (not resp_type) or (bool(wrapper) and wrapper in resp_type)
    if detected and not is_binary_response and _is_wrapped_response:
        jsonpath_list.append({
            "path": f"$.{code_field}", "operator": "exists",
            "message": f"响应应包含 {code_field} 字段（检测到 {wrapper or '通用'} 响应格式）",
        })
        # 成功码断言：只在能从源码提取到真实成功码时生成（禁止 0 兜底）
        if code_field and success_value is not None:
            # 正向场景只断言"业务成功"：把业务错误码纳入白名单会让真实缺陷
            # （如状态非法、库存不足）被误判为通过。
            # 例外：路径参数由模型臆造（无真实产出），服务端返回"资源不存在/越权"
            # 等业务拒绝码属于前置数据缺失，不是接口缺陷。
            # 白名单来自 detector 从源码提取的 error_codes，不硬编码项目错误码。
            # 权限类拒绝码（名称含 FORBIDDEN/DENIED/UNAUTHORIZED/PERMISSION）单独
            # 提取：测试账号角色固定，管理端接口返回"无权限"是环境限制而非缺陷。
            rf = registry.get("response_format") or {}
            error_codes = [c for c in rf.get("error_codes") or [] if isinstance(c, int)]
            permission_codes = [
                c for c in rf.get("permission_error_codes") or [] if isinstance(c, int)]
            if _has_path_param(intf) and not _path_param_has_producer(intf, registry):
                allowed = [success_value] + error_codes
                jsonpath_list.append({
                    "path": f"$.{code_field}", "operator": "in",
                    "expected": allowed,
                    "message": f"$.{code_field} 应为成功({success_value})或合法业务拒绝码 {allowed[1:]}",
                })
            elif (_has_path_param(intf) and permission_codes
                  and not _path_param_has_producer(intf, registry)):
                # P4-y: 权限拒绝码放宽必须同时满足"存在路径变量"且"路径变量为臆造值"。
                # 只有 GET/PUT/DELETE /xxx/{id} 这类用臆造 id 的请求，才可能因越权/资源
                # 不存在返回 403；无路径变量的 POST（如 /api/admin/products）携带合法 token
                # 若仍返回 403，说明测试账号角色不匹配，属于环境/账号配置问题而非接口缺陷，
                # 但绝不能据此把生产者标记为通过 —— 那会掩盖后续依赖链断裂。
                allowed = [success_value] + permission_codes
                jsonpath_list.append({
                    "path": f"$.{code_field}", "operator": "in",
                    "expected": allowed,
                    "message": f"$.{code_field} 应为成功({success_value})或权限拒绝码 {permission_codes}",
                })
            else:
                jsonpath_list.append({
                    "path": f"$.{code_field}", "operator": "eq",
                    "expected": success_value,
                    "message": f"$.{code_field} 应为成功码 {success_value}",
                })
        # 可选：message 字段存在性
        if message_field:
            jsonpath_list.append({
                "path": f"$.{message_field}", "operator": "exists",
                "message": f"响应应包含 {message_field} 字段"
            })
    # ── 阶段4（4.3）：RBCTest OC 确认约束 → jsonpath 断言 ──
    # 仅注入 confirmed 约束（Confirmation 阶段已过滤虚假约束），避免断言落空。
    resp_constraints = ((intf.get("response") or {}).get("constraints") or {})
    confirmed_constraints = resp_constraints.get("confirmed", []) or []
    for c in confirmed_constraints:
        fld = c.get("field", "")
        if not fld:
            continue
        base_path = f"$.{data_field}.{fld}" if (data_field and data_field != code_field) else f"$.{fld}"
        for cst in c.get("constraints", []):
            if not cst.get("confirmed"):
                continue
            kind = cst.get("kind", "")
            params = cst.get("params", {}) or {}
            msg = f"响应字段 {base_path} 应满足约束 {kind}"
            if kind in ("not_null", "not_blank", "not_empty"):
                jsonpath_list.append({"path": base_path, "operator": "exists", "message": msg})
            elif kind in ("email",):
                jsonpath_list.append({"path": base_path, "operator": "regex",
                                      "expected": r"^[^@\s]+@[^@\s]+\.[^@\s]+$", "message": msg})
            elif kind in ("pattern",) and params.get("regexp"):
                jsonpath_list.append({"path": base_path, "operator": "regex",
                                      "expected": params["regexp"], "message": msg})
            elif kind in ("size", "length"):
                if params.get("max") is not None:
                    jsonpath_list.append({"path": base_path, "operator": "len_le",
                                          "expected": int(params["max"]), "message": msg})
                if params.get("min") is not None:
                    jsonpath_list.append({"path": base_path, "operator": "len_ge",
                                          "expected": int(params["min"]), "message": msg})
            elif kind in ("min", "decimal_min"):
                if params:
                    v = next(iter(params.values()))
                    try:
                        jsonpath_list.append({"path": base_path, "operator": "ge",
                                              "expected": float(v), "message": msg})
                    except (TypeError, ValueError):
                        pass
            elif kind in ("max", "decimal_max"):
                if params:
                    v = next(iter(params.values()))
                    try:
                        jsonpath_list.append({"path": base_path, "operator": "le",
                                              "expected": float(v), "message": msg})
                    except (TypeError, ValueError):
                        pass
            elif kind in ("positive", "positive_or_zero", "negative", "negative_or_zero"):
                op = "gt" if kind in ("positive",) else ("ge" if kind == "positive_or_zero" else ("lt" if kind == "negative" else "le"))
                jsonpath_list.append({"path": base_path, "operator": op, "expected": 0, "message": msg})
    if jsonpath_list:
        assertions["jsonpath"] = jsonpath_list
    step["assertions"] = assertions

    db_ops = intf.get("db", {}).get("tables_touched", [])
    if db_ops:
        db_asserts = []
        for op_info in db_ops:
            if isinstance(op_info, str):
                op_info = {"table": op_info, "operation": _method_to_db_op(intf["method"])}
            # path_inference 级表名是幻影表（如 /clearCacheKey → clearcachekeys），
            # 只进 clarifications，不生成 DB 断言
            if op_info.get("via") == "path_inference":
                continue
            tbl = op_info.get("table", "")
            op = op_info.get("operation", _method_to_db_op(intf["method"]))
            via = op_info.get("via", "")
            confidence = 0.90 if via == "sql" else 0.60

            where_clause = None
            path_params = intf["request"].get("path_params", [])
            if path_params and op in ("UPDATE", "DELETE"):
                first_pk = path_params[0]
                pk_name = first_pk.get("name", "id") if isinstance(first_pk, dict) else str(first_pk)
                where_clause = f"{_sql_column(pk_name)} = ${{{pk_name}}}"

            if op == "INSERT":
                db_asserts.append({
                    "table": tbl, "operator": "exists",
                    "where": where_clause,
                    "confidence": confidence,
                    "description": f"验证 {tbl} 表已插入记录",
                })
            elif op == "UPDATE":
                db_asserts.append({
                    "table": tbl, "operator": "exists",
                    "where": where_clause,
                    "confidence": confidence,
                    "description": f"验证 {tbl} 表记录已更新",
                })
            elif op == "DELETE":
                db_asserts.append(
                    _delete_db_assert(tbl, where_clause, confidence, registry))
        if db_asserts:
            step["db_asserts"] = db_asserts

    if intf.get("async"):
        step["retry"] = {
            "poll_until": {"field": "$.data.status", "expected": "completed"},
            "max_attempts": 10,
            "interval_ms": 2000,
        }

    return step


def _default_val_for_type(t: str) -> Any:
    t = t.lower()
    if t in ("integer", "number", "int", "long"):
        return 1
    if t in ("boolean", "bool"):
        return True
    if t in ("array", "list"):
        return []
    if t in ("object", "map"):
        return {}
    return ""


def _scalar_param_value(t: str) -> Any:
    """query/path 参数值：必须可序列化为非空标量（或单值列表），禁止 {} / [] / 空串。

    query 参数传 `{}`/`[]`/`""` 会让服务端参数绑定/类型转换失败（Spring 兜底 500），
    或触发必填/长度校验（40001），把测试构造问题误报成被测服务缺陷。
    """
    tl = (t or "").lower()
    if tl in ("integer", "int", "long", "number", "float", "double", "bigdecimal",
              "bigint", "short", "byte"):
        return 1
    if tl in ("boolean", "bool"):
        return False
    if tl in ("array", "list"):
        return ["test"]
    return "test"


_MAP_KEY_NUMERIC_RE = re.compile(
    r"(?:amount|price|total|fee|cost|balance|money|paymentamount|version|page|size|limit|"
    r"count|num|quantity|qty|age|stock|offset|delayms|timeoutms|durationms|timeout|"
    r"seconds|millis)$", re.I)
_MAP_KEY_ARRAY_NAMES = ("items", "list", "events", "orders", "records", "rows", "tags", "ids", "users")
_MAP_KEY_OBJECT_NAMES = ("customer", "address", "payment", "metadata", "config", "payload",
                         "extra", "params", "filter", "data", "options")
# 已知语义键的合法默认值：服务端常直接做枚举校验/日期解析（未知渠道抛
# IllegalArgumentException、List.of(...).contains(null) 抛 NPE 并被兜底成 500），
# 占位串会被判成服务端未处理异常，这里给业务上可用的合法值。
_MAP_KEY_SCALAR_TEMPLATES = {
    "channel": "ALIPAY",
    "currency": "CNY",
    "occurredat": "2026-12-21T10:00:00+08:00",
}
# 嵌套对象/数组的最小合法模板：服务端对嵌套字段做深层校验
# （如 customer.name/phone/address{province,city,zip}、items[].sku/quantity/unitPrice），
# 空对象/空数组会让嵌套字段为 null 触发 NPE 或业务拒绝。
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


def _map_body_placeholder(name: str) -> Any:
    """Map<String,Object> 请求体键的占位值：按字段名给对应 JSON 类型。

    服务端对 Map body 里的字段常做强转（(Number) req.get("version")、(List) items、
    (Map) customer）；统一给字符串会 ClassCastException 兜底 500。这里按
    「名字语义 → 基本 JSON 类型 / 合法模板」推断，避免占位值本身触发服务端异常。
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


def _dict_to_xml_text(body: Any) -> str:
    """把占位 dict 转成合法 XML 文本（值做 XML 转义，${var} 占位保留给 runner 解析）。"""
    if isinstance(body, dict):
        parts = []
        for k, v in body.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k)):
                continue
            sv = str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            parts.append(f"<{k}>{sv}</{k}>")
        return "<request>" + "".join(parts) + "</request>"
    return "<request><name>test</name><description>test</description></request>"


# ── D1~D6：测试数据业务合规性（每个字段值都要能回答"为什么是这个值"） ──
# 默认开启（--no-data-contract 关闭）；不改变场景结构，只让取值有据可依，
# 并把"猜出来的值"留痕，供 report 区分"约束推导"与"猜"。
_DATA_CONTRACT = True

# D6：外键列 → {ref_table, ref_column}（仅在提供 --flow-db 且可 introspect 时填充）
_DB_FK_MAP: dict[str, dict] = {}

# D6/D8：外键无证据可解析时是否改走 needs_input 门控（不回退类型默认值）。
# 默认关闭：阻断步骤会改变执行结果与退出码，必须显式开启。
_FK_NEEDS_INPUT = False


def _sanitize_sql_ident(name: Any) -> str:
    """只允许 [A-Za-z_][A-Za-z0-9_]*；不允许的标识符返回空串（SQL 注入防护）。"""
    text = str(name or "")
    return text if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", text) else ""

_NUMERIC_TYPES = {"integer", "number", "int", "long", "float", "double", "bigdecimal",
                  "bigint", "short", "byte"}

# D4：按操作语义挑「可用态」。创建类取初始态，查询/更新类取中间态。
_ENUM_INITIAL_HINTS = ("NEW", "INIT", "CREATED", "CREATE", "DRAFT", "PENDING",
                       "WAIT", "UNPAID", "UNSUBMITTED", "ENABLE", "ENABLED")
_ENUM_MID_HINTS = ("ACTIVE", "ON_SALE", "ONSALE", "NORMAL", "ENABLED", "PAID",
                   "SUCCESS", "PROCESSING", "VALID", "PUBLISHED", "OPEN")

_PATTERN_TOKEN_RE = re.compile(
    r"(\\.|\[[^\]]*\]|\([^()]*\)|\.|[^{}*+?|\\])"     # 单元
    r"(\{[^}]*\}|[*+?])?"                              # 量词
)
_PATTERN_UNSUPPORTED = ("(?", "\\b", "\\B", "\\1", "\\s", "\\S", "\\D", "\\W", "|")


def _regex_sample(pattern: str, limit: int = 64) -> str | None:
    """从常见正则构造"能匹配该正则的最小合法样例"；构造不出返回 None。

    支持：锚点、字符类、\\d/\\w、点号、非捕获组、交替首个分支、{n}/{n,}/{n,m}/+/*/?。
    不支持的前瞻/边界/反向引用等一律返回 None，交由调用方标 need_review，
    绝不静默塞随机串（那是"看起来合法"的假数据）。
    """
    src = str(pattern or "")
    if not src:
        return None
    for bad in ("(?=", "(?!", "(?<", "\\b", "\\B", "\\1", "\\s", "\\S", "\\D", "\\W"):
        if bad in src:
            return None
    body = src.strip()
    if body.startswith("^"):
        body = body[1:]
    if body.endswith("$"):
        body = body[:-1]
    # 顶层交替：取第一个分支（保守，保证能匹配）
    if "|" in body:
        body = body.split("|")[0]
        if "(" in body and ")" not in body:
            return None

    out: list[str] = []
    pos = 0
    while pos < len(body):
        m = _PATTERN_TOKEN_RE.match(body, pos)
        if not m:
            return None
        unit_raw, quant = m.group(1), m.group(2)
        pos = m.end()

        if unit_raw.startswith("\\"):
            ch = {"d": "1", "w": "a"}.get(unit_raw[1:])
            if ch is None:
                if len(unit_raw) != 2:
                    return None
                ch = unit_raw[1]          # 转义字面量（\\. \\- 等）
            unit = ch
        elif unit_raw.startswith("["):
            negated = unit_raw[1:2] == "^"
            inner = unit_raw[2:-1] if negated else unit_raw[1:-1]
            if negated:
                unit = "a" if "a" not in inner else ("1" if "1" not in inner else None)
            elif re.search(r"0-9|\\d", inner):
                unit = "1"
            elif re.search(r"A-Z", inner):
                unit = "A"
            elif re.search(r"a-z", inner):
                unit = "a"
            elif re.search(r"\\w", inner):
                unit = "a"
            else:
                chars = [c for c in inner if c not in "\\^-]"]
                unit = chars[0] if chars else None
            if unit is None:
                return None
        elif unit_raw.startswith("("):
            inner = unit_raw[1:-1]
            if inner.startswith("?:"):
                inner = inner[2:]
            if not inner or "(" in inner:
                return None
            sub = _regex_sample(inner, limit)
            if sub is None:
                return None
            unit = sub
        elif unit_raw == ".":
            unit = "a"
        else:
            unit = unit_raw

        count = 1
        if quant:
            if quant.startswith("{"):
                nums = re.findall(r"\d+", quant)
                if not nums:
                    return None
                count = int(nums[0])       # {n}/{n,}/{n,m} 取最小满足长度
            elif quant == "+":
                count = 1
            else:                          # * 或 ? → 0 次即可满足
                count = 0
        out.append(unit * count)
        if sum(len(x) for x in out) > limit * 4:
            return None

    sample = "".join(out)
    if not sample:
        return None
    try:
        if not re.fullmatch(src, sample):
            return None
    except re.error:
        return None
    return sample


def _fit_length(value: str, params: dict) -> str:
    """按 @Size/@Length 的 min/max 调整长度（不改变字符合法性）。"""
    try:
        min_len = int(params["min"]) if params.get("min") not in (None, "") else None
        max_len = int(params["max"]) if params.get("max") not in (None, "") else None
    except (TypeError, ValueError):
        return value
    if max_len is not None and len(value) > max_len:
        value = value[:max_len]
    if min_len is not None and len(value) < min_len:
        pad = "x"
        value = value + pad * (min_len - len(value))
    return value


def _value_from_constraints(ftype: str, constraints: list[dict]) -> dict | None:
    """D1：按源码约束生成业务合法值，返回 {value, source, need_review}。"""
    if not constraints:
        return None
    by_kind: dict[str, list[dict]] = {}
    for c in constraints:
        if not isinstance(c, dict) or not c.get("kind"):
            continue
        # 与响应侧同口径：只用 Confirmation 阶段确认过的约束
        if c.get("confirmed") is False:
            continue
        by_kind.setdefault(str(c["kind"]), []).append(c.get("params") or {})
    if not by_kind:
        return None

    # 1) @Pattern：必须构造出能匹配的样例，构造不出交人工确认
    for params in by_kind.get("pattern", []):
        sample = _regex_sample(str(params.get("regexp") or ""))
        if sample is None:
            return {"value": None, "source": "constraint_pattern_unresolved",
                    "need_review": True}

    # 2) 数值区间
    for kind in ("min", "decimal_min", "max", "decimal_max", "positive",
                 "positive_or_zero", "negative", "negative_or_zero"):
        if kind not in by_kind:
            continue
        if kind in ("positive", "positive_or_zero"):
            base = 1.0
        elif kind in ("negative", "negative_or_zero"):
            base = -1.0
        else:
            params = by_kind[kind][0] or {}
            raw = params.get("value") if "value" in params else params.get("min", params.get("max"))
            try:
                bound = float(raw)
            except (TypeError, ValueError):
                bound = 1.0
            base = bound + 1 if kind in ("min", "decimal_min") else bound - 1
        value: Any = int(base) if float(base).is_integer() else base
        return {"value": value, "source": "constraint", "need_review": False}

    # 3) 时间方向（@Past/@Future）
    for kind, value in (("past", "2020-01-01"), ("past_or_present", "2020-01-01"),
                        ("future", "2099-01-01"), ("future_or_present", "2099-01-01")):
        if kind in by_kind:
            return {"value": value, "source": "constraint", "need_review": False}

    # 4) @Email
    if "email" in by_kind:
        return {"value": "test${rand4}@example.com", "source": "constraint",
                "need_review": False}

    # 5) @Pattern 已构造出样例 → 按 @Size 调整长度后返回
    if by_kind.get("pattern"):
        params = by_kind["pattern"][0] or {}
        sample = _regex_sample(str(params.get("regexp") or ""))
        if sample is not None:
            for p in by_kind.get("size", []) + by_kind.get("length", []):
                sample = _fit_length(sample, p)
            return {"value": sample, "source": "constraint", "need_review": False}

    # 6) 仅长度约束
    for params in by_kind.get("size", []) + by_kind.get("length", []):
        value = _fit_length("test${rand4}", params)
        return {"value": value, "source": "constraint", "need_review": False}

    # 7) @NotBlank/@NotEmpty：非空字符串即可（具体语义仍需字段名兜底）
    if {"not_blank", "not_empty"} & set(by_kind):
        return {"value": None, "source": "constraint_not_blank", "need_review": False}

    return None


def _pick_enum_value(enum_values: list[str], method: str) -> tuple[str, str, bool]:
    """D4：按操作语义选枚举值，返回 (值, 来源, need_review)。"""
    if not enum_values:
        return "", "type_default", True
    hints = _ENUM_INITIAL_HINTS if str(method).upper() == "POST" else _ENUM_MID_HINTS
    upper = [(str(v), str(v).upper()) for v in enum_values]
    for hint in hints:
        for raw, up in upper:
            if up == hint:
                return raw, "enum_semantic", False
    for hint in hints:
        for raw, up in upper:
            if hint in up:
                return raw, "enum_semantic", False
    # 无状态机证据：取声明首项但必须标 need_review（不得包装成确定结论）
    return str(enum_values[0]), "enum_declared_order", True


def _touched_table_names(intf: dict) -> list[str]:
    """把 db.tables_touched 归一化为表名列表。

    产物里该字段既可能是字符串，也可能是 {table, operation} 字典（detector 现行格式）；
    直接拿元素当字典 key 会抛 TypeError（unhashable dict），这里统一取值。
    """
    names: list[str] = []
    for t in ((intf.get("db") or {}).get("tables_touched") or []):
        name = t.get("table", "") if isinstance(t, dict) else str(t)
        if name:
            names.append(name)
    return names


def _unique_columns_for(intf: dict, registry: dict | None) -> set[str]:
    """D2：本接口涉及表的唯一键列（小写），未探测到则为空集。"""
    if not _DATA_CONTRACT or not registry:
        return set()
    tables = ((registry.get("implicit_constraints") or {}).get("tables") or {})
    if not tables:
        return set()
    touched = _touched_table_names(intf)
    scope = {t: tables[t] for t in touched if t in tables} if touched else tables
    cols: set[str] = set()
    for info in scope.values():
        if not isinstance(info, dict):
            continue
        for c in info.get("unique_columns") or []:
            cols.add(str(c).lower())
    return cols


def _max_len_from_constraints(constraints: list[dict]) -> int | None:
    for c in constraints or []:
        if not isinstance(c, dict):
            continue
        if c.get("kind") in ("size", "length"):
            raw = (c.get("params") or {}).get("max")
            try:
                return int(raw)
            except (TypeError, ValueError):
                continue
    return None


def _apply_cross_field_consistency(body: dict, provenance: dict[str, dict]) -> list[dict]:
    """D5：同 DTO 内可机械判定的配对关系（时间区间 / 金额 = 单价 × 数量）。

    只处理"命名对称 + 类型一致"的配对，语义型关系（状态流转序列）不在此处。
    返回业务一致性候选（断言引擎暂不支持算术，故只作为候选留痕）。
    """
    candidates: list[dict] = []

    def _val(key: str):
        return body.get(key)

    # 时间区间：xxxStart/xxxEnd、startXxx/endXxx、beginTime/endTime、from/to
    keys = list(body.keys())
    pairs: list[tuple[str, str]] = []
    for k in keys:
        low = k.lower()
        stem = ""
        for suffix in ("start", "begin", "from", "min"):
            if low.endswith(suffix) and len(k) > len(suffix):
                stem = low[: -len(suffix)]
                for other in keys:
                    ol = other.lower()
                    if ol == stem + "end" or ol == stem + "finish" or ol == stem + "to" \
                            or ol.endswith("end") and ol[:-3] == stem:
                        pairs.append((k, other))
        for prefix in ("start", "begin", "from"):
            if low.startswith(prefix) and len(k) > len(prefix):
                stem = low[len(prefix):]
                for other in keys:
                    if other.lower() in (("end" + stem), ("to" + stem), ("finish" + stem)):
                        pairs.append((k, other))

    for left, right in dict.fromkeys(pairs):
        lv, rv = _val(left), _val(right)
        if isinstance(lv, str) and isinstance(rv, str) and lv and rv:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", rv) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", lv):
                try:
                    ldate = dt.datetime.strptime(lv, "%Y-%m-%d")
                    rdate = dt.datetime.strptime(rv, "%Y-%m-%d")
                    if rdate <= ldate:
                        body[right] = (ldate + dt.timedelta(days=1)).strftime("%Y-%m-%d")
                except ValueError:
                    pass
            provenance[right] = {"field": right, "source": "consistency",
                                 "guessed": False}
            candidates.append({"relation": "range", "left": left, "right": right,
                               "rule": f"{right} 必须晚于 {left}"})

    # 金额 = 单价 × 数量
    price_key = next((k for k in keys if k.lower() in ("price", "unitprice", "unit_price")), "")
    qty_key = next((k for k in keys if k.lower() in ("quantity", "qty", "count", "num")), "")
    total_key = next((k for k in keys if k.lower() in ("total", "totalprice", "total_price",
                                                       "amount", "totalamount")), "")
    if price_key and qty_key and total_key:
        try:
            price = float(str(body[price_key]))
            qty = float(str(body[qty_key]))
            want = price * qty
            body[total_key] = int(want) if float(want).is_integer() else round(want, 2)
            provenance[total_key] = {"field": total_key, "source": "consistency",
                                     "guessed": False}
            candidates.append({"relation": "amount", "left": f"{price_key}*{qty_key}",
                               "right": total_key,
                               "rule": f"{total_key} = {price_key} × {qty_key}"})
        except (TypeError, ValueError):
            pass
    return candidates


def _success_value(registry: dict) -> int | None:
    """从 registry.response_format.success_value 读取真实业务成功码；未知返回 None。"""
    rf = registry.get("response_format") or {}
    val = rf.get("success_value")
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _default_status(intf: dict, registry: dict) -> int:
    """成功状态码：优先源码证据（@ResponseStatus / ResponseEntity），否则 200。

    统一包装类项目的 Controller 返回 AjaxResult 等，HTTP 状态恒为 200，
    不允许再按 REST 习惯臆断 POST=201 / DELETE=204。
    """
    resp = intf.get("response") or {}
    declared = resp.get("status_code")
    if isinstance(declared, int) and not isinstance(declared, bool):
        return declared
    hs = registry.get("http_status") or {}
    default = hs.get("default_success")
    if isinstance(default, int) and not isinstance(default, bool):
        return default
    return 200


def _method_to_db_op(method: str) -> str:
    return {
        "POST": "INSERT", "PUT": "UPDATE", "PATCH": "UPDATE",
        "DELETE": "DELETE", "GET": "READ", "HEAD": "READ",
    }.get(method.upper(), "READ")


def _to_snake(name: str) -> str:
    """camelCase → snake_case（用于把 xxxId 字段映射到 xxx_id 列）。"""
    s = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", str(name or ""))
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s).lower()


def _fk_input_key(intf: dict, field: str) -> str:
    """D6/D8：外键待补数据的输入键（对应 flow_data.yaml values 的键名）。"""
    raw = f"{intf.get('controller') or 'api'}_{intf.get('method') or 'post'}_{field}"
    return _sanitize_id(raw.lower())


def _build_default_body(intf: dict, registry: dict | None = None,
                        provenance_out: list[dict] | None = None,
                        fixtures_out: list[dict] | None = None,
                        precheck_out: list[dict] | None = None,
                        consistency_out: list[dict] | None = None,
                        fk_unresolved_out: list[dict] | None = None) -> dict:
    """根据接口 request.body_fields 构建请求体；无 DTO 字段时退化为占位体。

    D1~D6：取值顺序收敛为 人工数据契约 > 枚举语义 > 源码约束 > 字段名语义 > 类型默认，
    每个字段"为什么是这个值"记入 provenance（D3），外键/唯一键另出前置自检（D8）。
    """
    body = {}
    request = intf.get("request") or {}
    body_fields = request.get("body_fields") or []
    path_params = request.get("path_params", [])
    query_params = request.get("query_params", [])
    method = str(intf.get("method") or "").upper()

    provenance: dict[str, dict] = {}

    def _record(field: str, source: str, guessed: bool, need_review: bool = False) -> None:
        item = {"field": field, "source": source, "guessed": bool(guessed)}
        if need_review:
            item["need_review"] = True
        provenance[field] = item

    # D7：人工数据契约（business_knowledge kind=data_constraint）优先级最高
    manual_values: dict[str, Any] = {}
    for dc in intf.get("data_constraints") or []:
        if isinstance(dc, dict) and dc.get("field"):
            manual_values[str(dc["field"])] = dc.get("value")

    # D2：本接口涉及表的唯一键列（小写）；D6：外键列 → 目标表
    unique_cols = _unique_columns_for(intf, registry)
    field_constraints: dict[str, list[dict]] = {}

    # 1) 优先使用 DTO 字段（body_fields）
    valid_types = {"string", "integer", "int", "long", "number", "boolean", "bool",
                   "array", "list", "object", "map", "float", "double", "date", "datetime"}
    array_item_fields: dict[str, list[dict]] = {}
    enum_fields: set[str] = set()  # P4-y: 记录枚举派生字段，避免被语义默认值覆盖
    for bf in body_fields:
        if not isinstance(bf, dict):
            continue
        if bf.get("ignored"):
            continue
        fname = bf.get("name", "")
        ftype = (bf.get("type") or "string").lower()
        # P4-y: 枚举类型字段（type=productstatus 等非内建类型）带 enum_values，
        # 必须取第一个枚举常量作为合法值，不能因 valid_types 过滤被静默丢弃，
        # 否则服务端因缺必填枚举字段返回校验错误（假失败）。
        enum_values = bf.get("enum_values") or []
        # 过滤注解误解析产生的伪字段（如 @Size(max=...) 被提取成 max 字段）
        if not fname:
            continue
        if ftype not in valid_types and not enum_values:
            continue
        if fname in ("id", "Id", "ID", "serialVersionUID"):
            continue
        if fname in body:
            continue
        json_name = bf.get("json_name") or fname
        constraints = bf.get("constraints") or []
        if constraints:
            field_constraints[fname] = constraints

        # @RequestBody Map 提取的键：无 DTO 类型声明，按字段名语义给对应 JSON 类型
        # （数字/数组/对象/字符串），避免字符串强转导致 ClassCastException 兜底 500。
        if bf.get("source") == "map_body_key":
            body[fname] = _map_body_placeholder(fname)
            _record(fname, "map_body_key", guessed=True)
            continue

        # D7：人工数据契约直接采用（人工确认 > 源码推断 > 机器反馈）
        if fname in manual_values:
            body[fname] = manual_values[fname]
            _record(fname, "manual", guessed=False)
            if ftype in ("array", "list") and bf.get("item_fields"):
                array_item_fields[fname] = bf["item_fields"]
            continue

        if enum_values:
            value, source, review = (_pick_enum_value(enum_values, method)
                                     if _DATA_CONTRACT
                                     else (enum_values[0], "enum_declared_order", False))
            body[fname] = value
            enum_fields.add(fname)
            _record(fname, source, guessed=review, need_review=review)
            if ftype in ("array", "list") and bf.get("item_fields"):
                array_item_fields[fname] = bf["item_fields"]
            continue

        # D6：外键字段（xxxId）优先收口到 B 档真实数据，不再直接给类型默认值
        _fk = None
        if _DATA_CONTRACT and fixtures_out is not None and re.search(r"[Ii]d$", fname):
            _fk = _DB_FK_MAP.get(_to_snake(fname))
        if _fk:
            body[fname] = "${" + fname + "}"
            fixtures_out.append({
                "name": fname,
                "tier": "B",
                "source": "db",
                "required": True,
                "query": (f"SELECT {_sanitize_sql_ident(_fk.get('ref_column'))} AS val "
                          f"FROM {_sanitize_sql_ident(_fk.get('ref_table'))} LIMIT 1"),
                "column": "val",
            })
            _record(fname, "db", guessed=False)
            if precheck_out is not None:
                precheck_out.append({
                    "kind": "fk_exists", "field": fname,
                    "table": _fk.get("ref_table"), "column": _fk.get("ref_column"),
                })
            # P0-3: 数组字段的元素结构（嵌套 DTO）单独记录，用于生成非空数组
            if ftype in ("array", "list") and bf.get("item_fields"):
                array_item_fields[fname] = bf["item_fields"]
            continue

        # D1：请求侧约束驱动取值（@Pattern/@Size/@Min/@Max/@Email …）
        cval = _value_from_constraints(ftype, constraints) if _DATA_CONTRACT else None
        if cval is not None and cval.get("value") is not None:
            body[fname] = cval["value"]
            _record(fname, str(cval.get("source") or "constraint"),
                    guessed=bool(cval.get("need_review")),
                    need_review=bool(cval.get("need_review")))
        elif cval is not None and cval.get("need_review"):
            # 约束无法构造出合法样例（如复杂正则）→ 先给类型默认，标 need_review
            body[fname] = _default_val_for_type(ftype)
            _record(fname, str(cval.get("source") or "constraint_unresolved"),
                    guessed=True, need_review=True)
        # D6/D8：约束也给不出值时，外键字段不得静默回退类型默认值。
        # 开启 --fk-needs-input 时改标 unresolved 交 needs_input 门控（请求不发送，需人工补数）；
        # 未开启时保持历史取值，但把"无证据"记入 provenance 供 review_queue 收口。
        # fixtures_out 为 None 表示该生成路径不支持场景级 fixture（如 pairwise 组合），
        # 此时无法给真实值也不宜整步阻断。
        elif _DATA_CONTRACT and re.search(r"[Ii]d$", fname):
            if _FK_NEEDS_INPUT and fk_unresolved_out is not None and fixtures_out is not None:
                key = _fk_input_key(intf, fname)
                body[fname] = "${user_input:" + key + "}"
                _record(fname, "fk_unresolved", guessed=False, need_review=True)
                fk_unresolved_out.append({
                    "field": fname, "input_key": key, "location": "body",
                    "reason": "外键字段无可信来源（未配 --flow-db 或未探测到映射）",
                })
            else:
                body[fname] = _default_val_for_type(ftype)
                _record(fname, "fk_unresolved_default", guessed=True, need_review=True)
        else:
            body[fname] = _default_val_for_type(ftype)
            _record(fname, "type_default", guessed=True)

        # D8：唯一键字段发请求前先自检"是否已存在"，避免撞唯一索引产生 409 假失败
        if (_DATA_CONTRACT and precheck_out is not None
                and unique_cols and fname.lower() in unique_cols):
            _touched = _touched_table_names(intf)
            table = _touched[0] if _touched else ""
            precheck_out.append({
                "kind": "unique_absent", "field": fname,
                "table": table, "column": fname,
            })
        # P0-3: 数组字段的元素结构（嵌套 DTO）单独记录，用于生成非空数组
        if ftype in ("array", "list") and bf.get("item_fields"):
            array_item_fields[fname] = bf["item_fields"]

    # 2) 无 body_fields 时，用 path/query params + 占位字段兜底
    if not body:
        entity = _extract_entity_name(intf.get("full_path", ""))
        entity_lower = entity.lower()
        # 占位字段名用通用后缀（name/description），不拼实体名，
        # 避免生成 xxx_name 这类项目不存在的字段触发未知字段校验
        body["name"] = "test-" + entity_lower + "-${timestamp}"
        body["description"] = "自动生成的测试数据"
        for pp in path_params + query_params:
            if isinstance(pp, dict):
                fname = pp.get("name", "")
                ftype = pp.get("type", "string")
                if fname and fname not in body and fname not in ("id", "Id", "ID"):
                    body[fname] = _default_val_for_type(ftype)

    # 3) 字符串字段按语义填充合法值（不依赖具体项目）：
    #    凭证类字段引用测试变量；其余按字段名语义（邮箱/手机/URL/日期/数值）生成，
    #    无法识别语义的给随机串，避免 @NotBlank 校验失败与唯一约束冲突。
    _credential_map = {
        "username": "${test_username}",
        "password": "${test_password}",
        "email": "test${rand4}@example.com",
        "phone": "13800138000",
    }
    _field_defaults = {
        "name": "测试名称${rand4}",
        "title": "测试标题${rand4}",
        "nickname": "nick${rand4}",
        "description": "测试描述",
        "content": "测试内容",
        "remark": "测试备注",
        "reason": "测试原因",
        "code": "CODE${rand4}",
        "url": "https://example.com/${rand4}",
    }
    _semantic_defaults = (
        (re.compile(r"(email|mail)$", re.I), "test${rand4}@example.com"),
        (re.compile(r"(phone|mobile|tel)$", re.I), "13800138000"),
        (re.compile(r"(url|link|website|avatar|image|img|icon)$", re.I),
         "https://example.com/${rand4}"),
        (re.compile(r"(date|time|birthday)$", re.I), "2024-01-01"),
        (re.compile(r"(price|amount|money|fee|cost|total)$", re.I), "1"),
        (re.compile(r"(count|num|quantity|qty|age|size|stock)$", re.I), "1"),
    )
    # P4-y/@RequestBody Map：map_body_key 字段已按字段名语义给过类型化占位值
    # （channel=ALIPAY / items=[...] / customer={...}），不能再被字符串语义默认值覆盖成 test${rand4}。
    _map_body_fields = {
        bf.get("name") for bf in body_fields
        if isinstance(bf, dict) and bf.get("source") == "map_body_key"
    }
    for k, v in list(body.items()):
        # P4-y: 枚举派生字段保留第一个枚举常量（如 status=ON_SALE），
        # 不能被字符串语义默认值覆盖成 test${rand4}（那会触发 JSON 解析/枚举校验失败）。
        if k in enum_fields:
            continue
        if k in _map_body_fields:
            continue
        # 已是显式占位符（外部 fixture / 人工契约 / 约束样例）→ 不再被语义默认值覆盖
        if isinstance(v, str) and v.startswith("${") and v.endswith("}"):
            continue
        kl = k.lower()
        # D2：落在唯一索引上的字段用高熵值（run_uuid），避免同一唯一索引反复执行偶发冲突
        if (_DATA_CONTRACT and kl in unique_cols and isinstance(v, str)
                and not str(v).startswith("${")):
            limit = _max_len_from_constraints(field_constraints.get(k) or [])
            token = "u_${run_uuid}"
            if limit is not None and limit < len(token):
                token = ("u_${rand8}" if limit >= 3 else "${rand4}")
            body[k] = token
            _record(k, "unique_key", guessed=False)
            continue
        if kl in _credential_map:
            body[k] = _credential_map[kl]
            _record(k, "preset", guessed=False)
        elif kl in _field_defaults:
            body[k] = _field_defaults[kl]
            _record(k, "semantic", guessed=True)
        elif isinstance(v, str):
            for pat, dv in _semantic_defaults:
                if pat.search(kl):
                    body[k] = dv
                    _record(k, "semantic", guessed=True)
                    break
            else:
                body[k] = "test" + "${rand4}"
                _record(k, "random", guessed=True)

    # P0-3: 数组字段（如 xxx.items）默认为空列表会触发 @NotEmpty 校验失败。
    # 优先按嵌套 DTO 的 item_fields 生成元素；否则把同 body 中的标量字段收进元素。
    # 例外：@RequestBody Map 契约字段（source=map_body_key）为空数组是合法占位，
    #   不能把同级其它标量搬进元素（会把 customer/currency 等字段从顶层移走）。
    for k, v in list(body.items()):
        if not isinstance(v, list) or len(v) != 0:
            continue
        if k in _map_body_fields and k not in array_item_fields:
            continue
        if k in array_item_fields:
            elem = {}
            for itf in array_item_fields[k]:
                if not isinstance(itf, dict) or itf.get("ignored"):
                    continue
                iname = itf.get("name", "")
                if not iname:
                    continue
                ival = _default_val_for_type((itf.get("type") or "string").lower())
                if ival == "":
                    ival = "test" + "${rand4}"
                elem[iname] = ival
            body[k] = [elem] if elem else [{"id": 1}]
            continue
        elem = {}
        for ek, ev in list(body.items()):
            if ek != k and isinstance(ev, (int, float, str)) and ev != "":
                elem[ek] = ev
                del body[ek]
        if not elem:
            elem = {"id": 1}
        body[k] = [elem]

    # D5：同 DTO 内可机械判定的配对关系（时间区间 / 金额 = 单价 × 数量）
    if _DATA_CONTRACT and body:
        _candidates = _apply_cross_field_consistency(body, provenance)
        # 断言引擎暂不支持算术，候选不能当断言执行；写入场景留痕，交人工确认后再升级
        if consistency_out is not None and _candidates:
            consistency_out.extend(_candidates)

    # D3：值来源留痕（能否回答"为什么是这个值"）
    if provenance_out is not None and provenance:
        provenance_out.extend(provenance.values())

    return body


# ── Step 4: functional_binding 策略 ──────────────────────────────────
# patterns/functional-scenario-binding.md 契约（v6）：
#   1) action + entity 三层匹配：method+path 直配 → annotation+DB 操作 → ODG 邻居回退
#   2) ODG 依赖链补齐为 prep steps；补齐后成环 → 整条 story 进 clarifications，不产场景
#   3) story 顺序优先，ODG 只做子拓扑校验（违反只记澄清，不重排）
#   4) actor=unauthenticated → 跳过 auth 注入；未声明 actor → 按 auth_required 推断
#   5) bindings（story_steps/prep_added/unmatched_entities/odg_cycle_detected）
#      + scenarios/functional/_story_index.yaml 索引

_ACTION_METHODS: dict[str, tuple[str, ...]] = {
    "create": ("POST",), "add": ("POST",), "submit": ("POST",), "register": ("POST",),
    "login": ("POST",), "upload": ("POST",),
    "read": ("GET",), "get": ("GET",), "list": ("GET",), "browse": ("GET",),
    "query": ("GET",), "search": ("GET",), "download": ("GET",),
    "update": ("PUT", "PATCH"), "edit": ("PUT", "PATCH"), "modify": ("PUT", "PATCH"),
    "pay": ("POST", "PUT", "PATCH"),
    "cancel": ("DELETE", "PUT", "PATCH"),
    "delete": ("DELETE",), "remove": ("DELETE",),
}
# Layer 2：action 意图 → 允许的 DB 操作（annotation 与 db_operations 协同判定）
_ACTION_DB_OPS: dict[str, set[str]] = {
    "create": {"INSERT"}, "add": {"INSERT"}, "submit": {"INSERT"}, "register": {"INSERT"},
    "update": {"UPDATE"}, "edit": {"UPDATE"}, "modify": {"UPDATE"},
    "pay": {"UPDATE", "INSERT"}, "cancel": {"UPDATE", "DELETE"},
    "delete": {"DELETE"}, "remove": {"DELETE"},
}
# 视为「数据/参数前置依赖」的 ODG 边；auth_* 由 roles 登录阶梯负责，不算 prep
_DEP_EDGE_TYPES = {"db_write", "db_write_read", "db_read", "param_match",
                   "param_inferred", "fk_reference"}
_UNAUTHENTICATED = {"unauthenticated", "anonymous", "guest", "noauth", "none"}
_NON_ENTITY_PATH_SEGMENTS = {"api", "v1", "v2", "v3", "rest"}
# prep 步骤排序：拓扑序里不存在的节点排到最后（保持稳定排序）
_TOPO_UNKNOWN_INDEX = 10 ** 6


def _norm_token(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")


def _singular_variants(token: str) -> set[str]:
    """英文复数归一（orders→order、addresses→address、categories→category）。"""
    out = {token}
    if len(token) > 4 and token.endswith("ies"):
        out.add(token[:-3] + "y")
    elif len(token) > 3 and token.endswith(("ses", "xes", "zes", "ches", "shes")):
        out.add(token[:-2])
    elif len(token) > 3 and token.endswith("es"):
        out.update({token[:-1], token[:-2]})
    elif len(token) > 2 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
        out.add(token[:-1])
    return {t for t in out if t}


def _intf_entity_tokens(intf: dict) -> set[str]:
    """接口实体词：路径段 + 物理表名（排除 api/v1 与路径参数段）。"""
    tokens: set[str] = set()
    for seg in str(intf.get("full_path") or "").split("/"):
        seg = seg.strip()
        if not seg or seg.startswith("{") or seg.isdigit():
            continue
        tokens.add(_norm_token(seg))
    for touch in ((intf.get("db") or {}).get("tables_touched") or []):
        if isinstance(touch, dict) and touch.get("table"):
            tokens.add(_norm_token(touch["table"]))
    return {t for t in tokens if t and t not in _NON_ENTITY_PATH_SEGMENTS}


def _entity_matches(entity: str, intf: dict) -> bool:
    ent = _norm_token(entity)
    if not ent:
        return False
    tokens = _intf_entity_tokens(intf)
    if not tokens:
        return False
    for variant in _singular_variants(ent):
        for token in tokens:
            if variant == token or variant in _singular_variants(token):
                return True
    # 复合实体（cart_item）按词匹配：所有词都要出现在路径段/表名里
    words = [w for w in ent.split("_") if w]
    if len(words) > 1:
        return all(any(w == t or w in _singular_variants(t) for t in tokens) for w in words)
    return any(ent in t for t in tokens)


def _intf_db_ops(intf: dict) -> set[str]:
    return {(t.get("operation") or "").upper()
            for t in ((intf.get("db") or {}).get("tables_touched") or [])
            if isinstance(t, dict) and t.get("operation")}


def _match_step_interfaces(step: dict, all_intfs: list[dict], picked_ids: set[str],
                           dep_adj: dict[str, set[str]]) -> tuple[list[dict], int]:
    """三层匹配单个 story step，返回 (候选接口列表, 命中层级 1/2/3/0)。"""
    entity = step.get("entity") or step.get("resource") or ""
    action = str(step.get("action") or "").strip().lower()
    methods = _ACTION_METHODS.get(action)
    by_id = {i.get("id"): i for i in all_intfs}

    def _sort_key(intf: dict) -> tuple:
        return (0 if not methods or str(intf.get("method", "")).upper() in methods else 1,
                len(str(intf.get("full_path") or "")), str(intf.get("id") or ""))

    # Layer 1：entity + method 直配（最精确）
    layer1 = [i for i in all_intfs
              if _entity_matches(entity, i)
              and (not methods or str(i.get("method", "")).upper() in methods)]
    if layer1:
        return sorted(layer1, key=_sort_key), 1

    # Layer 2：annotation + DB 操作匹配（action 意图 ↔ INSERT/UPDATE/DELETE/READ）
    want_ops = _ACTION_DB_OPS.get(action)
    layer2: list[dict] = []
    for intf in all_intfs:
        if not _entity_matches(entity, intf):
            continue
        ops = _intf_db_ops(intf)
        ann = " ".join(intf.get("annotation_sources") or []).lower()
        if want_ops and ops & want_ops:
            layer2.append(intf)
        elif action in ("read", "get", "list", "browse", "query", "search") \
                and not ops and "getmapping" in ann:
            layer2.append(intf)
    if layer2:
        return sorted(layer2, key=_sort_key), 2

    # Layer 3：ODG 邻居回退（与 entity 同表的邻居，按 action 意图取最近的）
    neighbor_ids: set[str] = set()
    for pid in picked_ids:
        neighbor_ids |= dep_adj.get(pid, set())
    cands = [by_id[n] for n in neighbor_ids
             if n in by_id and n not in picked_ids and _entity_matches(entity, by_id[n])]
    if cands:
        if methods:
            by_method = [i for i in cands
                         if str(i.get("method", "")).upper() in methods]
            cands = by_method or cands
        return sorted(cands, key=_sort_key), 3
    return [], 0


def _dep_graph(odg: dict) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """从 ODG 提取数据/参数依赖：返回 (前置依赖表 to→{from...}, 无向邻居表)。"""
    upstream: dict[str, set[str]] = {}
    neighbors: dict[str, set[str]] = {}
    for edge in (odg or {}).get("edges") or []:
        if not isinstance(edge, dict) or edge.get("type") not in _DEP_EDGE_TYPES:
            continue
        frm, to = str(edge.get("from") or ""), str(edge.get("to") or "")
        if not frm or not to or frm == to:
            continue
        upstream.setdefault(to, set()).add(frm)
        neighbors.setdefault(to, set()).add(frm)
        neighbors.setdefault(frm, set()).add(to)
    return upstream, neighbors


def _topo_index(odg: dict) -> dict[str, int]:
    return {str(aid): idx for idx, aid in enumerate((odg or {}).get("topological_order") or [])}


def _has_cycle(nodes: set[str], upstream: dict[str, set[str]]) -> bool:
    """迭代 DFS 判环（限定 nodes 子图），避免深图递归。"""
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {n: WHITE for n in nodes}

    def _children(node: str) -> list[str]:
        return [p for p in upstream.get(node, ()) if p in nodes]

    for start in nodes:
        if color[start] != WHITE:
            continue
        color[start] = GRAY
        stack: list[tuple[str, Any]] = [(start, iter(_children(start)))]
        while stack:
            node, iterator = stack[-1]
            advanced = False
            for child in iterator:
                state = color.get(child, BLACK)
                if state == GRAY:
                    return True
                if state == WHITE:
                    color[child] = GRAY
                    stack.append((child, iter(_children(child))))
                    advanced = True
                    break
            if not advanced:
                color[node] = BLACK
                stack.pop()
    return False


def _expand_prep(selected_ids: set[str], upstream: dict[str, set[str]],
                 topo_idx: dict[str, int]) -> tuple[list[str], bool]:
    """ODG 依赖闭包补齐：返回 (按 ODG 拓扑排序的 prep id, 是否成环)。"""
    prep: set[str] = set()
    frontier = list(selected_ids)
    while frontier:
        current = frontier.pop()
        for dep in upstream.get(current, ()):
            if dep in selected_ids or dep in prep or not dep:
                continue
            prep.add(dep)
            frontier.append(dep)
    if not prep:
        return [], False
    if _has_cycle(prep | set(selected_ids), upstream):
        return [], True
    return sorted(prep, key=lambda x: (topo_idx.get(x, _TOPO_UNKNOWN_INDEX), x)), False


def _evidence_distribution(scenario: dict) -> dict[str, int]:
    dist: dict[str, int] = {}
    for step in scenario.get("steps") or []:
        kind = str((step or {}).get("evidence_kind") or "fact")
        dist[kind] = dist.get(kind, 0) + 1
    return dist


def generate_functional_scenarios(stories: list[dict], registry: dict, odg: dict,
                                  source_path: str = "",
                                  strict_binding: bool = False) -> tuple[list[dict], dict]:
    """按 user_stories 生成功能场景，返回 (场景列表, 绑定报告)。"""
    scenarios: list[dict] = []
    reports: list[dict] = []
    clarifications: list[str] = []
    all_intfs = registry["interfaces"]
    for story in stories:
        scenario, report = _match_story_to_scenario(story, all_intfs, odg, registry,
                                                    source_path, strict_binding)
        reports.append(report)
        clarifications.extend(report.get("clarifications") or [])
        if scenario:
            scenarios.append(scenario)
    summary = {
        "stories": len(stories),
        "generated": len(scenarios),
        "skipped_no_match": sum(1 for r in reports if r.get("status") == "skipped_no_match"),
        "skipped_odg_cycle": sum(1 for r in reports if r.get("status") == "skipped_odg_cycle"),
        "story_steps": sum(int(r.get("story_steps") or 0) for r in reports),
        "matched_steps": sum(int(r.get("matched_steps") or 0) for r in reports),
        "prep_added": sum(int(r.get("prep_added") or 0) for r in reports),
        "order_violations": sum(int(r.get("order_violations") or 0) for r in reports),
        "layer3_rejected": sum(int(r.get("layer3_rejected") or 0) for r in reports),
        "unmatched_entities": sorted({u for r in reports
                                      for u in (r.get("unmatched_entities") or [])}),
    }
    return scenarios, {"summary": summary, "stories": reports,
                       "clarifications": clarifications}


def _match_story_to_scenario(story: dict, all_intfs: list[dict], odg: dict,
                             registry: dict, source_path: str = "",
                             strict_binding: bool = False) -> tuple[dict | None, dict]:
    # P2：hash() 受 PYTHONHASHSEED 影响，跨进程不稳定；改用 sha1 保证 story_id 可复现
    sid = (story.get("id") or story.get("story_id")
           or "story_" + hashlib.sha1(
               json.dumps(story, ensure_ascii=False, sort_keys=True).encode("utf-8")
           ).hexdigest()[:10])
    title = story.get("title") or story.get("name") or story.get("description") or sid
    steps_def = [s for s in (story.get("steps") or []) if isinstance(s, dict)]
    priority = story.get("priority", "P1")
    actor = str(story.get("actor") or "").strip()

    upstream, dep_adj = _dep_graph(odg)
    topo_idx = _topo_index(odg)

    selected: list[dict] = []
    seen: set[str] = set()
    unmatched: list[str] = []
    step_details: list[dict] = []
    clarifications: list[str] = []
    layer3_rejected: list[str] = []

    for idx, step_def in enumerate(steps_def):
        entity = step_def.get("entity") or step_def.get("resource") or ""
        action = step_def.get("action") or ""
        matches, layer = _match_step_interfaces(step_def, all_intfs, seen, dep_adj)
        if strict_binding and layer == 3 and matches:
            # --strict-functional-binding：Layer 3 属 inference 级猜测，严格模式不采用
            layer3_rejected.append(f"{entity or 'step'}→{matches[0].get('id', '')}")
            clarifications.append(
                f"- `{sid}`：Layer3 推断绑定 `{entity or 'step'}` → `{matches[0].get('id', '')}` "
                f"被 --strict-functional-binding 拒绝 → 需人工确认接口")
            matches, layer = [], 0
        pick = matches[0] if matches else None
        if pick:
            if pick["id"] not in seen:
                selected.append(pick)
                seen.add(pick["id"])
            step_details.append({"index": idx, "entity": entity, "action": action,
                                 "api": pick["id"], "layer": layer,
                                 "required": bool(step_def.get("required", True))})
        else:
            unmatched.append(str(entity) or f"step#{idx}")
            step_details.append({"index": idx, "entity": entity, "action": action,
                                 "api": "", "layer": 0,
                                 "required": bool(step_def.get("required", True))})

    for name in dict.fromkeys(unmatched):
        clarifications.append(
            f"- `{sid}`：entity `{name}` 三层匹配均未命中 → 需人工确认对应接口或补充实体别名")

    base_report = {
        "story_id": sid, "title": title, "priority": priority, "actor": actor,
        "story_steps": len(steps_def), "matched_steps": len(selected),
        "prep_added": 0, "unmatched_entities": list(dict.fromkeys(unmatched)),
        "odg_cycle_detected": False, "order_violations": 0,
        "layer3_rejected": len(layer3_rejected),
        "evidence_distribution": {}, "steps": step_details,
        "clarifications": clarifications,
    }

    if not selected:
        log.warning("  user_story '%s' 未匹配到任何接口 → 跳过", title)
        return None, {**base_report, "status": "skipped_no_match"}

    # ODG 依赖链补齐（用户无需在 story 中声明内部依赖）
    prep_ids, cyclic = _expand_prep(seen, upstream, topo_idx)
    if cyclic:
        involved = sorted(prep_ids or seen)
        clarifications.append(
            f"- `{sid}`：ODG 依赖补齐后成环（涉及 {', '.join(involved[:10])}）→ 未生成场景")
        log.warning("  user_story '%s'：ODG 依赖补齐后成环 → 跳过", title)
        return None, {**base_report, "status": "skipped_odg_cycle", "odg_cycle_detected": True}

    # 子拓扑校验：story 内部顺序是否违反 ODG 依赖（只记澄清，不重排）
    position = {intf["id"]: n for n, intf in enumerate(selected)}
    violations: list[str] = []
    for to_id, deps in upstream.items():
        if to_id not in position:
            continue
        for dep in deps:
            if dep in position and position[dep] > position[to_id]:
                violations.append(f"{dep} → {to_id}")
    for item in violations[:20]:
        clarifications.append(
            f"- `{sid}`：story 顺序违反 ODG 依赖 `{item}`（已按 story 顺序生成，需人工确认顺序）")

    intf_by_id = {i.get("id"): i for i in all_intfs}
    prep_intfs = [intf_by_id[pid] for pid in prep_ids if pid in intf_by_id]
    skip_auth = actor.lower() in _UNAUTHENTICATED

    scenario = _build_scenario_yaml(
        scenario_id=f"story_{_sanitize_id(sid)}",
        description=f"功能场景: {title}",
        priority=priority,
        tags=["functional", priority, _sanitize_id(sid)],
        interfaces=prep_intfs + selected,
        registry=registry,
        odg=odg,
        skip_auth=skip_auth,
    )
    scenario["title"] = title
    scenario["strategy"] = "functional_binding"
    scenario["source_story"] = f"{os.path.basename(source_path) or 'user_stories'}#{sid}"
    scenario["bindings"] = {
        "story_steps": len(steps_def),
        "prep_added": len(prep_intfs),
        "unmatched_entities": list(dict.fromkeys(unmatched)),
        "odg_cycle_detected": False,
        "order_violations": len(violations),
        "layer3_rejected": len(layer3_rejected),
        "actor": actor,
        "auth_mode": "unauthenticated" if skip_auth else "auto",
    }
    if skip_auth:
        clarifications.append(
            f"- `{sid}`：actor=`{actor}` → 已跳过 auth 注入（按匿名请求执行）")
    if prep_intfs:
        log.info("  user_story '%s'：ODG 补齐 %d 个 prep 步骤", title, len(prep_intfs))

    return scenario, {
        **base_report,
        "status": "generated",
        "scenario_id": scenario["scenario_id"],
        "prep_added": len(prep_intfs),
        "order_violations": len(violations),
        "evidence_distribution": _evidence_distribution(scenario),
    }



# ── Step 5: Pairwise 单接口场景 ───────────────────────────────────────

def generate_pairwise_scenarios(interfaces: list[dict], registry: dict, odg: dict,
                                use_covertable: bool = False) -> list[dict]:
    """P0-4: 为每个接口生成 pairwise 组合场景（多参数时生成最小覆盖集）。"""
    scenarios = []
    auth_flow = registry.get("auth_flow", {})
    auth_required_login = auth_flow.get("login_endpoint", "")

    for intf in interfaces:
        scenario = _build_single_interface_scenario(intf, auth_required_login, registry,
                                                    use_covertable)
        if scenario:
            scenarios.append(scenario)
    return scenarios


def _build_pairwise_steps(intf: dict, registry: dict, idx_offset: int = 0,
                          role_to_auth_ref: dict[str, str] | None = None,
                          fixtures_out: list[dict] | None = None,
                          use_covertable: bool = False) -> list[dict]:
    """P0-4: 用 pairwise 组合生成多个步骤；无足够参数时返回单步骤。

    fixtures_out 与主链路同口径：外键收口到 B 档真实数据时由调用方统一声明到场景级
    fixtures；同时作为"该路径支持 fixture"的信号，决定未解析外键是否走 needs_input。
    use_covertable: B3 增强（默认关）——已安装 covertable 时用其覆盖数组，否则自动回退。
    """
    steps = []
    params = None
    if load_params_from_registry and generate_pairwise:
        params = load_params_from_registry(intf)
    if params and generate_pairwise:
        try:
            # B2/M3：把截断上限交给 meta 版本，截断时显式标 degraded 并记录未覆盖 pair，
            # 不再用 combos[:20] 静默切片后仍宣称 pairwise 全覆盖。
            # B3：--pairwise-use-covertable 时走 covertable（未安装则内部回退自研实现）。
            if use_covertable:
                gen = _pairwise_meta_constrained(params, None, 20, use_covertable=True)
                if (gen.get("algorithm") or "").startswith("covertable"):
                    log.info("  pairwise(covertable) %s: %d 组合",
                             intf.get("id", ""), len(gen.get("combinations") or []))
            else:
                gen = _pairwise_meta(params, max_combinations=20)
            combos = gen.get("combinations") or []
            if gen.get("degraded"):
                log.warning("  pairwise 覆盖降级 %s: %s", intf.get("id", ""),
                            gen.get("note") or "存在未覆盖参数对")
        except ValueError:
            combos = []
        for ci, combo in enumerate(combos):  # 上限已由 max_combinations 控制（每接口 20 组合）
            step = _build_step(intf, "auto_token", registry, idx_offset + ci,
                               role_to_auth_ref, fixtures_out=fixtures_out)
            # 将 pairwise 组合值注入 body / query
            req = step.get("request") or {}
            body = req.get("body")
            if isinstance(body, dict):
                for k, v in combo.items():
                    # 未解析外键入参保持 ${user_input:...} 标记，不被组合值覆盖，
                    # 否则"请求不发送"的阻断语义与实际 body 不一致
                    if isinstance(body.get(k), str) and body[k].startswith("${user_input:"):
                        continue
                    body[k] = v
            query = req.get("query")
            if isinstance(query, dict):
                for k, v in combo.items():
                    if k not in query:
                        continue
                    if v in (None, "", [], {}):
                        continue
                    query[k] = v
            step["name"] = f"{intf['controller'].lower()}_{intf['method'].lower()}_pw{ci}"
            step["description"] = f"[pairwise] {intf['method']} {intf['full_path']} combo={combo}"
            step["tags"] = (step.get("tags") or []) + ["pairwise"]
            steps.append(step)
    if not steps:
        steps.append(_build_step(intf, "auto_token", registry, idx_offset,
                                 role_to_auth_ref, fixtures_out=fixtures_out))
    return steps


def _flow_entity(path: str) -> str:
    """从 REST 路径提取实体名（/api/xxx/{id} → xxx）。"""
    parts = [p for p in (path or "").split("/") if p and not p.startswith("{")]
    if not parts:
        return ""
    name = parts[-1].lower()
    if name.endswith("ies"):
        return name[:-3] + "y"
    if name.endswith("ses") or name.endswith("xes") or name.endswith("ches") \
            or name.endswith("shes"):
        return name[:-2]
    if name.endswith("s"):
        return name[:-1]
    return name


def _find_resource_producers(registry: dict, intf: dict) -> list[dict]:
    """P4-z: 找出可作为资源创建前置步骤的 POST 接口（无路径参数、非目标接口自身）。"""
    producers = []
    for cand in registry.get("interfaces", []):
        if cand.get("method") != "POST" or cand.get("id") == intf.get("id"):
            continue
        if cand.get("request", {}).get("path_params"):
            continue
        producers.append(cand)
    return producers


def _inject_resource_prep(intf: dict, steps: list[dict], registry: dict,
                          role_to_auth_ref: dict[str, str] | None = None) -> list[dict]:
    """P0-3: 为资源归属类 body 参数（xxxId 等）插入真实创建步骤。

    仅当 registry 中存在同实体、同 controller 的创建接口（POST 且无路径参数）时生效，
    并把目标步骤中的该参数替换为 ${ctx:<producer_api>:data.id}。
    无创建接口的资源（如只能领取/兑换的资源）无法真实产出 id，直接移除该参数，
    避免臆造 id 触发"资源不属于当前用户/库存不足"等业务错误。
    """
    if not steps:
        return steps
    producers = _find_resource_producers(registry, intf)

    prep_steps = []

    _map_body_keys = {
        f.get("name")
        for f in ((intf.get("request") or {}).get("body_fields") or [])
        if isinstance(f, dict) and f.get("source") == "map_body_key"
    }

    def _walk_fk(container, step):
        """P4-z: 递归遍历 body，对任何层级的 xxxId 字段（含嵌套数组 items[].productId）
        插入真实创建前置步骤并替换为 ctx 引用。原实现只扫描顶层 body 键，
        导致嵌套 FK（如订单 items[].productId）留下臆造 id → 40401 假失败。"""
        if isinstance(container, dict):
            for param in list(container.keys()):
                val = container[param]
                if isinstance(val, (dict, list)):
                    _walk_fk(val, step)
                    continue
                if not param.lower().endswith("id") or param.lower() == "id":
                    continue
                if not isinstance(val, (int, str)):
                    continue
                # 变量/占位引用（B 档 fixture ${productId}、未解析 ${user_input:...}、
                # ${ctx:...}）不是臆造 id，交由 fixture/runner 解析，不能在这里删掉
                if isinstance(val, str) and val.startswith("${") and val.endswith("}"):
                    continue
                stem = param[:-2].lower()
                producer = next(
                    (p for p in producers
                     if _flow_entity(p.get("full_path", "")) in (stem, stem + "s", stem + "es")),
                    None,
                )
                if not producer:
                    # @RequestBody Map 的键（如 subscriptionId/deliveryId）是服务端契约字段，
                    # 删除会让服务端读到 null 触发 NPE 500；保留占位值交给业务校验返回 40401。
                    if param in _map_body_keys:
                        continue
                    container.pop(param, None)
                    continue
                prep = _build_step(producer, "auto_token", registry, 0, role_to_auth_ref)
                prep["name"] = f"prep_{_sanitize_id(param)}"
                prep["description"] = f"前置创建资源（{producer['method']} {producer['full_path']}）"
                prep["tags"] = ["prep", "resource"]
                prep["evidence_kind"] = "inference"
                prep["on_failure"] = "continue"
                prep["produces_context"] = [{
                    "field": "data.id", "for_step": step.get("name", ""),
                    "for_param": param, "transform": "direct",
                }]
                prep_steps.append(prep)
                container[param] = f"${{ctx:{producer['id']}:data.id}}"
        elif isinstance(container, list):
            for item in container:
                _walk_fk(item, step)

    for step in steps:
        body = (step.get("request") or {}).get("body")
        if not isinstance(body, dict):
            continue
        _walk_fk(body, step)
    if not prep_steps:
        return steps
    # 前置创建步骤插到首个引用该 ctx 的步骤之前
    refs = [f"${{ctx:{p.get('_api_id') or p.get('api_id') or ''}:data.id}}" for p in prep_steps]
    target = steps[-1]
    for st in steps:
        dumped = json.dumps(st.get("request") or {}, ensure_ascii=False)
        if any(r in dumped for r in refs):
            target = st
            break
    idx = steps.index(target)
    steps = steps[:idx] + prep_steps + steps[idx:]
    # 记录哪些路径参数已由前置步骤真实产出，供断言放宽判断使用
    produced = {p.get("produces_context", [{}])[0].get("for_param", "") for p in prep_steps}
    intf["_path_param_vars"] = [
        {"name": pp.get("name", "") if isinstance(pp, dict) else pp, "strategy": "ctx"}
        for pp in (intf.get("request") or {}).get("path_params") or []
        if (pp.get("name", "") if isinstance(pp, dict) else pp) in produced
    ]
    # 路径参数已真实产出：重新生成断言，不再放宽业务拒绝码
    if intf["_path_param_vars"]:
        for st in steps:
            if st.get("_api_id") == intf.get("id", f"{intf['method']} {intf['full_path']}") \
                    and "prep" not in (st.get("tags") or []):
                st["assertions"] = _build_step(intf, "auto_token", registry, 0, role_to_auth_ref)["assertions"]
    return steps


def _mark_produced_path_params(interfaces: list[dict], steps: list[dict]) -> None:
    """多接口场景：标记哪些接口的路径参数已由前置步骤真实产出。

    已真实产出的路径参数不再放宽业务拒绝码（臆造 id 才需要放宽）。
    """
    produced = {p.get("produces_context", [{}])[0].get("for_param", "")
                for p in steps if "prep" in (p.get("tags") or [])}
    if not produced:
        return
    for intf in interfaces:
        if intf.get("_path_param_vars"):
            continue
        intf["_path_param_vars"] = [
            {"name": pp.get("name", "") if isinstance(pp, dict) else pp, "strategy": "ctx"}
            for pp in (intf.get("request") or {}).get("path_params") or []
            if (pp.get("name", "") if isinstance(pp, dict) else pp) in produced
        ]


def _build_single_interface_scenario(intf: dict, login_ep: str, registry: dict,
                                     use_covertable: bool = False) -> dict | None:
    scenario_id = (
        f"pairwise_{_sanitize_id(intf['controller'])}_"
        f"{intf['method'].lower()}_{_api_key(intf)}"
    )
    auth_flow = registry.get("auth_flow", {})
    # P0-1: logout/refresh 等端点虽在 /api/auth/** 下被 security permitAll，
    # 但实际需要 token。显式将其视为需要认证。
    path_lower = intf.get("full_path", "").lower()
    needs_auth = intf.get("auth_required") or any(p in path_lower for p in _AUTH_FORCE_PATHS)
    # P0-1: 同步更新接口的 auth_required，使 _build_step 能正确设置 auth_ref
    if needs_auth:
        intf["auth_required"] = True
    auth_token_name = "auto_token" if needs_auth and login_ep else ""

    roles = []
    role_to_auth_ref: dict[str, str] = {}
    variables = []
    # P0-1: 凭证变量始终声明（register/login 等无需认证的接口也会用到 username/password 等）
    variables.extend([
        {"name": "run_uuid", "value": "", "strategy": "uuid"},
        {"name": "test_username", "value": "test_${rand8}", "strategy": "literal"},
        {"name": "test_password", "value": "Test@1234", "strategy": "literal"},
    ])
    if auth_token_name:
        # P1-1/P1-2: 与主链路一致，继承 registry.auth_flow 并使用变量引用凭证
        login_method, login_path = _split_endpoint(auth_flow.get("login_endpoint", ""))
        token_jsonpath = "$." + (auth_flow.get("token_in_response") or "data.token")
        roles.append({
            "name": "default",
            "auth": {
                "strategy": "auto_login",
                "login_method": auth_flow.get("login_method") or login_method,
                "login_path": auth_flow.get("login_path") or login_path,
                "login_body": {"username": "${test_username}", "password": "${test_password}"},
                "token_extract": {"strategy": "jsonpath", "jsonpath": token_jsonpath},
                "credentials": {"username": "${test_username}", "password": "${test_password}"},
                "token_header": auth_flow.get("token_header") or "Authorization",
                "token_prefix": auth_flow.get("token_prefix", ""),
                "register_path": _split_endpoint(auth_flow.get("register_endpoint", ""))[1] if auth_flow.get("register_endpoint") else "",
            },
        })
        role_to_auth_ref["default"] = auth_token_name
        variables.append({"name": auth_token_name, "value": "", "strategy": "literal"})
        # P4-z: 为接口声明的额外角色（如 ADMIN）构建登录配置。
        # 资源前置创建接口（POST /api/admin/products）也声明了角色（ADMIN），
        # 必须一并注册，否则前置步骤用默认 USER token 调 ADMIN 接口 → 403 假失败。
        role_interfaces = [intf] + _find_resource_producers(registry, intf)
        roles, role_to_auth_ref = _build_extra_role_configs(
            auth_flow, role_interfaces, roles, role_to_auth_ref, login_method, login_path,
            token_jsonpath, auth_token_name, auth_flow.get("seed_users") or [],
        )

    path_params = intf["request"].get("path_params", [])
    declared = {pp.get("name", "") if isinstance(pp, dict) else pp for pp in path_params}
    for pp in path_params:
        pname = pp.get("name", "") if isinstance(pp, dict) else pp
        ptype = pp.get("type", "string") if isinstance(pp, dict) else "string"
        if pname:
            # P0-3: 路径参数不能是空字符串/空对象，否则路径不完整；用非空合法标量
            pval = _scalar_param_value(ptype)
            if pval == "":
                pval = "1"
            variables.append({"name": pname, "value": pval, "strategy": "literal"})
    # P0-3: 路径模板中的变量（如 /api/xxx/{id}/claim）可能未被 detector 识别为
    # path_params，仍需声明默认值，否则 ${id} 无法解析导致请求未发送。
    for pname in re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\}", intf.get("full_path", "")):
        if pname not in declared:
            variables.append({"name": pname, "value": "1", "strategy": "literal"})

    # P0-4: 使用 pairwise 组合生成多步骤（无足够参数时退化为单步骤）
    # D6：外键收口到 B 档真实数据时，fixture 在场景级统一声明（与主链路同口径）
    scenario_fixtures: list[dict] = []
    steps = _build_pairwise_steps(intf, registry, 0, role_to_auth_ref,
                                  fixtures_out=scenario_fixtures,
                                  use_covertable=use_covertable)
    # P0-1: 单接口场景同样需要前置注册，否则 auto_login 用未注册账号登录失败
    prep_steps = _build_prep_steps(auth_flow, [intf], registry)
    if prep_steps:
        steps = prep_steps + steps
    # P0-3: 资源归属类参数（xxxId 等）必须由前置步骤真实产出，
    # 否则用臆造 id 会命中"资源不属于当前用户/库存不足"等业务错误。
    steps = _inject_resource_prep(intf, steps, registry, role_to_auth_ref)

    scenario = {
        "scenario_id": scenario_id,
        "description": f"单接口成对覆盖 — {intf['method']} {intf['full_path']}",
        "priority": "P1",
        "tags": ["pairwise", intf["method"], _sanitize_id(intf["controller"])],
        "roles": roles,
        "variables": variables,
        "on_failure": "continue",
        "setup": {"db_cleanup_before": []},
        "teardown": {"db_cleanup_after": []},
        "steps": steps,
    }
    if scenario_fixtures:
        scenario["fixtures"] = scenario_fixtures
    return scenario


# ── Step 0.9: Breaking Change 感知（R9）──────────────────────────────

def load_breaking_changes(path: str | None) -> dict:
    """读取 impact-analyzer 的 diff_report.json，返回 R9 需要的视图。

    只做「可判定的修正」：剔除已删除接口 + 输出 Breaking Change 摘要供人工确认；
    字段级自动补默认值属推断行为，统一进入 clarifications 交由人工确认。
    """
    if not path or not os.path.isfile(path):
        return {}
    try:
        report = _load_json(path)
    except (OSError, ValueError) as exc:
        log.warning("diff_report 读取失败（跳过 Breaking Change 感知）: %s", exc)
        return {}
    removed_apis = {
        c.get("api") for c in (report.get("removed") or [])
        if isinstance(c, dict) and c.get("type") == "interface_removed" and c.get("api")
    }
    return {
        "path": path,
        "summary": report.get("summary") or {},
        "breaking": [c for c in (report.get("breaking_changes") or []) if isinstance(c, dict)],
        "major": [c for c in (report.get("major_changes") or []) if isinstance(c, dict)],
        "removed_apis": removed_apis,
    }


def _breaking_summary(breaking: dict) -> str:
    if not breaking:
        return "未提供 diff_report"
    summary = breaking.get("summary") or {}
    return (f"新增 {summary.get('added_interfaces', 0)} / "
            f"删除 {summary.get('removed_interfaces', 0)} / "
            f"变更 {summary.get('changed_interfaces', 0)} / "
            f"breaking {summary.get('breaking_changes', len(breaking.get('breaking') or []))}")


# ── Step 8: 建模说明 / 覆盖率缺口（R10 / R11）────────────────────────

def _scenario_steps(scenarios: list[dict]) -> list[dict]:
    return [st for sc in scenarios for st in (sc.get("steps") or [])
            if isinstance(st, dict)]


def _covered_api_ids(scenarios: list[dict]) -> set[str]:
    return {st.get("_api_id") for st in _scenario_steps(scenarios) if st.get("_api_id")}


def _covered_db_tables(scenarios: list[dict]) -> set[str]:
    return {da.get("table") for st in _scenario_steps(scenarios)
            for da in (st.get("db_asserts") or [])
            if isinstance(da, dict) and da.get("table")}


def _registry_tables(registry: dict) -> set[str]:
    return {op.get("table") for intf in (registry.get("interfaces") or [])
            for op in ((intf.get("db") or {}).get("tables_touched") or [])
            if isinstance(op, dict) and op.get("table")}


def _pct(covered: int, total: int) -> str:
    return f"{covered / total * 100:.1f}%" if total else "n/a"


def _scenario_edges(scenarios: list[dict]) -> set[tuple[str, str]]:
    """场景内相邻步骤的接口对（用于 ODG 边覆盖统计）。"""
    pairs: set[tuple[str, str]] = set()
    for sc in scenarios:
        ids = [st.get("_api_id") for st in (sc.get("steps") or [])
               if isinstance(st, dict) and st.get("_api_id")]
        pairs.update(zip(ids, ids[1:]))
    return pairs


def write_modeling_notes(out_dir: Path, registry: dict, odg: dict,
                         scenarios: list[dict], strategy: str,
                         breaking: dict) -> Path:
    """R10：建模说明（拓扑图 + 场景清单 + 变量流转 + Breaking Change 摘要）。"""
    covered = _covered_api_ids(scenarios)
    total = len(registry.get("interfaces") or [])
    ctx_refs = [(st.get("name"), c.get("ref")) for st in _scenario_steps(scenarios)
                for c in (st.get("consumes_context") or []) if isinstance(c, dict)]
    lines = [
        "# 场景建模说明",
        "",
        f"> 建模时间：{dt.datetime.now(dt.timezone.utc).isoformat()}",
        f"> 建模策略：{strategy}",
        f"> 产出场景数：{len(scenarios)}（覆盖接口 {len(covered)} / {total}）",
        f"> Breaking Change 感知：{_breaking_summary(breaking)}",
        "",
        "## 一、ODG 拓扑（最多展示 60 条边）",
        "",
        "```mermaid",
        "graph LR",
    ]
    edges = [e for e in (odg.get("edges") or []) if isinstance(e, dict)][:60]
    for idx, e in enumerate(edges):
        lines.append(f'  n{idx}a["{e.get("from", "")}"] --> n{idx}b["{e.get("to", "")}"]')
    if not edges:
        lines.append("  empty[无 ODG 边]")
    lines += ["```", "", "## 二、场景清单", "",
              "| 场景 | 优先级 | 步骤数 | 覆盖接口数 | DB 断言数 |",
              "|---|---|---|---|---|"]
    for sc in scenarios:
        steps = [st for st in (sc.get("steps") or []) if isinstance(st, dict)]
        apis = {st.get("_api_id") for st in steps if st.get("_api_id")}
        db_cnt = sum(len(st.get("db_asserts") or []) for st in steps)
        lines.append(f"| {sc.get('scenario_id', '')} | {sc.get('priority', '')} | "
                     f"{len(steps)} | {len(apis)} | {db_cnt} |")
    lines += ["", "## 三、变量流转（param_flows → ctx 引用）", ""]
    if ctx_refs:
        for step_name, ref in ctx_refs[:100]:
            lines.append(f"- `{step_name}` ← `{ref}`")
    else:
        lines.append("无跨接口变量注入。")
    lines += ["", "## 四、Breaking Change 摘要", ""]
    if breaking.get("breaking") or breaking.get("major"):
        lines += ["| 级别 | 类型 | 接口 | 说明 |", "|---|---|---|---|"]
        for level, items in (("breaking", breaking.get("breaking") or []),
                             ("major", breaking.get("major") or [])):
            for c in items[:100]:
                detail = c.get("field") or c.get("detail") or c.get("message") or ""
                lines.append(f"| {level} | {c.get('type', '')} | {c.get('api', '')} | {detail} |")
    else:
        lines.append("无 breaking / major 变更。")
    lines += ["", "## 五、证据说明", "",
              "- 本节场景由 ODG 拓扑 / CRUD 模板自动编排，定位为**补充覆盖**。",
              "- 业务验收以人工确认的 `flow_chains.yaml`（scenarios/flow）为准。",
              ""]
    path = out_dir / "modeling_notes.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_coverage_gap_report(out_dir: Path, registry: dict, odg: dict,
                              scenarios: list[dict]) -> Path:
    """R11：覆盖率缺口报告（接口 / DB 表 / HTTP method / ODG 边）。"""
    all_interfaces = registry.get("interfaces") or []
    covered_apis = _covered_api_ids(scenarios)
    # 去重：registry 可能含重复 id（多入口/合并产物），分母必须按唯一接口计
    all_api_ids = sorted({i.get("id") for i in all_interfaces if i.get("id")})
    uncovered_apis = [i for i in all_api_ids if i not in covered_apis]
    all_tables = _registry_tables(registry)
    covered_tables = _covered_db_tables(scenarios)
    uncovered_tables = sorted(all_tables - covered_tables)
    all_methods = {i.get("method", "").upper() for i in all_interfaces if i.get("method")}
    covered_methods = {st.get("method", "").upper() for st in _scenario_steps(scenarios)
                       if st.get("method")}
    odg_edges = {(e.get("from"), e.get("to")) for e in (odg.get("edges") or [])
                 if isinstance(e, dict)
                 and e.get("type") not in ("auth_required", "auth_flow")}
    covered_edges = _scenario_edges(scenarios)
    uncovered_edges = sorted(odg_edges - covered_edges)
    lines = [
        "# 覆盖率缺口报告",
        "",
        f"> 报告时间：{dt.datetime.now(dt.timezone.utc).isoformat()}",
        f"> 场景总数：{len(scenarios)}",
        f"> API 总数：{len(all_api_ids)}",
        f"> DB 表总数：{len(all_tables)}",
        "",
        "## 一、总体覆盖率",
        "",
        "| 维度 | 已覆盖 | 总计 | 覆盖率 |",
        "|---|---|---|---|",
        f"| 接口（ODG 节点） | {len(covered_apis & set(all_api_ids))} | "
        f"{len(all_api_ids)} | {_pct(len(covered_apis & set(all_api_ids)), len(all_api_ids))} |",
        f"| DB 表 | {len(covered_tables)} | {len(all_tables)} | "
        f"{_pct(len(covered_tables), len(all_tables))} |",
        f"| HTTP Method | {len(covered_methods)} | {len(all_methods)} | "
        f"{_pct(len(covered_methods), len(all_methods))} |",
        f"| ODG 数据依赖边（不含 auth 边） | {len(covered_edges & odg_edges)} | {len(odg_edges)} | "
        f"{_pct(len(covered_edges & odg_edges), len(odg_edges))} |",
        "",
        "## 二、未覆盖接口清单（最多 200 条）",
        "",
    ]
    if uncovered_apis:
        lines += ["| 接口 |", "|---|"]
        lines += [f"| {api_id} |" for api_id in uncovered_apis[:200]]
    else:
        lines.append("无缺口。")
    lines += ["", "## 三、未覆盖 DB 表清单", ""]
    lines += ([f"- `{t}`" for t in uncovered_tables[:200]] or ["无缺口。"])
    lines += ["", "## 四、ODG 未覆盖边（最多 200 条）", ""]
    lines += ([f"- {src} → {dst}" for src, dst in uncovered_edges[:200]] or ["无缺口。"])
    lines += ["", "## 五、反例缺口", "",
              "反例（exceptions[] → 反例 step）在 modeler 内生成；负向场景由 "
              "api-negative-scenario-modeler 负责，缺口见其报告。", ""]
    path = out_dir / "coverage_gap_report.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ── 主入口 ──────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="api-scenario-modeler v6")
    ap.add_argument("--registry", required=True, help="enriched_registry.json")
    ap.add_argument("--odg", required=True, help="odg.json")
    ap.add_argument("--diff-report", default=None, help="diff_report.json")
    ap.add_argument("--change-context", default=None, help="change_context.json")
    ap.add_argument("--strategy", default="auto", help="odg_topology|functional_binding|auto")
    ap.add_argument("--strict-functional-binding", action="store_true",
                    help="functional 模式：拒绝 Layer3（ODG 邻居推断）绑定，改为澄清项（默认采用）")
    ap.add_argument("--pairwise-use-covertable", action="store_true",
                    help="B3：pairwise 优先用 covertable 覆盖数组（需 pip install -e '.[pairwise]'；未装则自动回退）")
    ap.add_argument("--strict-redlines", dest="strict_redlines", action="store_true", default=True,
                    help="R12：质量红线命中一票否决项时返回 3（默认开启）")
    ap.add_argument("--no-strict-redlines", dest="strict_redlines", action="store_false",
                    help="R12 降级口：红线否决只记报告、不阻断（默认严格）")
    ap.add_argument("--user-stories", default=None, help="user_stories YAML (functional 模式)")
    ap.add_argument("--focus", default=None, help="聚焦接口 (glob 或逗号分隔)")
    ap.add_argument("--output", required=True, help="输出目录")
    # 4.4: SAINT LLM agent（可选增强，未配置 endpoint 时静默降级）
    ap.add_argument("--llm-agent", action="store_true",
                    help="4.4: 启用 SAINT LLM agent 语义增强（未配置 SAINT_LLM_ENDPOINT 时跳过）")
    ap.add_argument("--llm-endpoint", default=None, help="SAINT OpenAI 兼容 endpoint（覆盖环境变量）")
    ap.add_argument("--llm-model", default=None, help="SAINT 模型名（覆盖环境变量）")
    # 自动业务链（DDL 证据 producer 编多步骤链，默认开启；--no-auto-chain 关闭）
    ap.add_argument("--auto-chain", dest="auto_chain", action="store_true", default=True,
                    help="按 ODG DDL 资源族自动编多步骤业务链（默认开启，补充覆盖）")
    ap.add_argument("--no-auto-chain", dest="auto_chain", action="store_false",
                    help="关闭自动业务链场景生成")
    # flow 附加阶段（默认开启，只新增独立产物；--no-flow 关闭）
    ap.add_argument("--flow", dest="flow", action="store_true", default=True,
                    help="启用业务流程链附加阶段（默认开启）")
    ap.add_argument("--no-flow", dest="flow", action="store_false",
                    help="关闭 flow 附加阶段（既有产物保持不变）")
    ap.add_argument("--flow-chains", default=None, help="flow_chains.yaml 路径")
    ap.add_argument("--flow-target", default=None,
                    help="M1：目标接口（api_id 或 'METHOD /path'），反推依赖链生成 flow 场景"
                         "（默认关闭；不传则不生成反向链，产物不变）")
    ap.add_argument("--flow-publish", choices=["draft", "auto"], default="draft",
                    help="draft=只产草稿（默认）；auto=人工链直接发布到 scenarios/flow")
    ap.add_argument("--no-flow-candidates", dest="flow_candidates", action="store_false",
                    default=True, help="关闭资源生命周期候选链生成")
    ap.add_argument("--samples", default=None, help="样本目录/HAR（仅证据与样例）")
    ap.add_argument("--no-samples", dest="samples_enabled", action="store_false",
                    default=True, help="关闭样本自动发现")
    ap.add_argument("--flow-data", default=None, help="用户维护的 flow_data.yaml（只读）")
    ap.add_argument("--no-flow-data", dest="flow_data_enabled", action="store_false",
                    default=True, help="关闭 flow_data.yaml 读取")
    ap.add_argument("--flow-relations", default=None, help="flow_relations.json 关系资产（读写）")
    ap.add_argument("--no-flow-relations", dest="relations_enabled", action="store_false",
                    default=True, help="关闭关系资产读写")
    ap.add_argument("--flow-db", default=None, help="flow_db.yaml 只读 schema 配置")
    ap.add_argument("--no-sql-columns", dest="sql_columns", action="store_false",
                    default=True, help="关闭列级 SQL/ORM 解析（降级为表级）")
    ap.add_argument("--no-db-schema", dest="db_schema", action="store_false",
                    default=True, help="关闭 DB schema 校验（无 DSN 时本就跳过）")
    ap.add_argument("--no-flow-variants", dest="flow_variants", action="store_false",
                    default=True, help="关闭锚点/分支变体生成")
    ap.add_argument("--trial-env", default=None,
                    help="flow 试运行环境基址（如 http://127.0.0.1:8080，仅修 binding_failed）")
    ap.add_argument("--no-flow-events", dest="flow_events", action="store_false",
                    default=True, help="关闭 flow_generation_events.jsonl 输出")
    ap.add_argument("--implicit-rules", dest="implicit_rules", action="store_true",
                    default=True,
                    help="A3：用 registry.implicit_constraints 修正断言"
                         "（如逻辑删除表删除后应为「行仍在、标记置位」）。默认开启")
    ap.add_argument("--no-implicit-rules", dest="implicit_rules", action="store_false",
                    help="关闭隐式约束修正，恢复历史断言口径")
    ap.add_argument("--data-contract", dest="data_contract", action="store_true",
                    default=True,
                    help="D1~D6：请求取值按约束/枚举语义/唯一键/外键生成，并留痕值来源（默认开启）")
    ap.add_argument("--no-data-contract", dest="data_contract", action="store_false",
                    help="关闭数据契约生成，恢复历史取值口径（字段值为类型默认/语义猜测）")
    ap.add_argument("--fk-needs-input", dest="fk_needs_input", action="store_true",
                    default=False,
                    help="D6/D8：外键字段无证据可解析时不再回退类型默认值，改标 unresolved "
                         "交 needs_input 门控（该步默认不发送，需人工补数；默认关闭）")
    args = ap.parse_args()

    # 依赖门禁（rc=3）：导入期只记录标志，这里统一退出，避免导入方被 sys.exit 杀掉
    if not _DEPS_OK:
        log.error("依赖校验未通过，终止建模（rc=3）")
        return 3

    global _IMPLICIT_RULES, _DATA_CONTRACT, _FK_NEEDS_INPUT
    _IMPLICIT_RULES = args.implicit_rules
    _DATA_CONTRACT = args.data_contract
    _FK_NEEDS_INPUT = args.fk_needs_input
    # D6：仅在提供 --flow-db 且可 introspect 时加载外键映射；不可用则完全保持原行为
    if _DATA_CONTRACT and args.flow_db:
        try:
            from db_schema import introspect, load_db_config
            _schema = introspect(load_db_config(args.flow_db))
            if _schema.get("status") == "ok":
                for _tinfo in (_schema.get("tables") or {}).values():
                    for _fk in (_tinfo.get("fks") or []):
                        _col = str(_fk.get("column") or "").lower()
                        if _col and _col not in _DB_FK_MAP:
                            _DB_FK_MAP[_col] = {"ref_table": _fk.get("ref_table"),
                                                "ref_column": _fk.get("ref_column")}
                log.info("D6 外键映射：%d 列（来源 %s）", len(_DB_FK_MAP), args.flow_db)
        except Exception as exc:  # 结构读取失败不阻断生成
            log.warning("D6 外键映射加载失败（保持原取值口径）: %s", exc)

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    main_dir = out_dir / "scenarios" / "main"
    pairwise_dir = out_dir / "scenarios" / "pairwise"
    functional_dir = out_dir / "scenarios" / "functional"
    auto_chain_dir = out_dir / "scenarios" / "auto_chain"

    log.info("加载 enriched_registry.json")
    registry = _load_json(args.registry)
    log.info("  接口数: %d", len(registry["interfaces"]))

    log.info("加载 odg.json")
    odg = _load_json(args.odg)

    change_context = None
    if args.change_context and os.path.isfile(args.change_context):
        change_context = _load_json(args.change_context)

    log.info("Step 0: focus_apis 解析")
    focus_apis = parse_focus_apis(args.focus, change_context, registry)
    log.info("  focus_apis: %s", focus_apis if focus_apis else "全量")

    all_interfaces = registry["interfaces"]
    target_interfaces = filter_interfaces(all_interfaces, focus_apis)
    log.info("  目标接口: %d / %d", len(target_interfaces), len(all_interfaces))

    # R9：消费 diff_report.json —— 已删除接口不再建模；breaking 明细进入待澄清项
    breaking = load_breaking_changes(args.diff_report)
    if breaking:
        removed_apis = breaking.get("removed_apis") or set()
        if removed_apis:
            before = len(target_interfaces)
            target_interfaces = [i for i in target_interfaces if i.get("id") not in removed_apis]
            log.info("  R9 剔除已移除接口: %d 个（剩余 %d）",
                     before - len(target_interfaces), len(target_interfaces))
        log.info("  R9 Breaking Change: %s", _breaking_summary(breaking))

    log.info("Step 0.7: strategy 自动选择")
    stories = parse_user_stories(args.user_stories)
    strategy = decide_strategy(args.strategy, args.user_stories, focus_apis)
    log.info("  strategy = %s  user_stories = %d 条", strategy, len(stories))

    written = []
    generated_scenarios: list[dict] = []
    functional_report: dict = {"summary": {}, "stories": [], "clarifications": []}

    if strategy in ("odg_topology", "auto"):
        log.info("策略 odg_topology: 生成主链路场景")
        scenarios = generate_odg_topology_scenario(target_interfaces, odg, registry)
        # 4.4: SAINT LLM agent 语义增强（可选，未配置 endpoint 时跳过）
        if args.llm_agent:
            from saint_agent import SaintAgent
            agent = SaintAgent(args.llm_endpoint, model=args.llm_model)
            if agent.available:
                log.info("SAINT LLM agent 增强 %d 个场景", len(scenarios))
                scenarios = agent.enhance_scenarios(scenarios, registry)
            else:
                log.info("SAINT LLM 未配置（endpoint 为空）→ 跳过增强")
        for sc in scenarios:
            main_dir.mkdir(parents=True, exist_ok=True)
            fp = main_dir / f"{sc['scenario_id']}.yaml"
            _save_yaml(str(fp), sc)
            written.append(fp)
            log.info("  ✓ %s", fp.name)
        generated_scenarios.extend(scenarios)

    if strategy == "functional_binding" or (strategy == "auto" and stories):
        log.info("策略 functional_binding: 生成功能场景")
        scenarios, functional_report = generate_functional_scenarios(
            stories, registry, odg, source_path=args.user_stories or "",
            strict_binding=args.strict_functional_binding)
        for sc in scenarios:
            functional_dir.mkdir(parents=True, exist_ok=True)
            fp = functional_dir / f"{sc['scenario_id']}.yaml"
            _save_yaml(str(fp), sc)
            written.append(fp)
            log.info("  ✓ %s", fp.name)
        generated_scenarios.extend(scenarios)
        # _story_index.yaml：story → 场景 → evidence 分布索引（runner 侧按 _ 前缀跳过）
        if functional_report["stories"]:
            functional_dir.mkdir(parents=True, exist_ok=True)
            _save_yaml(str(functional_dir / "_story_index.yaml"), {
                "strategy": "functional_binding",
                "source": os.path.basename(args.user_stories or ""),
                "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "summary": functional_report["summary"],
                "stories": functional_report["stories"],
            })
            log.info("  ✓ _story_index.yaml（%d 条 story / 生成 %d）",
                     functional_report["summary"].get("stories", 0),
                     functional_report["summary"].get("generated", 0))

    log.info("Step 5: Pairwise 单接口场景")
    pairwise = generate_pairwise_scenarios(target_interfaces, registry, odg,
                                           use_covertable=args.pairwise_use_covertable)
    for sc in pairwise:
        pairwise_dir.mkdir(parents=True, exist_ok=True)
        fp = pairwise_dir / f"{sc['scenario_id']}.yaml"
        _save_yaml(str(fp), sc)
        written.append(fp)
    generated_scenarios.extend(pairwise)
    log.info("  ✓ %d 个 pairwise 场景", len(pairwise))

    # 自动业务链：按 ODG DDL 资源族把同表 producer 编成多步骤链（补充覆盖）
    if getattr(args, "auto_chain", True):
        auto_chains = generate_auto_business_chains(target_interfaces, odg, registry)
        for sc in auto_chains:
            auto_chain_dir.mkdir(parents=True, exist_ok=True)
            fp = auto_chain_dir / f"{sc['scenario_id']}.yaml"
            _save_yaml(str(fp), sc)
            written.append(fp)
        generated_scenarios.extend(auto_chains)
        log.info("  ✓ %d 个自动业务链场景（DDL 证据，补充覆盖）", len(auto_chains))

    # P1-9: path_inference 级幻影表只进 clarifications，不生成 DB 断言
    phantom: list[tuple[str, str]] = []
    seen_phantom: set[tuple[str, str]] = set()
    for intf in all_interfaces:
        for op in intf.get("db", {}).get("tables_touched", []):
            if not isinstance(op, dict) or op.get("via") != "path_inference":
                continue
            key = (op.get("table", ""), intf["id"])
            if key not in seen_phantom:
                seen_phantom.add(key)
                phantom.append(key)
    clarification_lines = ["# Clarifications", ""]
    if functional_report.get("clarifications"):
        clarification_lines.append("## functional_binding（user_stories 绑定待澄清）")
        clarification_lines.append("")
        clarification_lines.extend(functional_report["clarifications"])
    if phantom:
        clarification_lines.append("")
        clarification_lines.append("## 表名来源为 path_inference（未生成 DB 断言）")
        clarification_lines.append("")
        for table, api_id in phantom[:200]:
            clarification_lines.append(f"- `{table}` ← {api_id}（路径推断，需人工确认表名）")
    if breaking.get("breaking") or breaking.get("major"):
        clarification_lines.append("")
        clarification_lines.append("## Breaking Change（来自 diff_report，需人工确认影响）")
        clarification_lines.append("")
        for c in (breaking.get("breaking") or [])[:100]:
            detail = c.get("field") or c.get("detail") or c.get("message") or ""
            clarification_lines.append(
                f"- 🔴 `{c.get('type', '')}` {c.get('api', '')} {detail}".rstrip())
        for c in (breaking.get("major") or [])[:100]:
            detail = c.get("field") or c.get("detail") or c.get("message") or ""
            clarification_lines.append(
                f"- 🟧 `{c.get('type', '')}` {c.get('api', '')} {detail}".rstrip())
    if len(clarification_lines) == 2:
        clarification_lines.append("无待澄清项。")
    (out_dir / "clarifications.md").write_text("\n".join(clarification_lines) + "\n", encoding="utf-8")

    # R10 / R11：建模说明与覆盖率缺口报告（失败不阻断主流程）
    try:
        notes_path = write_modeling_notes(out_dir, registry, odg,
                                          generated_scenarios, strategy, breaking)
        gap_path = write_coverage_gap_report(out_dir, registry, odg, generated_scenarios)
        log.info("  ✓ %s / %s", notes_path.name, gap_path.name)
    except Exception as exc:  # 非阻断辅助产物：失败只告警
        log.warning("modeling_notes / coverage_gap_report 生成失败（不影响场景产物）: %s", exc)

    # flow 附加阶段：默认开启，只写独立目录；任何失败静默降级，不影响主流程与退出码。
    if args.flow:
        try:
            from flow_stage import run_flow_stage
            flow_plan = run_flow_stage(
                registry, odg, out_dir,
                chains_path=args.flow_chains,
                publish=args.flow_publish,
                candidates_enabled=args.flow_candidates,
                samples_paths=(args.samples,),
                flow_data_path=args.flow_data,
                relations_path=args.flow_relations,
                variants_enabled=args.flow_variants,
                db_config_path=args.flow_db,
                trial_env=args.trial_env,
                events_enabled=args.flow_events,
                samples_enabled=args.samples_enabled,
                flow_data_enabled=args.flow_data_enabled,
                relations_enabled=args.relations_enabled,
                sql_columns_enabled=args.sql_columns,
                db_schema_enabled=args.db_schema,
                target_ref=args.flow_target,
                change_context=change_context,
            )
            log.info("✓ flow 阶段: %s", flow_plan.get("summary"))
        except Exception as exc:  # 非阻断辅助能力：失败无感
            log.warning("flow 阶段失败（已降级，不影响既有流程）: %s", exc)

    # R12：质量红线可执行自检（审查 10.4「7 类自检没有执行代码」）。
    # 必须在 flow 阶段之后执行：scenario_roles.business_acceptance.ready 依据
    # scenarios/flow/ 下已发布的链判定，先跑会把人工确认链误报为「无业务验收链」。
    # 只检查自动生成的场景（generated_scenarios），人工链不纳入补充覆盖计数。
    # 默认产出报告 + modeling_notes 摘要；--strict-redlines 命中一票否决项才阻断。
    _redlines_veto = 0
    try:
        from quality_redlines import run_quality_redlines, summary_lines
        _rl = run_quality_redlines(generated_scenarios, registry, odg, out_dir,
                                   breaking=breaking, strict=args.strict_redlines)
        try:
            with (out_dir / "modeling_notes.md").open("a", encoding="utf-8") as _f:
                _f.write("\n".join(summary_lines(_rl)))
        except OSError as exc:
            log.warning("红线摘要写入 modeling_notes 失败（不影响自检结果）: %s", exc)
        _redlines_veto = len(_rl["veto"])
        log.info("R12 质量红线：error=%d warning=%d veto=%d（详见 quality_redlines.json）",
                 _rl["counts"]["error"], _rl["counts"]["warning"], _redlines_veto)
    except Exception as exc:
        log.warning("质量红线自检失败（降级，不影响场景产物）: %s", exc)

    if _redlines_veto and args.strict_redlines:
        log.error("R12 strict-redlines：命中 %d 项一票否决，拒绝交付 runner（返回 3）",
                  _redlines_veto)
        return 3

    log.info("✓ 共产出 %d 个 scenario YAML", len(written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
