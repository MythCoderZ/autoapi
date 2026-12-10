#!/usr/bin/env python3
"""db_schema — 只读数据库结构校验（P1）。

支持：
- SQLite（标准库 sqlite3，DSN: sqlite:///path 或 文件路径）；
- MySQL（可选 pymysql）/ PostgreSQL（可选 psycopg2），未安装则跳过；
- H2/JDBC DSN 不在 Python 侧直连，标记 unsupported 并降级。

约束：只执行元数据查询（sqlite_master / information_schema），绝不写库。
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("db_schema")


def load_db_config(path: str | None) -> dict:
    if not path or not Path(path).is_file():
        return {}
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _sqlite_path(dsn: str) -> str:
    dsn = str(dsn or "").strip()
    if dsn.startswith("sqlite:///"):
        return dsn[len("sqlite:///"):]
    if dsn.startswith("sqlite://"):
        return dsn[len("sqlite://"):]
    return dsn


def introspect(config: dict) -> dict:
    """返回 {status, tables:{name:{columns, pk, unique, fks}}, provider}。"""
    dsn = str(config.get("dsn") or "").strip()
    if not dsn:
        return {"status": "no_dsn", "tables": {}, "provider": ""}
    if dsn.startswith("jdbc:"):
        return {"status": "unsupported", "tables": {}, "provider": "jdbc"}

    if dsn.startswith("sqlite") or dsn.lower().endswith((".db", ".sqlite", ".sqlite3")):
        path = _sqlite_path(dsn)
        if not Path(path).is_file():
            return {"status": "db_missing", "tables": {}, "provider": "sqlite"}
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            return {"status": "ok", "tables": _sqlite_tables(conn), "provider": "sqlite"}
        except sqlite3.Error as exc:
            log.warning("sqlite schema 读取失败: %s", exc)
            return {"status": "error", "tables": {}, "provider": "sqlite"}

    if dsn.startswith("mysql"):
        try:
            import pymysql  # type: ignore
        except ImportError:
            return {"status": "driver_missing", "tables": {}, "provider": "mysql"}
        return _mysql_tables(dsn, pymysql)

    if dsn.startswith("postgres"):
        try:
            import psycopg2  # type: ignore
        except ImportError:
            return {"status": "driver_missing", "tables": {}, "provider": "postgres"}
        return _postgres_tables(dsn, psycopg2)

    return {"status": "unsupported", "tables": {}, "provider": ""}


def _sqlite_tables(conn: sqlite3.Connection) -> dict:
    tables: dict[str, dict] = {}
    cur = conn.cursor()
    for (name,) in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
        cols = {}
        pk, unique = [], []
        for row in cur.execute(f'PRAGMA table_info("{name}")'):
            col, typ, notnull, default, is_pk = row[1], row[2], row[3], row[4], row[5]
            cols[col] = {"type": typ, "nullable": not notnull, "default": default}
            if is_pk:
                pk.append(col)
        for row in cur.execute(f'PRAGMA index_list("{name}")'):
            if row[2]:
                idx_name = row[1]
                uniq_cols = [r[2] for r in cur.execute(f'PRAGMA index_info("{idx_name}")')]
                unique.extend(uniq_cols)
        fks = []
        for row in cur.execute(f'PRAGMA foreign_key_list("{name}")'):
            fks.append({"column": row[3], "ref_table": row[2], "ref_column": row[4]})
        tables[name] = {"columns": cols, "pk": pk, "unique": sorted(set(unique)),
                        "fks": fks}
    conn.close()
    return tables


def _mysql_tables(dsn: str, pymysql) -> dict:
    from urllib.parse import unquote, urlparse
    u = urlparse(dsn)
    try:
        conn = pymysql.connect(host=u.hostname or "127.0.0.1", port=u.port or 3306,
                               user=unquote(u.username or ""),
                               password=unquote(u.password or ""),
                               database=(u.path or "/").lstrip("/"), charset="utf8mb4")
    except Exception as exc:  # 连接失败静默降级
        log.warning("mysql 连接失败: %s", exc)
        return {"status": "error", "tables": {}, "provider": "mysql"}
    try:
        tables: dict[str, dict] = {}
        cur = conn.cursor()
        cur.execute("SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema=DATABASE()")
        for (name,) in cur.fetchall():
            cur.execute("SELECT column_name, data_type, is_nullable, column_key "
                        "FROM information_schema.columns WHERE table_schema=DATABASE() "
                        "AND table_name=%s", (name,))
            cols, pk, unique = {}, [], []
            for col, typ, nullable, key in cur.fetchall():
                cols[col] = {"type": typ, "nullable": nullable == "YES"}
                if key == "PRI":
                    pk.append(col)
                if key == "UNI":
                    unique.append(col)
            cur.execute("SELECT column_name, referenced_table_name, referenced_column_name "
                        "FROM information_schema.key_column_usage WHERE table_schema=DATABASE() "
                        "AND table_name=%s AND referenced_table_name IS NOT NULL", (name,))
            fks = [{"column": c, "ref_table": t, "ref_column": rc}
                   for c, t, rc in cur.fetchall()]
            tables[name] = {"columns": cols, "pk": pk, "unique": unique, "fks": fks}
        return {"status": "ok", "tables": tables, "provider": "mysql"}
    finally:
        conn.close()


def _postgres_tables(dsn: str, psycopg2) -> dict:
    try:
        conn = psycopg2.connect(dsn)
    except Exception as exc:
        log.warning("postgres 连接失败: %s", exc)
        return {"status": "error", "tables": {}, "provider": "postgres"}
    try:
        tables: dict[str, dict] = {}
        cur = conn.cursor()
        cur.execute("SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema='public'")
        for (name,) in cur.fetchall():
            cur.execute("SELECT column_name, data_type, is_nullable FROM "
                        "information_schema.columns WHERE table_schema='public' "
                        "AND table_name=%s", (name,))
            cols = {c: {"type": t, "nullable": n == "YES"}
                    for c, t, n in cur.fetchall()}
            cur.execute("SELECT kcu.column_name FROM information_schema.table_constraints tc "
                        "JOIN information_schema.key_column_usage kcu ON "
                        "tc.constraint_name=kcu.constraint_name "
                        "WHERE tc.table_name=%s AND tc.constraint_type='PRIMARY KEY'", (name,))
            pk = [r[0] for r in cur.fetchall()]
            tables[name] = {"columns": cols, "pk": pk, "unique": [], "fks": []}
        return {"status": "ok", "tables": tables, "provider": "postgres"}
    finally:
        conn.close()


def validate_registry(registry: dict, schema: dict, whitelist: list[str] | None = None) -> dict:
    """校验 registry 中 DB 关系（表/列），返回 verified/table_missing/column_missing。"""
    allowed = {str(t).lower() for t in (whitelist or [])}
    actual = {k.lower(): v for k, v in (schema.get("tables") or {}).items()}
    results: list[dict] = []
    for intf in registry.get("interfaces") or []:
        for touch in (intf.get("db") or {}).get("tables_touched") or []:
            table = str(touch.get("table") or "")
            key = table.lower()
            if allowed and key not in allowed:
                continue
            if key not in actual:
                results.append({"api_id": intf.get("id"), "table": table,
                                "status": "table_missing", "columns_missing": []})
                continue
            cols = {c.lower() for c in (actual[key].get("columns") or {})}
            requested = [str(c) for c in touch.get("columns") or []]
            missing = [c for c in requested if c.lower() not in cols]
            results.append({
                "api_id": intf.get("id"), "table": table,
                "status": "column_missing" if missing else "verified",
                "columns_missing": missing,
                "columns_source": touch.get("column_source"),
            })
    summary = {"checked": len(results), "verified": 0, "table_missing": 0,
               "column_missing": 0}
    for r in results:
        summary[r["status"]] = summary.get(r["status"], 0) + 1
    return {"status": schema.get("status"), "provider": schema.get("provider"),
            "summary": summary, "results": results,
            "tables": sorted(actual.keys())}
