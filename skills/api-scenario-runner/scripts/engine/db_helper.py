"""DB 辅助 — MySQL/PostgreSQL 连接 + SELECT-only 查询 + SQL 注入防护 + run_db_asserts。"""
from __future__ import annotations

import datetime as dt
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
        """
        resolved = vars_pool.resolve(sql) if vars_pool else sql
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

        try:
            with self._conn.cursor() as cur:
                cur.execute(body)
                affected = cur.rowcount
            self._conn.commit()
            record.update(passed=True, affected=affected)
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


def run_db_asserts(db_helper: DbHelper, db_asserts: list[dict] | None, vars_pool: VariablesPool) -> list[dict]:
    """数据侧断言：三态记账（verified / unavailable / failed）。

    Z1：DB 取证不可用（未连库/驱动缺失/锚定值未解析）一律记 unavailable，
    不再打 passed=True，避免"声明了 db_asserts 却查不了库"仍算通过。
    Z2：断言可带 `anchor`（上游 producer 主键/时间窗），用锚定值做 WHERE，
    期望值只参与列值比对，避免"用期望值查期望值"命中历史残留数据。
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
                            "details": anchor_error})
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
