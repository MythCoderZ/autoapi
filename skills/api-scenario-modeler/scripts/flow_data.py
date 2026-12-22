#!/usr/bin/env python3
"""flow_data — 样本供给与人工数据读取（P0）。

只读：不生成接口、不改写 registry、不回写用户维护的 flow_data.yaml。
样本仅作参数绑定证据与取值参考；HAR 仍遵守“仅证据”约束。
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import yaml

from flow_chain import normalize_path, split_endpoint

log = logging.getLogger("flow_data")

MAX_SAMPLES = 500


def singular_key(token: str) -> str:
    """轻量单数化（表名/实体名归一），替代 `rstrip("s")` 的多 s 误删。

    `status` / `class` / `address` 这类词尾的 s 不属于复数，必须原样保留；
    仅处理常见复数后缀（ies / ses / xes / ches / shes / 单个 s）。
    """
    t = (token or "").lower()
    if not t:
        return t
    if t.endswith("ies") and len(t) > 3:
        return t[:-3] + "y"
    if t.endswith(("ses", "xes", "ches", "shes")):
        return t[:-2]
    if t.endswith("s") and not t.endswith(("ss", "us", "is")) and len(t) > 1:
        return t[:-1]
    return t

# ── P1-10：复用执行器的统一脱敏规则（engine/redact.py），避免复制规则漂移 ──
_REDACT_MOD = None


def _redactor():
    """惰性导入 api-scenario-runner 的 engine.redact；不可用时返回 None（降级不阻断）。"""
    global _REDACT_MOD
    if _REDACT_MOD is not None:
        return _REDACT_MOD or None
    try:
        import sys
        runner_scripts = Path(__file__).resolve().parents[2] / "api-scenario-runner" / "scripts"
        if str(runner_scripts) not in sys.path:
            sys.path.insert(0, str(runner_scripts))
        from engine import redact as _r  # type: ignore
        _REDACT_MOD = _r
    except Exception:  # 缺少依赖时静默降级
        _REDACT_MOD = False
    return _REDACT_MOD or None


def _redact_value(value: Any) -> Any:
    r = _redactor()
    if r is None or value is None:
        return value
    if isinstance(value, (dict, list)):
        return r.redact_payload(value)
    if isinstance(value, str):
        return r.redact_text(value)
    return value


def _sanitize_sample(sample: dict) -> dict:
    """落盘/传递前统一脱敏 request.query/body 与 response。"""
    if _redactor() is None:
        return sample
    req = sample.get("request") if isinstance(sample.get("request"), dict) else {}
    return {
        **sample,
        "request": {
            **req,
            "body": _redact_value(req.get("body")),
            "query": _redact_value(req.get("query") or {}),
        },
        "response": _redact_value(sample.get("response")),
    }

# 只读数据解析预算（与方案 §8.11 第 9 条一致）
DB_QUERY_BUDGET = 50
DB_ROW_LIMIT = 20
DB_TIMEOUT_S = 3

_SECRET_HINTS = ("password", "secret", "token", "credential", "privatekey",
                 "accesskey", "apikey", "signature")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _api_key(method: str, path: str) -> str:
    # 真实流量里的数字 id 归一为 {param}，才能与接口路径模板对齐
    concrete = re.sub(r"/\d+(?=/|$)", "/{param}", str(path or ""))
    return f"{str(method).upper()} {normalize_path(concrete)}"


def _body_text(har_content: dict | None) -> Any:
    if not isinstance(har_content, dict):
        return None
    text = har_content.get("text")
    if text is None:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def _sample_from_entry(entry: dict) -> dict | None:
    req = entry.get("request") or {}
    resp = entry.get("response") or {}
    method = str(req.get("method") or "").upper()
    url = str(req.get("url") or "")
    if not method or not url:
        return None
    path = urlsplit(url).path or "/"
    query = {q.get("name"): q.get("value")
             for q in (req.get("queryString") or []) if q.get("name")}
    body = _body_text(req.get("postData"))
    return _sanitize_sample({
        "sample_id": entry.get("startedDateTime") or _api_key(method, path),
        "method": method,
        "path": path,
        "status_code": (resp.get("status") if isinstance(resp, dict) else None),
        "request": {"body": body, "query": query},
        "response": _body_text(resp.get("content")) if isinstance(resp, dict) else None,
    })


def _load_har(path: Path, samples: dict) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("HAR 读取失败 %s: %s", path, exc)
        return
    entries = ((data.get("log") or {}).get("entries") or []) if isinstance(data, dict) else []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sample = _sample_from_entry(entry)
        if sample:
            samples.setdefault(_api_key(sample["method"], sample["path"]), sample)


def _load_json(path: Path, samples: dict) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("样本读取失败 %s: %s", path, exc)
        return
    rows: list[dict] = []
    if isinstance(data, list):
        rows = [r for r in data if isinstance(r, dict)]
    elif isinstance(data, dict) and isinstance(data.get("samples"), list):
        rows = [r for r in data["samples"] if isinstance(r, dict)]
    elif isinstance(data, dict):
        for key, val in data.items():
            if isinstance(val, dict):
                rows.append({**val, "api": val.get("api") or key})
    for row in rows:
        ref = row.get("api") or row.get("api_id")
        method, path = split_endpoint(ref) if ref else (
            str(row.get("method") or "").upper(), str(row.get("path") or "")
        )
        if not method or not path:
            continue
        samples.setdefault(_api_key(method, path), _sanitize_sample({
            "sample_id": row.get("sample_id") or path,
            "method": method,
            "path": path,
            "status_code": row.get("status_code"),
            "request": row.get("request") or {"body": row.get("request_body"),
                                              "query": row.get("request_query") or {}},
            "response": row.get("response") or row.get("response_body"),
        }))


def load_samples(*paths: str | None) -> dict[str, dict]:
    """扫描样本目录/文件；不存在或解析失败返回空字典（静默降级）。"""
    samples: dict[str, dict] = {}
    seen_files: set[Path] = set()
    for raw in paths:
        if not raw:
            continue
        p = Path(raw)
        if p.is_file():
            files = [p]
        elif p.is_dir():
            files = sorted(list(p.glob("*.har")) + list(p.glob("*.json")))
        else:
            continue
        for fp in files[:MAX_SAMPLES]:
            rp = fp.resolve()
            if rp in seen_files:
                continue
            seen_files.add(rp)
            if fp.suffix.lower() == ".har":
                _load_har(fp, samples)
            elif fp.suffix.lower() == ".json":
                _load_json(fp, samples)
    return samples


def sample_for(samples: dict[str, dict] | None, method: str, path: str) -> dict | None:
    if not samples:
        return None
    return samples.get(_api_key(method, path))


def load_har_sequences(*paths: str | None, limit: int = 10) -> list[dict]:
    """从 HAR 提取真实调用顺序（P2 候选链顺序证据，draft 使用）。"""
    sequences: list[dict] = []
    seen_files: set[Path] = set()
    for raw in paths:
        if not raw:
            continue
        p = Path(raw)
        files = [p] if p.is_file() else (sorted(p.glob("*.har")) if p.is_dir() else [])
        for fp in files:
            rp = fp.resolve()
            if rp in seen_files or fp.suffix.lower() != ".har":
                continue
            seen_files.add(rp)
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            entries = ((data.get("log") or {}).get("entries") or []) if isinstance(data, dict) else []
            entries = [e for e in entries if isinstance(e, dict)]
            entries.sort(key=lambda e: str(e.get("startedDateTime") or ""))
            apis: list[str] = []
            for entry in entries:
                s = _sample_from_entry(entry)
                if not s:
                    continue
                key = _api_key(s["method"], s["path"])
                if not apis or apis[-1] != key:
                    apis.append(key)
            if len(apis) >= 2:
                sequences.append({"source": fp.name, "apis": apis[:12]})
            if len(sequences) >= limit:
                return sequences
    return sequences


_FLOW_DATA_CACHE: dict[str, tuple[int, int, dict]] = {}


def load_flow_data(path: str | None) -> dict[str, Any]:
    """读取用户维护的 flow_data.yaml（只读，不回写）。

    P2：按 (绝对路径, mtime, size) 缓存解析结果，避免每个请求/每个接口都重读 YAML；
    返回深拷贝，防止调用方修改污染缓存。
    """
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        stat = p.stat()
    except OSError:
        return {}
    key = str(p.resolve())
    cached = _FLOW_DATA_CACHE.get(key)
    # 用纳秒 mtime：同 size 的快速改写（如 42→43）在秒级/浮点 mtime 下会被误判为缓存命中
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return copy.deepcopy(cached[2])
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        log.warning("flow_data 读取失败 %s: %s", path, exc)
        return {}
    if not isinstance(raw, dict):
        return {}
    values = raw.get("values")
    data = values if isinstance(values, dict) else {
        k: v for k, v in raw.items() if k not in ("version", "user_input_required")}
    _FLOW_DATA_CACHE[key] = (stat.st_mtime_ns, stat.st_size, data)
    return copy.deepcopy(data)


# ── 只读数据解析（flow_db.yaml 模板 / 代码枚举 / 样本） ──────────────────────
# 只执行 SELECT；不写库、不猜表名；超预算即截断并记录。

def _fp(value: Any) -> str:
    return "fp:" + hashlib.sha1(str(value).encode("utf-8")).hexdigest()[:8]


def _field_names(intf: dict, section: str) -> list[str]:
    names: list[str] = []
    for f in ((intf.get("request") or {}).get(section) or []):
        if isinstance(f, dict):
            names.append(f.get("json_name") or f.get("name") or "")
        else:
            names.append(str(f))
    return [n for n in names if n]


def _is_secret(name: str) -> bool:
    low = str(name or "").lower().replace("_", "")
    return any(h in low for h in _SECRET_HINTS)


def _is_redacted_value(value: Any) -> bool:
    """脱敏占位值（redact.fingerprint 产物）不得当作真实取值使用。"""
    return isinstance(value, str) and value.startswith("***redacted(")


def _open_db(dsn: str):
    """返回 (conn, dialect)；无法连接/驱动缺失返回 (None, reason)。"""
    dsn = str(dsn or "").strip()
    if not dsn:
        return None, "no_dsn"
    try:
        if dsn.startswith("sqlite") or dsn.lower().endswith((".db", ".sqlite", ".sqlite3")):
            path = dsn[len("sqlite:///"):] if dsn.startswith("sqlite:///") else (
                dsn[len("sqlite://"):] if dsn.startswith("sqlite://") else dsn)
            if not Path(path).is_file():
                return None, "db_missing"
            return sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                                   timeout=DB_TIMEOUT_S), "sqlite"
        if dsn.startswith("mysql"):
            import pymysql  # type: ignore
            u = urlsplit(dsn)
            conn = pymysql.connect(
                host=u.hostname or "127.0.0.1", port=u.port or 3306,
                user=unquote(u.username or ""), password=unquote(u.password or ""),
                database=(u.path or "/").lstrip("/"), charset="utf8mb4",
                connect_timeout=DB_TIMEOUT_S, read_timeout=DB_TIMEOUT_S)
            return conn, "mysql"
        if dsn.startswith("postgres"):
            import psycopg2  # type: ignore
            conn = psycopg2.connect(dsn, connect_timeout=DB_TIMEOUT_S,
                                    options=f"-c statement_timeout={DB_TIMEOUT_S * 1000}")
            return conn, "postgres"
    except Exception as exc:  # 连接/驱动失败静默降级
        log.warning("flow_db 连接失败（跳过 DB 解析）: %s", exc)
        return None, "connect_failed"
    return None, "unsupported"


def _run_select(conn, dialect: str, sql: str) -> list[tuple] | None:
    """仅允许单条 SELECT；失败返回 None（静默降级）。"""
    stmt = " ".join(str(sql or "").split())
    if not re.match(r"^SELECT\b", stmt, re.I) or ";" in stmt:
        return None
    try:
        cur = conn.cursor()
        cur.execute(stmt)
        return cur.fetchmany(DB_ROW_LIMIT)
    except Exception as exc:
        log.warning("flow_db 查询失败: %s", exc)
        return None


def _first_scalar(rows: list[tuple] | None) -> Any:
    if not rows:
        return None
    first = rows[0]
    return first[0] if isinstance(first, (tuple, list)) and first else None


def _templates(config: dict) -> dict[str, dict]:
    raw = (config or {}).get("templates") or {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for name, tpl in raw.items():
        if isinstance(tpl, dict) and tpl.get("sql"):
            out[str(name).replace("_", "").lower()] = tpl
    return out


def _constraint_index(step_interfaces: list[dict], registry: dict | None,
                      db_config: dict | None) -> tuple[dict, dict, set[str]]:
    """R3：构建 (枚举约束索引, 状态前置规则, 唯一列名集合)。"""
    enum_by_key: dict[tuple, list] = {}
    for idx, intf in enumerate(step_interfaces or []):
        if not isinstance(intf, dict):
            continue
        for section, loc in (("path_params", "path"), ("query_params", "query"),
                             ("body_fields", "body")):
            for f in ((intf.get("request") or {}).get(section) or []):
                if not isinstance(f, dict):
                    continue
                name = str(f.get("json_name") or f.get("name") or "")
                vals = f.get("enum_values")
                if name and isinstance(vals, list) and vals:
                    enum_by_key[(idx, loc, name)] = vals
    raw = (db_config or {}).get("state_constraints") or {}
    state_rules: dict = {}
    if isinstance(raw, dict):
        fields = raw.get("fields")
        state_rules = fields if isinstance(fields, dict) else {
            k: v for k, v in raw.items() if k != "fields"}
    unique_cols: set[str] = set()
    for info in (((registry or {}).get("implicit_constraints") or {}).get("tables") or {}).values():
        if isinstance(info, dict):
            for c in info.get("unique_columns") or []:
                unique_cols.add(str(c).lower().replace("_", ""))
    return enum_by_key, state_rules, unique_cols


def _in_allowed(value: Any, allowed: list | tuple) -> bool:
    """归一化比较（字符串数字 ↔ 数值），避免 '3' 与 3 被误判为非法。"""
    for a in allowed:
        if value == a or str(value) == str(a):
            return True
        try:
            if float(value) == float(a):  # type: ignore[arg-type]
                return True
        except (TypeError, ValueError):
            continue
    return False


def _allowed_states(rule: Any) -> list:
    if isinstance(rule, dict):
        out = rule.get("allowed") or rule.get("values") or []
    elif isinstance(rule, (list, tuple)):
        out = list(rule)
    else:
        out = []
    return out if isinstance(out, (list, tuple)) else []


def validate_resolution_constraints(resolution: dict, step_interfaces: list[dict],
                                    registry: dict | None = None,
                                    db_config: dict | None = None) -> dict:
    """R3：造数语义校验（状态前置 / 枚举合法性 / 唯一约束）。

    审查 10.3：造数本质是臆造默认值 + 采样首行，不校验状态前置/枚举合法性/唯一约束。
    本函数让解析值在绑定为 fixed 前过一遍语义门：
      - enum_violation / state_precondition_violation → 剔除（rejected），不进 resolutions；
      - 命中唯一列且来自采样/推断的值 → 记 flagged + requires_precheck，
        由 runner 侧 D8 `_run_data_prechecks` 判真实存在性（不在此处臆断）。
    返回 {"violations","rejected","flagged","accepted","resolutions","data_resolutions"}。
    """
    resolutions = dict(resolution.get("resolutions") or {})
    rows = list(resolution.get("data_resolutions") or [])
    enum_by_key, state_rules, unique_cols = _constraint_index(
        step_interfaces, registry, db_config)
    violations: list[dict] = []
    rejected_keys: set[str] = set()
    flagged = 0

    def _key(row: dict) -> str:
        return f'{row.get("step_index")}:{row.get("target_type")}:{row.get("target_path")}'

    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("target_path") or "")
        value = row.get("value")
        reasons: list[str] = []
        allowed_enum = enum_by_key.get((row.get("step_index"), row.get("target_type"), name))
        if allowed_enum and not _in_allowed(value, allowed_enum):
            reasons.append("enum_violation")
        rule = state_rules.get(name) or state_rules.get(name.lower())
        allowed_state = _allowed_states(rule)
        if allowed_state and not _in_allowed(value, allowed_state):
            reasons.append("state_precondition_violation")
        if reasons:
            violations.append({**row, "violations": reasons, "action": "rejected"})
            rejected_keys.add(_key(row))
            continue
        if (name.lower().replace("_", "") in unique_cols
                and row.get("source_kind") in ("db_query", "code_infer", "sample")):
            flagged += 1
            violations.append({"target_key": row.get("target_key"), "value": value,
                               "violations": ["unique_column_weak_value"],
                               "action": "flagged", "requires_precheck": True,
                               "detail": "唯一列取值为采样/推断，需 data_precheck 判存在性"})
    if rejected_keys:
        resolutions = {k: v for k, v in resolutions.items() if k not in rejected_keys}
        rows = [r for r in rows if not (isinstance(r, dict) and _key(r) in rejected_keys)]
    return {"violations": violations, "rejected": len(rejected_keys),
            "flagged": flagged, "accepted": len(rows),
            "resolutions": resolutions, "data_resolutions": rows}


def resolve_values(step_interfaces: list[dict], registry: dict,
                   samples: dict[str, dict] | None,
                   data_values: dict | None,
                   db_config: dict | None) -> dict:
    """为流程入参解析具体值：样本 → 代码枚举 → 只读 DB → 未解析。

    输出 data_resolutions[]（含值、来源、证据指纹），供 flow_inference 绑定为 fixed。
    """
    db_config = db_config or {}
    templates = _templates(db_config)
    data_values = data_values or {}
    resolutions: dict[str, dict] = {}
    rows: list[dict] = []
    stats = {"queries": 0, "resolved": 0, "sample": 0, "code_enum": 0,
             "db_query": 0, "skipped_secret": 0, "budget_exhausted": False,
             "db_status": ""}
    conn, dialect = _open_db(str(db_config.get("dsn") or ""))
    stats["db_status"] = dialect
    cache: dict[tuple, Any] = {}
    pk_name = str(db_config.get("path_param_pk") or "id")
    budget_hit = False

    def record(idx: int, loc: str, name: str, value: Any, kind: str,
               expr: str, evidence: list[str]) -> None:
        if value is None or value == "":
            return
        key = f"{idx}:{loc}:{name}"
        entry = {"step_index": idx, "target_type": loc, "target_path": name,
                 "target_key": f"{loc}.{name}", "value": value, "source_kind": kind,
                 "source_expr": expr, "evidence": evidence, "fingerprint": _fp(value)}
        resolutions[key] = entry
        rows.append(entry)

    def db_value(sql: str, tag: str) -> tuple[Any, list[str]]:
        nonlocal budget_hit
        if conn is None or budget_hit:
            return None, []
        cached = cache.get((dialect, sql))
        if cached is not None:
            return cached, [f"db:{tag}", f"{tag}:{_fp(cached)}"]
        if stats["queries"] >= DB_QUERY_BUDGET:
            budget_hit = True
            stats["budget_exhausted"] = True
            return None, []
        stats["queries"] += 1
        value = _first_scalar(_run_select(conn, dialect, sql))
        if value is None:
            return None, []
        cache[(dialect, sql)] = value
        return value, [f"db:{tag}", f"{tag}:{_fp(value)}"]

    def sample_value(intf: dict, section: str, name: str) -> Any:
        sample = (samples or {}).get(
            f"{str(intf.get('method', '')).upper()} "
            f"{normalize_path(intf.get('full_path') or intf.get('path') or '')}")
        if not sample:
            return None
        container = (sample.get("request") or {}).get(section) or {}
        return container.get(name) if isinstance(container, dict) else None

    def enum_value(intf: dict, section: str, name: str) -> Any:
        for f in ((intf.get("request") or {}).get(section) or []):
            if not isinstance(f, dict):
                continue
            if name not in (f.get("json_name"), f.get("name")):
                continue
            vals = f.get("enum_values")
            if isinstance(vals, list) and vals:
                return vals[0]
        return None

    def template_value(name: str) -> tuple[Any, list[str]]:
        tpl = templates.get(str(name).replace("_", "").lower())
        if not tpl:
            return None, []
        params = tpl.get("params") or {}
        sql = str(tpl.get("sql"))
        # 使用命名参数安全替换（仅拼接 trusted 配置中的字面量参数）
        for k, v in params.items():
            if isinstance(v, (int, float)):
                lit = str(v)
            elif isinstance(v, str):
                lit = "'" + v.replace("'", "''") + "'"
            elif isinstance(v, list):
                items = []
                for x in v:
                    if isinstance(x, (int, float)):
                        items.append(str(x))
                    elif isinstance(x, str):
                        items.append("'" + x.replace("'", "''") + "'")
                lit = ", ".join(items)
            else:
                continue
            sql = re.sub(r":" + re.escape(str(k)) + r"\b", lambda _m: lit, sql)
        sql = re.sub(r":limit\b", str(DB_ROW_LIMIT), sql)
        return db_value(sql, f"template:{name}")

    def path_tables(intf: dict) -> list[str]:
        """路径主键候选表：READ 表优先，路径实体同名表最优先。"""
        from flow_chain import business_entity
        entity = str(business_entity(str(intf.get("full_path") or "")) or "").lower()
        reads, others = [], []
        for touch in (intf.get("db") or {}).get("tables_touched") or []:
            table = str(touch.get("table") or "")
            if not _IDENT_RE.match(table):
                continue
            op = str(touch.get("operation") or "").upper()
            (reads if op in ("SELECT", "READ") else others).append(table)
        def score(t: str) -> int:
            low = t.lower()
            # B9：用单数化比较，避免 rstrip("s") 把 status→statu、class→clas 误判
            return 0 if entity and (low == entity or singular_key(low) == singular_key(entity)) else 1
        return sorted(dict.fromkeys(reads), key=score) + sorted(dict.fromkeys(others), key=score)

    try:
        for idx, intf in enumerate(step_interfaces):
            method = str(intf.get("method", "")).upper()
            # path：优先模板；无上游时由 DB 取一条现存主键
            for name in _field_names(intf, "path_params"):
                if _is_secret(name) or f"{idx}_" + str(name) in data_values or name in data_values:
                    continue
                value, ev = template_value(name)
                kind = "db_query"
                if value is None and str(name).lower().endswith("id"):
                    for table in path_tables(intf):
                        value, ev = db_value(
                            f"SELECT {pk_name} FROM {table} LIMIT {DB_ROW_LIMIT}",
                            f"{table}.{pk_name}")
                        if value is not None:
                            break
                if value is not None:
                    record(idx, "path", name, value, kind, "db:select", ev)
                    stats["db_query"] += 1
            # query / body：样本 > 代码枚举 > DB 模板
            for section, loc in (("query_params", "query"), ("body_fields", "body")):
                if loc == "body" and method not in ("POST", "PUT", "PATCH"):
                    continue
                for name in _field_names(intf, section):
                    if _is_secret(name):
                        stats["skipped_secret"] += 1
                        continue
                    if name in data_values or f"{idx}_{name}" in data_values:
                        continue
                    value = sample_value(intf, loc, name)
                    if _is_redacted_value(value):
                        # 脱敏占位不得注入请求，退回枚举/模板/未解析
                        value = None
                    if value not in (None, "", [], {}):
                        record(idx, loc, name, value, "sample",
                               f"sample:{normalize_path(intf.get('full_path') or '')}",
                               [f"sample:{normalize_path(intf.get('full_path') or '')}"])
                        stats["sample"] += 1
                        continue
                    value = enum_value(intf, section, name)
                    if value not in (None, ""):
                        record(idx, loc, name, value, "code_infer", "enum:first",
                               [f"registry:enum:{intf.get('id')}"])
                        stats["code_enum"] += 1
                        continue
                    value, ev = template_value(name)
                    if value is not None:
                        record(idx, loc, name, value, "db_query", "db:template", ev)
                        stats["db_query"] += 1
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:
                log.debug("关闭 DB 连接失败（忽略）: %s", exc)

    # R3：绑定为 fixed 前做造数语义校验，违规值不进 resolutions（不被 flow_inference 固化）
    _cv = validate_resolution_constraints(
        {"resolutions": resolutions, "data_resolutions": rows},
        step_interfaces, registry, db_config)
    resolutions = _cv["resolutions"]
    rows = _cv["data_resolutions"]
    stats["resolved"] = len(rows)
    stats["constraint_rejected"] = _cv["rejected"]
    stats["constraint_flagged"] = _cv["flagged"]
    return {"resolutions": resolutions, "data_resolutions": rows,
            "stats": stats, "constraint_violations": _cv["violations"]}
