"""DB 辅助 — MySQL/PostgreSQL 连接 + SELECT-only 查询 + SQL 注入防护 + run_db_asserts。"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
from typing import Any

from .variable_pool import VariablesPool

log = logging.getLogger("engine.db")

try:
    import pymysql
    import pymysql.cursors
    _HAS_MYSQL = True
except ImportError:
    _HAS_MYSQL = False

try:
    import psycopg2
    import psycopg2.extras
    _HAS_PG = True
except ImportError:
    _HAS_PG = False


class DbHelper:
    def __init__(self, db_config: dict | None) -> None:
        self.config = db_config
        self._conn = None

    def connect(self) -> bool:
        if not self.config:
            return False
        # P2：复用已有连接。原实现每次 db_assert / fixtures 都新建连接，
        # 场景多时连接开销与连接数都会失控；这里做存活探测后再复用。
        if self._conn is not None:
            if getattr(self._conn, "closed", 0):
                self._conn = None
            else:
                try:
                    if hasattr(self._conn, "ping"):
                        self._conn.ping(reconnect=True)
                    return True
                except Exception:
                    self._conn = None
        db_type = self.config.get("type", "mysql").lower()
        try:
            if db_type == "mysql" and _HAS_MYSQL:
                self._conn = pymysql.connect(
                    host=self.config.get("host", "localhost"),
                    port=int(self.config.get("port", 3306)),
                    user=self.config.get("user", "root"),
                    password=self.config.get("password", ""),
                    database=self.config.get("name", self.config.get("database", "test")),
                    charset="utf8mb4",
                    cursorclass=pymysql.cursors.DictCursor,
                )
                return True
            if db_type in ("postgres", "postgresql", "pg") and _HAS_PG:
                self._conn = psycopg2.connect(
                    host=self.config.get("host", "localhost"),
                    port=int(self.config.get("port", 5432)),
                    user=self.config.get("user", "postgres"),
                    password=self.config.get("password", ""),
                    dbname=self.config.get("name", self.config.get("database", "test")),
                )
                return True
        except Exception as exc:
            log.warning("DB 连接失败: %s", exc)
        log.warning("DB 驱动未安装 (type=%s), db_asserts 将跳过", db_type)
        return False

    def execute_cleanup(self, sql: str, vars_pool: VariablesPool | None = None) -> dict:
        """执行 setup/teardown 清理 SQL：仅允许 DELETE/UPDATE，且必须带 WHERE。

        S1：变量展开后仍需过安全门 —— 单语句（禁止分号拼接）、禁止 SQL 注释、
        目标表名必须是合法标识符，避免清理 SQL 成为注入入口。
        M4：变量不再拼进 SQL 文本，改为 %s 占位符 + 参数绑定，字面量引号闭合
        （如 name='${x}'，x = a' OR '1'='1）不再能改写语句结构。
        """
        raw = str(sql)
        resolved = vars_pool.resolve(raw) if vars_pool else raw
        record: dict = {"sql": str(resolved)[:300], "passed": False, "skipped": False}

        stmt = str(resolved).strip()
        normalized = " ".join(stmt.split()).upper()
        if not normalized:
            record.update(skipped=True, details="空 SQL，跳过")
            return record
        if not re.match(r"^(DELETE|UPDATE)\b", normalized):
            record["details"] = "安全红线：清理只允许 DELETE/UPDATE"
            return record
        # 允许末尾单个分号，其余分号视为多语句拼接
        body = stmt[:-1].rstrip() if stmt.endswith(";") else stmt
        if ";" in body:
            record["details"] = "安全红线：清理语句只允许单条 SQL（禁止分号拼接）"
            return record
        if re.search(r"(--|/\*|\*/|#)", stmt):
            record["details"] = "安全红线：清理语句禁止包含 SQL 注释"
            return record
        target = (re.match(r"(?is)^\s*DELETE\s+FROM\s+([A-Za-z_][A-Za-z0-9_.]*)", stmt)
                  or re.match(r"(?is)^\s*UPDATE\s+([A-Za-z_][A-Za-z0-9_.]*)", stmt))
        if not target or not _sanitize_identifier(target.group(1)):
            record["details"] = "安全红线：清理语句目标表名不合法（标识符白名单）"
            return record
        if not re.search(r"\bWHERE\b", normalized):
            record["details"] = "安全红线：清理语句必须带 WHERE 条件"
            return record
        if vars_pool:
            unresolved = vars_pool.collect_unresolved(resolved)
            if unresolved:
                record.update(skipped=True, details=f"变量未解析，跳过清理: {', '.join(unresolved)}")
                return record
        if not self._conn and not self.connect():
            record.update(skipped=True, details="DB 未连接，跳过清理")
            return record

        # M4：用原始 SQL 构造参数化语句（值只以绑定参数进入，不参与文本拼接）
        param_sql, params = _parameterize_cleanup_sql(raw, vars_pool)
        try:
            with self._conn.cursor() as cur:
                if params:
                    cur.execute(param_sql, params)
                else:
                    cur.execute(param_sql)
                affected = cur.rowcount
            self._conn.commit()
            record.update(passed=True, affected=affected)
            record["bound_params"] = len(params)
        except Exception as exc:
            record["details"] = f"清理失败: {exc}"
        return record

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        if not self._conn:
            return []
        if not sql.strip().upper().startswith("SELECT"):
            log.error("DB 安全红线: db_asserts 只允许 SELECT, 收到 '%s...'", sql[:50])
            return []
        try:
            with self._conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall()
        except Exception as exc:
            log.warning("DB query 失败: %s", exc)
            return []

    def close(self) -> None:
        if self._conn:
            try:
                self._conn.close()
            except Exception as exc:
                log.debug("关闭数据库连接失败（忽略）: %s", exc)
            self._conn = None


def _sanitize_identifier(name: str) -> str:
    if not name:
        return name
    if not re.match(r'^[A-Za-z_][A-Za-z0-9_.]*$', name):
        return ""
    return name


# M4：清理 SQL 的占位符（普通变量 + 跨步骤上下文引用）。ctx 的 producer_api 可能含
# ':' 与 '{pathVar}'，与前缀贪婪匹配口径保持一致（见 variable_pool._CTX_RE）。
_CLEANUP_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_CLEANUP_CTX_RE = re.compile(r"\$\{ctx:(.+):([A-Za-z_][\w.]*)(?:\|([^}]*))?\}")


def _parameterize_cleanup_sql(sql: str, vars_pool: VariablesPool | None) -> tuple[str, tuple]:
    """M4：把清理 SQL 中的占位符替换为 %s 绑定参数，值不再参与 SQL 文本拼接。

    未解析的占位符保留原文（不生成 %s），由调用方的 collect_unresolved 提前拦截，
    因此这里不会出现占位符与参数错位。
    """
    # 与安全门一致：允许末尾单个分号（执行时去掉，保持与旧实现相同的语句形态）
    raw_sql = str(sql).strip()
    if raw_sql.endswith(";"):
        raw_sql = raw_sql[:-1].rstrip()
    # pymysql / psycopg2 均为 format 参数风格，字面量 % 必须先转义
    text = raw_sql.replace("%", "%%")
    if vars_pool is None:
        return text, ()
    params: list[Any] = []

    def _bind(pattern: re.Pattern, resolve) -> str:
        out: list[str] = []
        last = 0
        for m in pattern.finditer(text):
            value = resolve(m)
            if value is None:
                continue
            out.append(text[last:m.start()])
            out.append("%s")
            params.append(value)
            last = m.end()
        out.append(text[last:])
        return "".join(out)

    def _ctx_value(m: re.Match) -> Any:
        value = vars_pool.resolve(m.group(0))
        if value is None or "$" in str(value):
            return None
        return value

    def _var_value(m: re.Match) -> Any:
        name = m.group(1)
        if not vars_pool.has(name):
            return None
        value = vars_pool.get(name)
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        return value

    text = _bind(_CLEANUP_CTX_RE, _ctx_value)
    text = _bind(_CLEANUP_VAR_RE, _var_value)
    return text, tuple(params)


def _normalize_scalar(value: Any) -> Any:
    """B10：数值归一化 —— 变量池产出 "3" 与 DB 返回 int 3 必须可比较。"""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return float(text) if ("." in text or "e" in text.lower()) else int(text)
        except ValueError:
            return value
    return value


def _values_equal(actual: Any, expected: Any) -> bool:
    """统一比较：先做类型归一（字符串数字 ↔ 数值），避免 "3" != 3 的假失败。"""
    a, b = _normalize_scalar(actual), _normalize_scalar(expected)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) \
            and not isinstance(a, bool) and not isinstance(b, bool):
        return float(a) == float(b)
    return a == b


def _resolve_anchor_value(anchor: dict, vars_pool: VariablesPool) -> tuple[Any, str]:
    """Z2：解析锚定值（本次链路刚产生的上游数据），返回 (值, 失败原因)。

    仅允许引用当前步骤之前的 producer（与字段映射「仅上游可作来源」同口径）：
    1) from_field 命中变量池中的同名变量（上游 step 的 extract 产出）；
    2) 否则按 `${ctx:<from_step>:<from_field>}` 取跨步骤上下文。
    """
    from_step = str(anchor.get("from_step") or anchor.get("step") or "")
    from_field = str(anchor.get("from_field") or anchor.get("field") or "")
    if not from_field:
        return None, "anchor 缺少 from_field（无法锚定本次链路数据）"
    if vars_pool.has(from_field):
        return vars_pool.get(from_field), ""
    if from_step:
        ref = "${ctx:%s:%s}" % (from_step, from_field)
        value = vars_pool.resolve(ref)
        if value is not None and "$" not in str(value):
            return value, ""
    return None, f"锚定值未解析（from_step={from_step or '-'}, from_field={from_field}）"


def run_db_asserts(db_helper: DbHelper, db_asserts: list[dict] | None,
                   vars_pool: VariablesPool, require_anchor: bool = True) -> list[dict]:
    """数据侧断言：三态记账（verified / unavailable / failed）。

    Z1：DB 取证不可用（未连库/驱动缺失/锚定值未解析）一律记 unavailable，
    不再打 passed=True，避免"声明了 db_asserts 却查不了库"仍算通过。
    Z2：断言可带 `anchor`（上游 producer 主键/时间窗），用锚定值做 WHERE，
    期望值只参与列值比对，避免"用期望值查期望值"命中历史残留数据。
    R2（验收口径 2）：require_anchor=True（默认）时，DB 断言必须锚定本次链路——
    `anchor` 有效、或自定义 query 带 `query_params` / `${ctx:...}` 链路引用；
    否则按 fail closed 记 unavailable 并标 anchor_required，不计入通过。
    `--allow-unanchored-db-asserts` 显式降级时恢复旧口径（弱证据标 weak）。
    """
    results: list[dict] = []
    if not db_asserts:
        return results
    if not db_helper.connect():
        for da in db_asserts:
            results.append({"type": "db", "table": da.get("table"), "passed": False,
                           "skipped": True, "state": "unavailable",
                           "details": "DB 未连接，数据侧取证不可用（不计入通过）"})
        return results

    # Z2：仅当本步骤显式声明了 anchor 才输出锚定相关字段，老场景产物字节级不变
    anchor_mode = any(isinstance(da, dict) and isinstance(da.get("anchor"), dict)
                      and da.get("anchor") for da in db_asserts)

    for da in db_asserts:
        table = _sanitize_identifier(da.get("table", ""))
        operator = da.get("operator", "eq")
        expect = vars_pool.resolve(da.get("expect"))
        column = _sanitize_identifier(da.get("column", ""))
        query = da.get("query", "")
        description = da.get("description", "")
        query_params_raw = da.get("query_params")
        query_params = vars_pool.resolve(query_params_raw) if query_params_raw else None

        # Z2：锚定（可选）。显式声明 query 的自定义 SQL 不参与锚定改写。
        anchor = da.get("anchor") if isinstance(da.get("anchor"), dict) else None
        anchor_value = None
        anchor_error = ""
        anchor_column = ""
        window_column = ""
        window_seconds = 0
        if anchor:
            anchor_column = _sanitize_identifier(anchor.get("column") or "id")
            window_column = _sanitize_identifier(anchor.get("time_column") or "")
            anchor_value, anchor_error = _resolve_anchor_value(anchor, vars_pool)
            try:
                window_seconds = int(anchor.get("window_seconds") or 0)
            except (TypeError, ValueError):
                window_seconds = 0
            if not query and not anchor_column:
                anchor_error = anchor_error or "anchor.column 标识符不合法 (SQL 注入防护)"
        use_anchor = bool(anchor) and not anchor_error and not query
        if anchor_error:
            results.append({"type": "db", "table": table, "passed": False,
                            "state": "unavailable", "skipped": True,
                            "anchor_required": require_anchor, "anchored": False,
                            "details": anchor_error})
            continue
        # R2：未锚定本次链路 → 弱证据 fail closed（不查库、不判通过）。
        # 自定义 query 只有带 query_params 或 ${ctx:...} 链路引用才算有锚定证据。
        _query_anchored = bool(query) and (
            bool(query_params) or "${ctx:" in str(query))
        if require_anchor and not use_anchor and not _query_anchored:
            results.append({
                "type": "db", "table": table, "operator": operator,
                "passed": False, "skipped": True, "state": "unavailable",
                "anchor_required": True, "anchored": False,
                "evidence_strength": "weak",
                "details": ("db_asserts 未声明有效 anchor / 时间窗 / 链路上下文引用："
                            "仅按期望值匹配属弱证据，fail closed 不计入通过"
                            "（可用 --allow-unanchored-db-asserts 显式降级）"),
            })
            continue

        if query:
            sql = vars_pool.resolve(query)
        else:
            if not table:
                results.append({"type": "db", "table": "", "passed": False,
                               "state": "failed",
                               "details": "table 标识符不合法 (SQL 注入防护)"})
                continue
            if operator in ("exists", "not_exists"):
                sql = f"SELECT COUNT(*) AS cnt FROM {table}"
                col = column or "id"
                if use_anchor:
                    sql += f" WHERE {anchor_column} = %s"
                elif col:
                    sql += f" WHERE {col} = %s"
            elif operator in ("count_eq", "count_gt", "count_lt"):
                sql = f"SELECT COUNT(*) AS cnt FROM {table}"
                if use_anchor:
                    sql += f" WHERE {anchor_column} = %s"
            elif operator in ("eq", "ne", "contains"):
                col = column or "id"
                if not col:
                    results.append({"type": "db", "table": table, "passed": False,
                                   "state": "failed",
                                   "details": "column 标识符不合法 (SQL 注入防护)"})
                    continue
                # Z2：带锚定时 WHERE 用锚定值（上游 producer 主键），期望值只比对列值
                where_col = anchor_column if use_anchor else col
                sql = f"SELECT {col} AS val FROM {table} WHERE {where_col} = %s LIMIT 1"
            else:
                sql = f"SELECT * FROM {table} LIMIT 1"
            if use_anchor and window_column and window_seconds > 0 and " WHERE " in sql:
                sql += f" AND {window_column} >= %s"

        if use_anchor:
            params = (anchor_value,)
            if window_column and window_seconds > 0 and " WHERE " in sql and " >= %s" in sql:
                params = (anchor_value,
                          dt.datetime.now() - dt.timedelta(seconds=window_seconds))
        elif query_params is not None:
            params = tuple(query_params) if isinstance(query_params, (list, tuple)) else (query_params,)
        else:
            if query:
                params = ()
            else:
                if expect is not None and operator in ("exists", "not_exists", "eq", "ne", "contains"):
                    params = (expect,)
                else:
                    params = ()

        sql_resolved = vars_pool.resolve(sql)
        rows = db_helper.query(sql_resolved, params)

        passed = False
        actual_val = None
        details = description or ""

        if operator in ("count_eq", "count_gt", "count_lt"):
            actual_val = rows[0].get("cnt", len(rows)) if rows else len(rows)
            actual_num = _normalize_scalar(actual_val)
            expect_num = _normalize_scalar(expect)
            if not isinstance(actual_num, (int, float)) or isinstance(actual_num, bool) \
                    or not isinstance(expect_num, (int, float)) or isinstance(expect_num, bool):
                passed = False
            elif operator == "count_eq":
                passed = float(actual_num) == float(expect_num)
            elif operator == "count_gt":
                passed = actual_num > expect_num
            elif operator == "count_lt":
                passed = actual_num < expect_num
        elif operator in ("exists", "not_exists"):
            # COUNT(*) 查询恒返回一行，必须用 cnt 判定存在性，否则 exists 恒真、
            # not_exists 恒假（都是没有取证依据的假结论）。
            if rows and "cnt" in rows[0]:
                actual_val = int(rows[0].get("cnt") or 0)
            else:
                actual_val = len(rows)
            passed = actual_val > 0 if operator == "exists" else actual_val == 0
        elif operator in ("eq", "ne", "contains"):
            val_col = "val"
            if rows:
                # B10：显式判键存在，避免合法值 0 / "" / False 被 `or` 误判为 None
                if val_col in rows[0]:
                    actual_val = rows[0][val_col]
                elif column and column in rows[0]:
                    actual_val = rows[0][column]
            if operator == "eq":
                passed = _values_equal(actual_val, expect)
            elif operator == "ne":
                passed = not _values_equal(actual_val, expect)
            elif operator == "contains":
                # B10：两侧统一转字符串，避免 expect 为数字时 `int in str` 抛 TypeError
                passed = (actual_val is not None and expect is not None
                          and str(expect) in str(actual_val))

        entry = {"type": "db", "table": table, "operator": operator,
                 "passed": passed, "actual": actual_val, "expected": expect,
                 "details": details or f"DB {operator} on {table}",
                 "skipped": False,
                 # Z1：三态记账，verified 才算取证成立（unavailable 见上方分支）
                 "state": "verified" if passed else "failed"}
        if anchor_mode:
            entry["anchored"] = bool(use_anchor)
            if not use_anchor:
                # Z2：仅按期望值匹配属弱证据，单独记账，不直接判 failed
                entry["evidence_strength"] = "weak"
        results.append(entry)
    return results
