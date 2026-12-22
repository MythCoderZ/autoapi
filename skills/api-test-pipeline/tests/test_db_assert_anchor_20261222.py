"""DB 断言 anchor 补全回归（第 19 章遗留①）。

守护 `modeler._attach_db_assert_anchors`：把 db_asserts.where 里的 ${var}
锚定到 consumes_context 声明的上游产出，让 runner R2 fail-closed 能查库验证；
无上游产出的 literal / where=null 保持原样，不编造 anchor。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for _p in (ROOT / "skills" / "api-scenario-modeler" / "scripts",):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import modeler  # noqa: E402


def _da(where, **kw):
    d = {"table": "orders", "operator": "exists", "where": where}
    d.update(kw)
    return d


class TestAttachDbAssertAnchors:
    def test_anchors_where_var_from_ctx_binding(self):
        step = {
            "db_asserts": [_da("id = ${id}")],
            "consumes_context": [{
                "ref": "${ctx:POST /api/orders@OrderController:39:data.apiId}",
                "request_param": "id", "response_field": "data.apiId",
            }],
        }
        r = modeler._attach_db_assert_anchors([step])
        assert r["anchored"] == 1
        a = step["db_asserts"][0]["anchor"]
        # producer_api 含行号，贪婪匹配到最后一个冒号（与 runner variable_pool 同口径）
        assert a["from_step"] == "POST /api/orders@OrderController:39"
        assert a["from_field"] == "data.apiId"
        assert a["column"] == "id"

    def test_literal_where_without_ctx_stays_unanchored(self):
        """where 有变量但无上游绑定 → 不补 anchor（fail closed，不编造证据）。"""
        step = {"db_asserts": [_da("id = ${id}")], "consumes_context": []}
        r = modeler._attach_db_assert_anchors([step])
        assert r["anchored"] == 0
        assert "anchor" not in step["db_asserts"][0]

    def test_where_null_stays_unanchored(self):
        """INSERT 断言 where=null 无可锚定变量 → 不补（不能伪造主键锚点）。"""
        step = {"db_asserts": [_da(None)], "consumes_context": [{
            "ref": "${ctx:POST /api/orders@OrderController:39:data.apiId}",
            "request_param": "id",
        }]}
        r = modeler._attach_db_assert_anchors([step])
        assert r["anchored"] == 0
        assert "anchor" not in step["db_asserts"][0]

    def test_existing_anchor_not_overwritten(self):
        step = {
            "db_asserts": [_da("id = ${id}", anchor={"from_field": "manual"})],
            "consumes_context": [{
                "ref": "${ctx:POST /api/orders@Order:39:data.apiId}",
                "request_param": "id",
            }],
        }
        r = modeler._attach_db_assert_anchors([step])
        assert r["anchored"] == 0
        assert step["db_asserts"][0]["anchor"] == {"from_field": "manual"}

    def test_no_ctx_ref_is_skipped(self):
        """consumes_context 有绑定但 ref 不是 ctx 表达式 → 不补（无法定位 producer）。"""
        step = {
            "db_asserts": [_da("id = ${id}")],
            "consumes_context": [{"ref": "${id}", "request_param": "id"}],
        }
        r = modeler._attach_db_assert_anchors([step])
        assert r["anchored"] == 0
        assert "anchor" not in step["db_asserts"][0]

    def test_query_assertion_not_touched(self):
        """已用 query + ctx 的断言自带链路证据，不重复补 anchor。"""
        step = {
            "db_asserts": [_da(None, query="SELECT 1 FROM orders WHERE id=${ctx:POST /api/orders@Order:39:data.id}")],
            "consumes_context": [{
                "ref": "${ctx:POST /api/orders@Order:39:data.id}", "request_param": "id",
            }],
        }
        r = modeler._attach_db_assert_anchors([step])
        assert r["anchored"] == 0
