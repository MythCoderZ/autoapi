"""创建型 INSERT 断言自锚回归（审查文档第 20 章仍未处理①）。

证据驱动：detector 既有证据齐备（INSERT trace + 同表 UPDATE/DELETE 主键
path_param + 响应 DTO 字段）才补 extract + anchor；证据不齐保持 fail closed。
runner 侧验证 extract 注入变量后，anchor.from_field 能取到本次创建的主键。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for _p in (ROOT / "skills" / "api-scenario-modeler" / "scripts",
           ROOT / "skills" / "api-scenario-runner" / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import modeler  # noqa: E402


def _intf(iid, method, path, resp_fields, ops, path_params=None):
    return {
        "id": iid, "method": method, "full_path": path, "path": path,
        "controller": "AddressController",
        "request": {"path_params": path_params or []},
        "response": {"body_fields": [
            {"json_name": f, "name": f, "ignored": False} for f in resp_fields
        ]},
        "db": {"tables_touched": ops},
    }


def _registry(interfaces, data_field="data"):
    return {"interfaces": interfaces, "response_format": {"data_field": data_field}}


def _step(iid, table, where=None):
    return {"_api_id": iid, "name": "s1", "path": "/api/addresses",
            "db_asserts": [{"table": table, "operator": "exists", "where": where}]}


CREATE = _intf(
    "POST /api/addresses@AddressController:39", "POST", "/api/addresses",
    ["id", "userId"], [{"table": "address", "operation": "INSERT", "via": "controller_service_trace"}],
)
DELETE = _intf(
    "DELETE /api/addresses/{id}@AddressController:52", "DELETE", "/api/addresses/{id}",
    [], [{"table": "address", "operation": "DELETE", "via": "controller_service_trace"}],
    path_params=[{"name": "id"}],
)


class TestInsertAnchorEvidence:
    def test_anchors_when_evidence_complete(self):
        steps = [_step(CREATE["id"], "address")]
        out = modeler._attach_insert_db_assert_evidence(steps, _registry([CREATE, DELETE]))
        assert out["anchored"] == 1
        da = steps[0]["db_asserts"][0]
        assert da["anchor"]["from_field"] == "created_address_id"
        assert da["anchor"]["column"] == "id"
        assert da["anchor"]["anchor_kind"] == "self_response_pk"
        assert steps[0]["extract"][0]["jsonpath"] == "$.data.id"
        assert steps[0]["extract"][0]["required"] is False
        assert da["where"] == "id = ${created_address_id}"

    def test_no_sibling_pk_trace_stays_unanchored(self):
        # 只有 INSERT，没有同表 UPDATE/DELETE 主键证据 → 不补
        steps = [_step(CREATE["id"], "address")]
        out = modeler._attach_insert_db_assert_evidence(steps, _registry([CREATE]))
        assert out["anchored"] == 0
        assert "anchor" not in steps[0]["db_asserts"][0]
        assert "extract" not in steps[0]

    def test_no_response_pk_field_stays_unanchored(self):
        no_pk = _intf(CREATE["id"], "POST", "/api/addresses", ["userId", "receiver"],
                      CREATE["db"]["tables_touched"])
        steps = [_step(CREATE["id"], "address")]
        out = modeler._attach_insert_db_assert_evidence(steps, _registry([no_pk, DELETE]))
        assert out["anchored"] == 0
        assert "anchor" not in steps[0]["db_asserts"][0]

    def test_path_inference_insert_is_not_evidence(self):
        fake = _intf(CREATE["id"], "POST", "/api/addresses", ["id"],
                     [{"table": "address", "operation": "INSERT", "via": "path_inference"}])
        steps = [_step(CREATE["id"], "address")]
        out = modeler._attach_insert_db_assert_evidence(steps, _registry([fake, DELETE]))
        assert out["anchored"] == 0

    def test_existing_anchor_not_overwritten(self):
        steps = [_step(CREATE["id"], "address")]
        steps[0]["db_asserts"][0]["anchor"] = {"from_field": "upstream", "column": "id"}
        out = modeler._attach_insert_db_assert_evidence(steps, _registry([CREATE, DELETE]))
        assert out["anchored"] == 0
        assert steps[0]["db_asserts"][0]["anchor"]["from_field"] == "upstream"
        assert "extract" not in steps[0]

    def test_custom_data_field_jsonpath(self):
        steps = [_step(CREATE["id"], "address")]
        modeler._attach_insert_db_assert_evidence(steps, _registry([CREATE, DELETE], data_field="result"))
        assert steps[0]["extract"][0]["jsonpath"] == "$.result.id"

    def test_duplicate_var_not_readded(self):
        steps = [_step(CREATE["id"], "address")]
        steps[0]["extract"] = [{"name": "created_address_id", "jsonpath": "$.data.id"}]
        out = modeler._attach_insert_db_assert_evidence(steps, _registry([CREATE, DELETE]))
        assert out["anchored"] == 0
        assert len(steps[0]["extract"]) == 1


class TestSelfAnchorRunnerResolution:
    def test_extract_then_anchor_resolves_created_pk(self):
        from engine.extractor import extract_vars
        from engine.variable_pool import VariablesPool
        from engine.db_helper import _resolve_anchor_value

        class _Resp:
            status_code = 200
            headers = {}
            text = ""

            def json(self):
                return {"code": 0, "data": {"id": 98765}}

        pool = VariablesPool()
        resp = _Resp()
        results = extract_vars(resp, [{"name": "created_address_id",
                                       "jsonpath": "$.data.id", "required": False}], pool)
        assert results[0]["extracted"] is True
        value, err = _resolve_anchor_value({"from_field": "created_address_id", "column": "id"}, pool)
        assert err == ""
        assert value == 98765

    def test_unresolved_self_anchor_fails_closed(self):
        from engine.variable_pool import VariablesPool
        from engine.db_helper import _resolve_anchor_value

        pool = VariablesPool()
        value, err = _resolve_anchor_value({"from_field": "created_address_id", "column": "id"}, pool)
        assert value is None
        assert "未解析" in err
