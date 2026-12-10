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
log = logging.getLogger("modeler")

# 语义上必然需要认证的端点（即使安全配置声明 permitAll）：登出/刷新/当前用户
_AUTH_FORCE_PATHS = ("/logout", "/refresh", "/me")

# 环境依赖校验：bootstrap 位于 api-test-pipeline/（编排层），子项目单独运行也引用之。
try:
    _root = Path(__file__).resolve().parent.parent.parent  # API 根
    sys.path.insert(0, str(_root / "api-test-pipeline"))
    from bootstrap import ensure_deps
    if not ensure_deps():
        log.error("核心依赖缺失且自动安装失败，请手动安装：pip install PyYAML")
        sys.exit(3)
except ImportError:
    log.error("bootstrap 缺失，无法校验依赖；请确认 api-test-pipeline 包含 bootstrap.py")

# P0-4: 引入 pairwise 组合生成器
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from pairwise import generate_pairwise, load_params_from_registry
except ImportError:
    generate_pairwise = None
    load_params_from_registry = None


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

def parse_focus_apis(focus_arg: str | None, change_context: dict | None, registry: dict) -> list[str] | None:
    if focus_arg:
        if os.path.isfile(focus_arg):
            with open(focus_arg, encoding="utf-8") as f:
                raw = yaml.safe_load(f) or []
            if isinstance(raw, list):
                return raw
        if "," in focus_arg:
            return [f.strip() for f in focus_arg.split(",") if f.strip()]
        ids = [i["id"] for i in registry["interfaces"] if re.match(focus_arg, i["id"])]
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
    matched = []
    for i in interfaces:
        if i["id"] in focus_set:
            matched.append(i)
            continue
        for pat in focus_apis:
            if re.search(pat, i["id"]):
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
        scenarios.append(sc)

    if not scenarios and auth_intfs:
        return []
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


def _guess_response_field(consumer_param: str, response_field: str) -> str:
    """P0-7: 根据 consumer 参数名推断更可能的响应字段（如 addressId → data.id）。"""
    if not consumer_param:
        return ""
    prefix = response_field.rsplit(".", 1)[0] if "." in response_field else "data"
    cp = consumer_param.lower()
    if cp.endswith("id") and cp != "id":
        return f"{prefix}.id"
    return ""


def _replace_param_in_step(step: dict, param_name: str, ref_expr: str) -> bool:
    replaced = False
    path = step.get("path", "")
    dollar_placeholder = "${" + param_name + "}"
    bare_placeholder = "{" + param_name + "}"
    if dollar_placeholder in path:
        step["path"] = path.replace(dollar_placeholder, ref_expr)
        replaced = True
    elif bare_placeholder in path:
        step["path"] = path.replace(bare_placeholder, ref_expr)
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
                          resource_prep: bool = True) -> dict:
    auth_flow = registry.get("auth_flow", {})
    auth_intfs = [i for i in interfaces if not i.get("auth_required")]
    protected_intfs = [i for i in interfaces if i.get("auth_required")]
    has_auth = bool(auth_flow.get("login_endpoint") or auth_intfs)
    # 前置注册步骤（无验证码的 register 接口）；存在时 codegen 不再重复注册
    prep_steps = _build_prep_steps(auth_flow, interfaces, registry)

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
    for idx, intf in enumerate(interfaces):
        # P0-1: logout/refresh 等端点虽被 security permitAll，但实际需要 token
        if any(p in intf.get("full_path", "").lower() for p in _AUTH_FORCE_PATHS):
            intf["auth_required"] = True
        step = _build_step(intf, auth_token_name, registry, idx, role_to_auth_ref)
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


def _build_step(intf: dict, auth_token_name: str, registry: dict, idx: int,
                role_to_auth_ref: dict[str, str] | None = None) -> dict:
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
    if query_params:
        query = {}
        for qp in query_params:
            qname = qp.get("name", "") if isinstance(qp, dict) else qp
            qtype = qp.get("type", "string") if isinstance(qp, dict) else "string"
            query[qname] = _default_val_for_type(qtype)
        req["query"] = query

    # GET/HEAD/DELETE 不带 body；只有写方法且检测到 body 参数才生成
    if intf["method"].upper() in ("POST", "PUT", "PATCH") and body_type and body_type not in ("void", "Void", ""):
        req["body"] = _build_default_body(intf)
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
    if detected and not is_binary_response:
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
                db_asserts.append({
                    "table": tbl, "operator": "not_exists",
                    "where": where_clause,
                    "confidence": confidence,
                    "description": f"验证 {tbl} 表记录已删除",
                })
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


def _build_default_body(intf: dict) -> dict:
    """根据接口 request.body_fields 构建请求体；无 DTO 字段时退化为占位体。"""
    body = {}
    request = intf.get("request") or {}
    body_fields = request.get("body_fields") or []
    path_params = request.get("path_params", [])
    query_params = request.get("query_params", [])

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
        if enum_values:
            body[fname] = enum_values[0]
            enum_fields.add(fname)
        else:
            body[fname] = _default_val_for_type(ftype)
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
    for k, v in list(body.items()):
        # P4-y: 枚举派生字段保留第一个枚举常量（如 status=ON_SALE），
        # 不能被字符串语义默认值覆盖成 test${rand4}（那会触发 JSON 解析/枚举校验失败）。
        if k in enum_fields:
            continue
        kl = k.lower()
        if kl in _credential_map:
            body[k] = _credential_map[kl]
        elif kl in _field_defaults:
            body[k] = _field_defaults[kl]
        elif isinstance(v, str):
            for pat, dv in _semantic_defaults:
                if pat.search(kl):
                    body[k] = dv
                    break
            else:
                body[k] = "test" + "${rand4}"

    # P0-3: 数组字段（如 xxx.items）默认为空列表会触发 @NotEmpty 校验失败。
    # 优先按嵌套 DTO 的 item_fields 生成元素；否则把同 body 中的标量字段收进元素。
    for k, v in list(body.items()):
        if not isinstance(v, list) or len(v) != 0:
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

    return body


# ── Step 4: functional_binding 策略 ──────────────────────────────────

def generate_functional_scenarios(stories: list[dict], registry: dict, odg: dict) -> list[dict]:
    scenarios = []
    all_intfs = registry["interfaces"]
    for story in stories:
        scenario = _match_story_to_scenario(story, all_intfs, odg, registry)
        if scenario:
            scenarios.append(scenario)
    return scenarios


def _match_story_to_scenario(story: dict, all_intfs: list[dict], odg: dict, registry: dict) -> dict | None:
    sid = story.get("id") or story.get("story_id") or f"story_{abs(hash(json.dumps(story, ensure_ascii=False))) % 100000}"
    title = story.get("title") or story.get("name") or story.get("description") or sid
    steps_def = story.get("steps", [])
    priority = story.get("priority", "P1")

    selected_intfs = []
    seen_ids = set()
    for sd in steps_def:
        entity = sd.get("entity") or sd.get("resource") or ""
        action = sd.get("action") or ""
        matches = _find_matching_intf(entity, action, all_intfs)
        for m in matches:
            if m["id"] not in seen_ids:
                selected_intfs.append(m)
                seen_ids.add(m["id"])

    if not selected_intfs:
        log.warning("  user_story '%s' 未匹配到任何接口 → 跳过", title)
        return None

    return _build_scenario_yaml(
        scenario_id=f"story_{_sanitize_id(sid)}",
        description=f"功能场景: {title}",
        priority=priority,
        tags=["functional", priority, _sanitize_id(sid)],
        interfaces=selected_intfs,
        registry=registry,
        odg=odg,
    )


def _find_matching_intf(entity: str, action: str, all_intfs: list[dict]) -> list[dict]:
    if not entity and not action:
        return []
    entity_lower = entity.lower() if entity else ""
    action_lower = action.lower() if action else ""
    method_map = {
        "create": "POST", "add": "POST", "register": "POST", "login": "POST",
        "read": "GET", "get": "GET", "list": "GET", "query": "GET", "search": "GET",
        "update": "PUT", "edit": "PUT", "modify": "PUT",
        "delete": "DELETE", "remove": "DELETE",
    }
    http_method = method_map.get(action_lower) if action_lower else None

    candidates = []
    for i in all_intfs:
        path_lower = i["full_path"].lower()
        entity_match = (entity_lower and entity_lower in path_lower) or (not entity_lower)
        method_match = (http_method and i["method"] == http_method) or (not http_method)
        if entity_match and method_match:
            candidates.append(i)
    return candidates


# ── Step 5: Pairwise 单接口场景 ───────────────────────────────────────

def generate_pairwise_scenarios(interfaces: list[dict], registry: dict, odg: dict) -> list[dict]:
    """P0-4: 为每个接口生成 pairwise 组合场景（多参数时生成最小覆盖集）。"""
    scenarios = []
    auth_flow = registry.get("auth_flow", {})
    auth_required_login = auth_flow.get("login_endpoint", "")

    for intf in interfaces:
        scenario = _build_single_interface_scenario(intf, auth_required_login, registry)
        if scenario:
            scenarios.append(scenario)
    return scenarios


def _build_pairwise_steps(intf: dict, registry: dict, idx_offset: int = 0,
                          role_to_auth_ref: dict[str, str] | None = None) -> list[dict]:
    """P0-4: 用 pairwise 组合生成多个步骤；无足够参数时返回单步骤。"""
    steps = []
    params = None
    if load_params_from_registry and generate_pairwise:
        params = load_params_from_registry(intf)
    if params and generate_pairwise:
        try:
            combos = generate_pairwise(params)
        except ValueError:
            combos = []
        for ci, combo in enumerate(combos[:20]):  # 限制每个接口最多 20 个组合
            step = _build_step(intf, "auto_token", registry, idx_offset + ci, role_to_auth_ref)
            # 将 pairwise 组合值注入 body / query
            body = step.get("request", {}).get("body")
            if isinstance(body, dict):
                for k, v in combo.items():
                    if k in body:
                        body[k] = v
                    else:
                        body[k] = v
            step["name"] = f"{intf['controller'].lower()}_{intf['method'].lower()}_pw{ci}"
            step["description"] = f"[pairwise] {intf['method']} {intf['full_path']} combo={combo}"
            step["tags"] = (step.get("tags") or []) + ["pairwise"]
            steps.append(step)
    if not steps:
        steps.append(_build_step(intf, "auto_token", registry, idx_offset, role_to_auth_ref))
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
                stem = param[:-2].lower()
                producer = next(
                    (p for p in producers
                     if _flow_entity(p.get("full_path", "")) in (stem, stem + "s", stem + "es")),
                    None,
                )
                if not producer:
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


def _build_single_interface_scenario(intf: dict, login_ep: str, registry: dict) -> dict | None:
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
            # P0-3: 路径参数不能是空字符串，否则路径不完整；用非空默认值
            pval = _default_val_for_type(ptype)
            if pval == "":
                pval = "1" if ptype in ("integer", "int", "long", "number") else "test"
            variables.append({"name": pname, "value": pval, "strategy": "literal"})
    # P0-3: 路径模板中的变量（如 /api/xxx/{id}/claim）可能未被 detector 识别为
    # path_params，仍需声明默认值，否则 ${id} 无法解析导致请求未发送。
    for pname in re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\}", intf.get("full_path", "")):
        if pname not in declared:
            variables.append({"name": pname, "value": "1", "strategy": "literal"})

    # P0-4: 使用 pairwise 组合生成多步骤（无足够参数时退化为单步骤）
    steps = _build_pairwise_steps(intf, registry, 0, role_to_auth_ref)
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
    return scenario


# ── 主入口 ──────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="api-scenario-modeler v6")
    ap.add_argument("--registry", required=True, help="enriched_registry.json")
    ap.add_argument("--odg", required=True, help="odg.json")
    ap.add_argument("--diff-report", default=None, help="diff_report.json")
    ap.add_argument("--change-context", default=None, help="change_context.json")
    ap.add_argument("--strategy", default="auto", help="odg_topology|functional_binding|auto")
    ap.add_argument("--user-stories", default=None, help="user_stories YAML (functional 模式)")
    ap.add_argument("--focus", default=None, help="聚焦接口 (glob 或逗号分隔)")
    ap.add_argument("--output", required=True, help="输出目录")
    # 4.4: SAINT LLM agent（可选增强，未配置 endpoint 时静默降级）
    ap.add_argument("--llm-agent", action="store_true",
                    help="4.4: 启用 SAINT LLM agent 语义增强（未配置 SAINT_LLM_ENDPOINT 时跳过）")
    ap.add_argument("--llm-endpoint", default=None, help="SAINT OpenAI 兼容 endpoint（覆盖环境变量）")
    ap.add_argument("--llm-model", default=None, help="SAINT 模型名（覆盖环境变量）")
    # flow 附加阶段（默认开启，只新增独立产物；--no-flow 关闭）
    ap.add_argument("--flow", dest="flow", action="store_true", default=True,
                    help="启用业务流程链附加阶段（默认开启）")
    ap.add_argument("--no-flow", dest="flow", action="store_false",
                    help="关闭 flow 附加阶段（既有产物保持不变）")
    ap.add_argument("--flow-chains", default=None, help="flow_chains.yaml 路径")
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
    args = ap.parse_args()

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    main_dir = out_dir / "scenarios" / "main"
    pairwise_dir = out_dir / "scenarios" / "pairwise"
    functional_dir = out_dir / "scenarios" / "functional"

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

    log.info("Step 0.7: strategy 自动选择")
    stories = parse_user_stories(args.user_stories)
    strategy = decide_strategy(args.strategy, args.user_stories, focus_apis)
    log.info("  strategy = %s  user_stories = %d 条", strategy, len(stories))

    written = []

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

    if strategy == "functional_binding" or (strategy == "auto" and stories):
        log.info("策略 functional_binding: 生成功能场景")
        scenarios = generate_functional_scenarios(stories, registry, odg)
        for sc in scenarios:
            functional_dir.mkdir(parents=True, exist_ok=True)
            fp = functional_dir / f"{sc['scenario_id']}.yaml"
            _save_yaml(str(fp), sc)
            written.append(fp)
            log.info("  ✓ %s", fp.name)

    log.info("Step 5: Pairwise 单接口场景")
    pairwise = generate_pairwise_scenarios(target_interfaces, registry, odg)
    for sc in pairwise:
        pairwise_dir.mkdir(parents=True, exist_ok=True)
        fp = pairwise_dir / f"{sc['scenario_id']}.yaml"
        _save_yaml(str(fp), sc)
        written.append(fp)
    log.info("  ✓ %d 个 pairwise 场景", len(pairwise))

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
    if phantom:
        clarification_lines.append("## 表名来源为 path_inference（未生成 DB 断言）")
        clarification_lines.append("")
        for table, api_id in phantom[:200]:
            clarification_lines.append(f"- `{table}` ← {api_id}（路径推断，需人工确认表名）")
    else:
        clarification_lines.append("无待澄清项。")
    (out_dir / "clarifications.md").write_text("\n".join(clarification_lines) + "\n", encoding="utf-8")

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
                change_context=change_context,
            )
            log.info("✓ flow 阶段: %s", flow_plan.get("summary"))
        except Exception as exc:  # 非阻断辅助能力：失败无感
            log.warning("flow 阶段失败（已降级，不影响既有流程）: %s", exc)

    log.info("✓ 共产出 %d 个 scenario YAML", len(written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
