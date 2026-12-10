"""测试数据构造三档分类（N25）。

- A 构造数据（generate）：临时生成、现用现弃，复用变量池生成策略
  （timestamp / uuid / random_int / random_string / large_payload / literal）。
- B 真实数据（db）：从被测库 SELECT 真实数据（只读，禁止写操作）。
- C 可复用数据（preset）：预置固定值，跨用例复用（如稳定测试账号、种子主键）。

fixtures 在场景加载后、任何 step 执行前统一求值，结果写入变量池供
`${name}` 引用。required fixture 未解析时记入 unresolved，由 runner 将
消费该变量的 step 标为 dependency_skipped（前置条件不满足，不计缺陷）。
"""
from __future__ import annotations

import logging
from typing import Any

from .db_helper import DbHelper
from .variable_pool import VariablesPool

log = logging.getLogger("engine.fixtures")

TIER_A = "A"
TIER_B = "B"
TIER_C = "C"

_TIER_SOURCE = {TIER_A: "generate", TIER_B: "db", TIER_C: "preset"}
_SOURCE_TIER = {v: k for k, v in _TIER_SOURCE.items()}
_FAILED_STATUS = {"missing_value", "not_found", "db_unavailable", "error"}


def _preview(value: Any, limit: int = 100) -> str:
    text = value if isinstance(value, str) else repr(value)
    return text[:limit] if text else ""


def _resolve_tier(fixture: dict) -> str:
    tier = str(fixture.get("tier") or "").upper()
    if tier in _TIER_SOURCE:
        return tier
    source = str(fixture.get("source") or "").lower()
    return _SOURCE_TIER.get(source, TIER_A)


def _query_fixture(fixture: dict, name: str, vars_pool: VariablesPool,
                   db_helper: DbHelper, record: dict) -> None:
    """B 档：从 DB 只读查询真实数据。"""
    query = fixture.get("query")
    column = fixture.get("column")
    if not query:
        record.update(status="missing_value", details="B 档需要 query（SELECT-only）")
        return
    if not db_helper.connect():
        record.update(status="db_unavailable", details="DB 未连接，B 档真实数据不可用")
        return

    params_raw = fixture.get("query_params")
    params: tuple = ()
    if params_raw is not None:
        resolved = vars_pool.resolve(params_raw)
        if isinstance(resolved, (list, tuple)):
            params = tuple(resolved)
        else:
            params = (resolved,)

    rows = db_helper.query(vars_pool.resolve(query), params)
    if not rows:
        record.update(status="not_found", details="查询无结果（真实数据不存在）")
        return

    row = rows[0]
    value: Any = None
    if column:
        if isinstance(row, dict):
            value = row.get(column)
            if value is None:
                for key, val in row.items():
                    if str(key).lower() == str(column).lower():
                        value = val
                        break
    elif isinstance(row, dict):
        value = next(iter(row.values()), None)
    else:
        value = row

    if value is None:
        record.update(status="not_found", details=f"结果中无列 {column or '(首列)'}")
        return

    vars_pool.set(name, value, source="fixture:B")
    record.update(status="queried", value_preview=_preview(value), rows=len(rows))


def load_fixtures(fixtures: list[dict] | None, vars_pool: VariablesPool,
                  db_helper: DbHelper) -> dict:
    """求值 fixtures 并写入变量池，返回使用记录。"""
    records: list[dict] = []
    unresolved: list[str] = []
    tier_counts = {TIER_A: 0, TIER_B: 0, TIER_C: 0}

    for fixture in fixtures or []:
        if not isinstance(fixture, dict):
            continue
        name = fixture.get("name")
        if not name:
            continue
        tier = _resolve_tier(fixture)
        required = bool(fixture.get("required", True))
        record = {
            "name": name,
            "tier": tier,
            "source": _TIER_SOURCE[tier],
            "required": required,
            "status": "unknown",
            "value_preview": "",
        }
        tier_counts[tier] += 1

        try:
            if tier == TIER_C:
                if "value" in fixture:
                    value = vars_pool.resolve(fixture.get("value"))
                    vars_pool.set(name, value, source="fixture:C")
                    record.update(status="preset", value_preview=_preview(value))
                else:
                    record.update(status="missing_value", details="C 档需要 value")
            elif tier == TIER_B:
                _query_fixture(fixture, name, vars_pool, db_helper, record)
            else:
                value = vars_pool.apply_generator(name, fixture)
                record.update(status="generated", value_preview=_preview(value))
        except Exception as exc:  # 单条 fixture 失败不阻断其余构造
            log.warning("fixture '%s' (%s) 求值失败: %s", name, tier, exc)
            record.update(status="error", details=str(exc))

        if record["status"] in _FAILED_STATUS and required:
            unresolved.append(name)
        records.append(record)

    if unresolved:
        log.warning("N25 required fixture 未解析: %s", ", ".join(unresolved))

    return {"records": records, "unresolved": unresolved, "tiers": tier_counts}
