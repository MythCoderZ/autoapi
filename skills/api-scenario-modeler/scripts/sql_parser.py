#!/usr/bin/env python3
"""sql_parser — 列级 SQL/ORM 解析（P1，只读）。

覆盖：
- JPA 实体 @Table/@Column/@JoinColumn（表/列/主键/唯一/类型）；
- Spring Data 派生查询方法（findByXxxAndYyy → where 列）；
- MyBatis XML 的 select/insert/update/delete（表与列，含别名与动态标签的粗粒度提取）。

输出仅作为绑定与校验证据（sql_source），不改写 registry 静态 confidence。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_JAVA_ANNOT_TABLE = re.compile(r'@Table\s*\(\s*name\s*=\s*"([^"]+)"')
_JAVA_COLUMN = re.compile(
    r'@Column\s*\(([^)]*)\)\s*(?:@[A-Za-z0-9_.]+(?:\([^)]*\))?\s*)*'
    r'private\s+([A-Za-z0-9_<>.\[\]]+)\s+([A-Za-z0-9_]+)\s*;', re.S)
_JAVA_JOIN = re.compile(
    r'@JoinColumn\s*\(\s*name\s*=\s*"([^"]+)"[^)]*\)\s*'
    r'private\s+([A-Za-z0-9_<>.\[\]]+)\s+([A-Za-z0-9_]+)\s*;', re.S)
_JAVA_ID = re.compile(r'@Id\b')
_JAVA_FIELD = re.compile(r'private\s+([A-Za-z0-9_<>.\[\]]+)\s+([A-Za-z0-9_]+)\s*;')
_REPO_IFACE = re.compile(
    r'interface\s+(\w+)\s+extends\s+\w*Repository\s*<\s*(\w+)\s*,')
_REPO_METHOD = re.compile(
    r'\b(find|read|get|count|exists|delete|remove)([A-Z]\w*)?\s*\(', re.M)
_MYBATIS_STMT = re.compile(
    r'<(select|insert|update|delete)\s+id\s*=\s*"([^"]+)"[^>]*>(.*?)</\1>', re.S | re.I)

_QUERY_SUFFIXES = (
    "GreaterThanEqual", "LessThanEqual", "GreaterThan", "LessThan", "Between",
    "Containing", "StartingWith", "EndingWith", "IgnoreCase", "IsNotNull",
    "IsNull", "NotNull", "In", "NotIn", "True", "False", "Like", "OrderById",
    "Asc", "Desc", "Not", "Is",
)


def _snake(name: str) -> str:
    s = re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()
    return s.strip("_")


def _java_type(raw: str) -> str:
    t = raw.split("<")[-1].replace(">", "").strip()
    return {
        "Long": "bigint", "Integer": "int", "int": "int", "long": "bigint",
        "String": "varchar", "BigDecimal": "decimal", "Boolean": "boolean",
        "boolean": "boolean", "LocalDateTime": "timestamp", "LocalDate": "date",
        "Double": "double", "Float": "float",
    }.get(t, t.lower())


def _parse_entity(path: Path) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    if "@Entity" not in text:
        return None
    m = _JAVA_ANNOT_TABLE.search(text)
    if not m:
        cm = re.search(r'class\s+(\w+)', text)
        if not cm:
            return None
        table = _snake(cm.group(1))
        table_source = "class_name"
    else:
        table = m.group(1)
        table_source = "annotation"

    columns: dict[str, str] = {}
    types: dict[str, str] = {}
    unique: list[str] = []
    pk: list[str] = []

    for cm in _JAVA_COLUMN.finditer(text):
        attrs, jtype, field = cm.group(1), cm.group(2), cm.group(3)
        nm = re.search(r'name\s*=\s*"([^"]+)"', attrs)
        col = nm.group(1) if nm else _snake(field)
        columns[field] = col
        types[col] = _java_type(jtype)
        if re.search(r"unique\s*=\s*true", attrs):
            unique.append(col)

    for jm in _JAVA_JOIN.finditer(text):
        col, jtype, field = jm.group(1), jm.group(2), jm.group(3)
        columns[field] = col
        types[col] = _java_type(jtype)

    # 未写 @Column 的字段按驼峰转下划线补齐（排除 static/final/常量）
    for fm in _JAVA_FIELD.finditer(text):
        jtype, field = fm.group(1), fm.group(2)
        if field in columns or field.startswith("serialVersionUID"):
            continue
        columns[field] = _snake(field)
        types.setdefault(columns[field], _java_type(jtype))

    # @Id 所在字段（粗略取 @Id 之后第一个 private 字段）
    for idm in _JAVA_ID.finditer(text):
        tail = text[idm.end(): idm.end() + 400]
        fm = _JAVA_FIELD.search(tail)
        if fm and fm.group(2) in columns:
            pk.append(columns[fm.group(2)])
            break

    return {
        "entity_class": path.stem,
        "table": table,
        "columns": columns,
        "column_types": types,
        "pk": pk,
        "unique": unique,
        "sql_source": f"jpa:{path.name}",
        "table_source": table_source,
    }


def _parse_repository(path: Path, entity_table: dict[str, str]) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    im = _REPO_IFACE.search(text)
    if not im:
        return None
    repo, entity = im.group(1), im.group(2)
    table = entity_table.get(entity, _snake(entity))
    methods: dict[str, dict] = {}
    for mm in _REPO_METHOD.finditer(text):
        prefix = mm.group(1)
        suffix = mm.group(2) or ""
        full_name = prefix + suffix
        where_cols: list[str] = []
        order_cols: list[str] = []
        cond = suffix.split("By", 1)[1] if "By" in suffix else ""
        if "OrderBy" in cond:
            cond, order = cond.split("OrderBy", 1)
            for part in re.split(r"And|Or", order):
                part = re.sub(r"(Asc|Desc)$", "", part)
                if part:
                    order_cols.append(_snake(_strip_suffix(part)))
        for part in re.split(r"And|Or", cond):
            if part:
                where_cols.append(_snake(_strip_suffix(part)))
        op = ("READ" if prefix in ("find", "read", "get", "count", "exists")
              else "DELETE")
        methods[full_name] = {
            "operation": op, "where": where_cols, "order_by": order_cols,
            "sql_source": f"repository:{path.stem}#{full_name}",
        }
    methods.setdefault("save", {"operation": "INSERT", "where": [], "order_by": [],
                                "sql_source": f"repository:{path.stem}#save"})
    methods.setdefault("saveAll", {"operation": "INSERT", "where": [], "order_by": [],
                                   "sql_source": f"repository:{path.stem}#saveAll"})
    return {"repository": repo, "entity": entity, "table": table, "methods": methods}


def _strip_suffix(part: str) -> str:
    changed = True
    while changed:
        changed = False
        for suf in _QUERY_SUFFIXES:
            if part.endswith(suf) and len(part) > len(suf):
                part = part[: -len(suf)]
                changed = True
    return part


def _parse_mybatis(path: Path) -> list[dict]:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    out = []
    for m in _MYBATIS_STMT.finditer(text):
        op, sid, body = m.group(1).lower(), m.group(2), m.group(3)
        tables = []
        for tm in re.finditer(
                r'\b(?:from|into|update|join)\s+([A-Za-z_][\w.]*)', body, re.I):
            t = tm.group(1).split(".")[-1].strip("`")
            if t and t.upper() not in ("SELECT", "WHERE"):
                tables.append(t)
        columns = []
        cm = re.search(r'\binsert\s+into\s+[\w.]+\s*\(([^)]+)\)', body, re.I)
        if cm:
            columns = [c.strip().strip("`").split(".")[-1]
                       for c in cm.group(1).split(",") if c.strip()]
        cm = re.search(r'\bset\s+(.+?)(?:\bwhere\b|$)', body, re.I | re.S)
        if cm:
            columns += re.findall(r'([A-Za-z_]\w*)\s*=', cm.group(1))
        wm = re.search(r'\bwhere\s+(.+?)(?:\border\s+by\b|$)', body, re.I | re.S)
        if wm:
            columns += re.findall(r'([A-Za-z_]\w*)\s*(?:=|<|>|like\b|in\b)', wm.group(1), re.I)
        for t in dict.fromkeys(tables):
            out.append({
                "table": t, "operation": {"select": "READ", "insert": "INSERT",
                                          "update": "UPDATE", "delete": "DELETE"}[op],
                "columns": sorted(set(c for c in columns if c)),
                "sql_source": f"mybatis:{path.name}#{sid}",
            })
    return out


def parse_project(src_root: str) -> dict:
    root = Path(src_root)
    if not root.exists():
        return {"tables": {}, "repositories": {}, "mybatis": [], "stats": {"parsed": False}}

    entities = []
    repos = []
    for p in root.rglob("*.java"):
        # C9: 每个 .java 只读一次，避免同一文件两次 IO
        text = _safe_read(p)
        if "@Entity" in text:
            e = _parse_entity(p)
            if e:
                entities.append(e)
        if "Repository<" in text:
            repos.append(p)
    entity_table = {e["entity_class"]: e["table"] for e in entities}
    repositories = {}
    for p in repos:
        r = _parse_repository(p, entity_table)
        if r:
            repositories[r["repository"]] = r
    mybatis = []
    for p in root.rglob("*.xml"):
        xml_text = _safe_read(p).lower()
        if "<mapper" in xml_text or "<select" in xml_text:
            mybatis.extend(_parse_mybatis(p))

    tables = {e["table"]: {**e, "columns_inv": {v: k for k, v in e["columns"].items()}}
              for e in entities}
    return {
        "tables": tables,
        "repositories": repositories,
        "mybatis": mybatis,
        "stats": {"entities": len(entities), "repositories": len(repositories),
                  "mybatis_statements": len(mybatis)},
    }


def attach_columns(registry: dict, index: dict) -> dict:
    """把列级证据附加到 registry 的 db.tables_touched（内存中，不改静态 confidence）。"""
    tables = index.get("tables") or {}
    repos = index.get("repositories") or {}
    touched = 0
    for intf in registry.get("interfaces") or []:
        for touch in (intf.get("db") or {}).get("tables_touched") or []:
            table = touch.get("table") or ""
            info = tables.get(table)
            if not info:
                continue
            evidence = str(touch.get("evidence") or "")
            rm = re.search(r"(\w+Repository)\.(\w+)", evidence)
            cols: list[str] = []
            source = "none"
            if rm and rm.group(1) in repos:
                method = repos[rm.group(1)]["methods"].get(rm.group(2)) or {}
                if method:
                    op = method.get("operation")
                    if op == "READ":
                        cols = list(method.get("where") or []) + list(method.get("order_by") or [])
                        source = "repository_derived"
                    else:
                        cols = list(info["columns"].values())
                        source = "entity_all"
            if not cols:
                cols = list(info["columns"].values())
                source = "entity_all"
            touch["columns"] = sorted(set(cols))
            touch["column_source"] = source
            touch["sql_source"] = info.get("sql_source")
            touched += 1
    return {"touched": touched}


def _safe_read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
