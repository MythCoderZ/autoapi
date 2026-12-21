"""cleanup_plan 顺序确定性回归测试。

`_cleanup_plan` 内部用 set 收集表名，若直接迭代会随 PYTHONHASHSEED 变化，
导致同一份输入多次运行产出不同的清理顺序。此处用不同哈希种子的子进程比对。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[3]
MODELER_SCRIPTS = API_ROOT / "skills" / "api-scenario-modeler" / "scripts"

_DRIVER = """
import json, sys
sys.path.insert(0, sys.argv[1])
from flow_stage import _cleanup_plan

plan = {"chains": [{"api_ids": ["POST /orders", "POST /items", "POST /refunds",
                                "POST /addresses", "POST /products"]}]}
registry = {"cross_table_deps": [{"from": "orders", "to": "order_item"},
                                 {"from": "orders", "to": "refunds"}]}
interfaces = [
    {"id": "POST /orders", "db": {"tables_touched": [{"table": "orders"}]}},
    {"id": "POST /items", "db": {"tables_touched": [{"table": "order_item"}]}},
    {"id": "POST /refunds", "db": {"tables_touched": [{"table": "refunds"}]}},
    {"id": "POST /addresses", "db": {"tables_touched": [{"table": "address"}]}},
    {"id": "POST /products", "db": {"tables_touched": [{"table": "product"}]}},
]
print(json.dumps(_cleanup_plan(plan, registry, interfaces), ensure_ascii=False))
"""


def _run(seed: str) -> list[dict]:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    out = subprocess.run([sys.executable, "-c", _DRIVER, str(MODELER_SCRIPTS)],
                         capture_output=True, text=True, env=env, timeout=120)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_cleanup_order_stable_across_hash_seeds():
    first = _run("0")
    second = _run("1")
    assert first == second


def test_cleanup_order_children_before_parents():
    rows = _run("0")
    tables = [r["table"] for r in rows]
    assert sorted(tables) == sorted({"orders", "order_item", "refunds",
                                     "address", "product"})
    # 清理顺序必须反向于依赖：子表先删，父表后删
    assert tables.index("order_item") < tables.index("orders")
    assert tables.index("refunds") < tables.index("orders")
    assert [r["order"] for r in rows] == list(range(1, len(rows) + 1))
