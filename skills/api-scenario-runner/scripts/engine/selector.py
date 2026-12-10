"""分类元数据精细筛选（N23）。

用例标 env/priority/suite/tags/scenario_type，select_cases 按组合筛选，
同一用例仓库切不同运行集合（smoke/regression/变更集）。

设计原则：
- 纯标准库，零第三方依赖。
- 筛选是**纯函数**：不改变场景，只返回命中子集；未匹配场景标 filtered_out。
- 多条件为 AND 语义（交集）；tags 内为 OR 语义（任一命中即匹配该 tags 条件）。
- 未指定条件时返回全部（空筛选 = 全量，不隐式改变行为）。
"""
from __future__ import annotations

from typing import Any


def select_cases(scenarios: list[dict], env: str | None = None,
                 suite: str | None = None, priority: str | None = None,
                 scenario_type: str | None = None,
                 tags: list[str] | None = None) -> dict[str, Any]:
    """按元数据组合筛选场景。

    返回 {selected: [...], filtered_out: [...], filter: {...}, total, selected_count}。
    """
    filter_spec = {
        "env": env, "suite": suite, "priority": priority,
        "scenario_type": scenario_type, "tags": tags or [],
    }
    selected: list[dict] = []
    filtered_out: list[dict] = []
    for sc in scenarios:
        if _match(sc, env, suite, priority, scenario_type, tags):
            selected.append(sc)
        else:
            filtered_out.append(sc)
    return {
        "filter": filter_spec,
        "total": len(scenarios),
        "selected": selected,
        "selected_count": len(selected),
        "filtered_out": filtered_out,
    }


def _match(sc: dict, env: str | None, suite: str | None,
           priority: str | None, scenario_type: str | None,
           tags: list[str] | None) -> bool:
    # AND 语义
    if env is not None and str(sc.get("env", "")).lower() != env.lower():
        return False
    if suite is not None and str(sc.get("suite", "")).lower() != suite.lower():
        return False
    if priority is not None and str(sc.get("priority", "")).lower() != priority.lower():
        return False
    if scenario_type is not None and str(sc.get("scenario_type", "")).lower() != scenario_type.lower():
        return False
    if tags:
        sc_tags = {str(t).lower() for t in (sc.get("tags") or [])}
        if not (sc_tags & {str(t).lower() for t in tags}):
            return False  # tags 内 OR 语义
    return True
