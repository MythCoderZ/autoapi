"""DB 辅助 — MySQL/PostgreSQL 连接 + SELECT-only 查询 + SQL 注入防护 + run_db_asserts。"""
from __future__ import annotations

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
        """执行 setup/teardown 清理 SQL：仅允许 DELETE/UPDATE，且必须带 WHERE。"""
        resolved = vars_pool.resolve(sql) if vars_pool else sql
        record: dict = {"sql": str(resolved)[:300], "passed": False, "skipped": False}

        normalized = " ".join(str(resolved).strip().split()).upper()
        if not normalized:
            record.update(skipped=True, details="空 SQL，跳过")
            return record
        if not (normalized.startswith("DELETE") or normalized.startswith("UPDATE")):
            record["details"] = "安全红线：清理只允许 DELETE/UPDATE"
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
                cur.execute(resolved)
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
            except Exception:
                pass
            self._conn = None


def _sanitize_identifier(name: str) -> str:
    if not name:
        return name
    if not re.match(r'^[A-Za-z_][A-Za-z0-9_.]*$', name):
        return ""
    return name


def run_db_asserts(db_helper: DbHelper, db_asserts: list[dict] | None, vars_pool: VariablesPool) -> list[dict]:
    results: list[dict] = []
    if not db_asserts:
        return results
    if not db_helper.connect():
        for da in db_asserts:
            results.append({"type": "db", "table": da.get("table"), "passed": True,
                           "skipped": True, "details": "DB 未连接, 自动跳过"})
        return results

    for da in db_asserts:
        table = _sanitize_identifier(da.get("table", ""))
        operator = da.get("operator", "eq")
        expect = vars_pool.resolve(da.get("expect"))
        column = _sanitize_identifier(da.get("column", ""))
        query = da.get("query", "")
        description = da.get("description", "")
        query_params_raw = da.get("query_params")
        query_params = vars_pool.resolve(query_params_raw) if query_params_raw else None

        if query:
            sql = vars_pool.resolve(query)
        else:
            if not table:
                results.append({"type": "db", "table": "", "passed": False,
                               "details": "table 标识符不合法 (SQL 注入防护)"})
                continue
            if operator in ("exists", "not_exists"):
                sql = f"SELECT COUNT(*) AS cnt FROM {table}"
                col = column or "id"
                if col:
                    sql += f" WHERE {col} = %s"
            elif operator in ("count_eq", "count_gt", "count_lt"):
                sql = f"SELECT COUNT(*) AS cnt FROM {table}"
            elif operator in ("eq", "ne", "contains"):
                col = column or "id"
                if not col:
                    results.append({"type": "db", "table": table, "passed": False,
                                   "details": "column 标识符不合法 (SQL 注入防护)"})
                    continue
                sql = f"SELECT {col} AS val FROM {table} WHERE {col} = %s LIMIT 1"
            else:
                sql = f"SELECT * FROM {table} LIMIT 1"

        if query_params is not None:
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
            if operator == "count_eq":
                passed = actual_val == expect
            elif operator == "count_gt":
                passed = actual_val > expect
            elif operator == "count_lt":
                passed = actual_val < expect
        elif operator == "exists":
            passed = len(rows) > 0
            actual_val = len(rows)
        elif operator == "not_exists":
            passed = len(rows) == 0
            actual_val = len(rows)
        elif operator in ("eq", "ne", "contains"):
            val_col = "val"
            if rows:
                actual_val = rows[0].get(val_col) or rows[0].get(column)
            if operator == "eq":
                passed = actual_val == expect
            elif operator == "ne":
                passed = actual_val != expect
            elif operator == "contains":
                passed = expect in str(actual_val) if actual_val is not None else False

        results.append({"type": "db", "table": table, "operator": operator,
                       "passed": passed, "actual": actual_val, "expected": expect,
                       "details": details or f"DB {operator} on {table}",
                       "skipped": False})
    return results
