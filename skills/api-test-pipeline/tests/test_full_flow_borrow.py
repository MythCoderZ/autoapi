"""full-flow 借鉴项回归测试（B2 多段路径匹配 / M2 未解析入参留证 / M1 反向编排）。

覆盖：
  - B2：多段占位符折叠为 {param+}，多段通配匹配保守启用，单段口径不变
  - M2：runner 侧 unresolved_links 只统计被 needs_input 门禁阻断的步骤
  - M1：从目标接口反推依赖链（param_flows / 同实体创建型上游），
        无法解析的必需参数进 unresolved_required 而非填默认值
"""
from __future__ import annotations

import sys
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[3]
MODELER_SCRIPTS = API_ROOT / "skills" / "api-scenario-modeler" / "scripts"
RUNNER_SCRIPTS = API_ROOT / "skills" / "api-scenario-runner" / "scripts"
for _p in (MODELER_SCRIPTS, RUNNER_SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import engine_runner  # noqa: E402
from flow_chain import build_reverse_chain  # noqa: E402


# ── B2：多段路径参数模糊匹配 ───────────────────────────────────────

class TestPathFolding:
    def test_single_segment_placeholder_folded(self):
        fold = engine_runner._fold_path_template
        assert fold("GET /api/orders/123@OrderController:53") == "GET /api/orders/{param}"
        assert fold("GET /api/orders/{id}@OrderController:53") == "GET /api/orders/{param}"

    def test_multi_segment_placeholder_folded(self):
        fold = engine_runner._fold_path_template
        assert fold("GET /api/{module:.+}/orders") == "GET /api/{param+}/orders"
        assert fold("GET /api/files/{filename:.+}@FileController:34") == \
            "GET /api/files/{param+}"


class TestPathMatch:
    def test_exact_prefix_still_matches(self):
        assert engine_runner._path_matches("GET /api/orders/{param}",
                                           "GET /api/orders/{param}")

    def test_multi_segment_wildcard_matches_dynamic_prefix(self):
        assert engine_runner._path_matches("GET /api/m1/m2/orders",
                                           "GET /api/{param+}/orders")

    def test_multi_segment_wildcard_needs_at_least_one_segment(self):
        assert not engine_runner._path_matches("GET /api/orders",
                                               "GET /api/{param+}/orders")

    def test_method_must_agree(self):
        assert not engine_runner._path_matches("POST /api/m1/orders",
                                               "GET /api/{param+}/orders")

    def test_conservative_without_multi_segment_placeholder(self):
        # registry 未声明多段占位时不得启用通配，避免过度合并不同端点
        assert not engine_runner._path_matches("GET /api/orders/1",
                                               "GET /api/orders")


# ── M2：未解析入参留证 ─────────────────────────────────────────────

class TestUnresolvedLinks:
    def test_collects_only_blocked_steps(self):
        reports = [{
            "scenario_id": "flow_orders_1",
            "steps": [
                {"name": "创建订单", "api_id": "POST /api/orders", "status": "passed"},
                {"name": "支付订单", "api_id": "POST /api/orders/{id}/pay",
                 "status": "blocked", "needs_input": True, "input_key": "1_id",
                 "path": "/api/orders/${user_input:1_id}/pay"},
            ],
        }]
        links = engine_runner.collect_unresolved_links(reports)
        assert len(links) == 1
        link = links[0]
        assert link["scenario_id"] == "flow_orders_1"
        assert link["input_key"] == "1_id"
        assert link["api_id"] == "POST /api/orders/{id}/pay"
        assert "未填默认值" in link["note"]

    def test_empty_when_no_blocked_step(self):
        reports = [{"scenario_id": "s1", "steps": [
            {"name": "x", "status": "passed"}]}]
        assert engine_runner.collect_unresolved_links(reports) == []


# ── M1：反向流程编排 ───────────────────────────────────────────────

def _intf(api_id: str, method: str, path: str, *, body=(), response_id=True) -> dict:
    return {
        "id": api_id,
        "method": method,
        "path": path,
        "full_path": path,
        "request": {"path_params": [], "query_params": [], "body_fields": list(body),
                    "header_params": []},
        "response": {"body_fields": [{"json_name": "id"}] if response_id else []},
    }


class TestReverseChain:
    def _registry(self, extra_flows=None) -> dict:
        return {
            "interfaces": [
                _intf("POST /api/orders", "POST", "/api/orders"),
                _intf("GET /api/orders/{id}", "GET", "/api/orders/{id}"),
                _intf("POST /api/orders/{id}/pay", "POST", "/api/orders/{id}/pay"),
            ],
            "param_flows": extra_flows or [],
        }

    def test_same_entity_create_is_used_as_producer(self):
        chain = build_reverse_chain(self._registry(), "POST /api/orders/{id}/pay")
        assert chain is not None
        assert chain["order_source"] == "reverse_target"
        assert [s["api"] for s in chain["steps"]] == ["POST /api/orders",
                                                      "POST /api/orders/{id}/pay"]
        assert chain["dependencies"][0]["rule"] == "same_entity_create"
        assert chain["target_api"] == "POST /api/orders/{id}/pay"

    def test_param_flows_takes_precedence(self):
        registry = {
            "interfaces": [
                _intf("POST /api/orders", "POST", "/api/orders"),
                _intf("POST /api/payments", "POST", "/api/payments",
                      body=[{"name": "orderId", "json_name": "orderId", "required": True}]),
            ],
            "param_flows": [{
                "from": {"api": "POST /api/orders", "field": "data.id"},
                "to": {"api": "POST /api/payments", "param": "orderId"},
            }],
        }
        chain = build_reverse_chain(registry, "POST /api/payments")
        assert chain is not None
        assert [s["api"] for s in chain["steps"]] == ["POST /api/orders",
                                                      "POST /api/payments"]
        assert chain["dependencies"][0]["rule"] == "param_flows"
        assert chain["dependencies"][0]["from_field"] == "data.id"

    def test_unresolved_required_param_is_recorded_not_defaulted(self):
        registry = self._registry()
        registry["interfaces"].append(
            _intf("POST /api/orders/{id}/refund", "POST", "/api/orders/{id}/refund",
                  body=[{"name": "nonce", "json_name": "nonce", "required": True}]))
        chain = build_reverse_chain(registry, "POST /api/orders/{id}/refund")
        assert chain is not None
        unresolved = {(u["location"], u["param"]) for u in chain["unresolved_required"]}
        assert ("body", "nonce") in unresolved
        assert "id" not in {u["param"] for u in chain["unresolved_required"]}

    def test_unknown_target_returns_none(self):
        assert build_reverse_chain(self._registry(), "POST /api/nope") is None

    def test_single_step_chain_is_not_generated(self):
        registry = {"interfaces": [_intf("POST /api/orders", "POST", "/api/orders")],
                    "param_flows": []}
        assert build_reverse_chain(registry, "POST /api/orders") is None


# ── M1 + V2：flow 阶段集成（默认关 / 发布 / 候选留档透传） ────────────

def _flow_registry() -> dict:
    def intf(api_id: str, method: str, path: str) -> dict:
        return {
            "id": api_id, "method": method, "path": path, "full_path": path,
            "controller": "OrderController", "operation_id": api_id,
            "request": {
                "path_params": [{"name": "id"}] if "{id}" in path else [],
                "query_params": [], "body_fields": [], "header_params": [],
            },
            "response": {"body_fields": [{"json_name": "id"}], "primary_type": "object"},
            "auth": {"required": False},
        }
    return {
        "interfaces": [intf("POST /api/orders@C:1", "POST", "/api/orders"),
                       intf("POST /api/orders/{id}/pay@C:2", "POST",
                            "/api/orders/{id}/pay")],
        "param_flows": [],
    }


class TestReverseChainStage:
    def test_target_generates_published_flow_scenario(self, tmp_path):
        from flow_stage import run_flow_stage
        plan = run_flow_stage(_flow_registry(), {"nodes": [], "edges": []}, tmp_path,
                              target_ref="POST /api/orders/{id}/pay",
                              sql_columns_enabled=False, db_schema_enabled=False)
        reverse = plan.get("reverse_chain") or {}
        assert reverse.get("target") == "POST /api/orders/{id}/pay@C:2"
        assert reverse.get("steps") == ["POST /api/orders@C:1",
                                        "POST /api/orders/{id}/pay@C:2"]
        assert Path(reverse["scenario_path"]).is_file()
        text = Path(reverse["scenario_path"]).read_text(encoding="utf-8")
        # 目标接口的 path 参数必须来自上游真实产出，而不是字面量 '1'
        assert "${ctx:POST /api/orders@C:1:id}" in text

    def test_without_target_no_reverse_artifact(self, tmp_path):
        from flow_stage import run_flow_stage
        plan = run_flow_stage(_flow_registry(), {"nodes": [], "edges": []}, tmp_path,
                              sql_columns_enabled=False, db_schema_enabled=False,
                              candidates_enabled=False)
        assert "reverse_chain" not in plan
        assert not (tmp_path / "scenarios" / "flow").exists()


class TestAlternativesInScenario:
    def test_need_review_binding_keeps_alternatives(self):
        from flow_case_builder import build_flow_scenario
        registry = _flow_registry()
        step_interfaces = list(registry["interfaces"])
        inference = {
            "bindings": [{
                "step_index": 1, "target_key": "body.bizNo", "target_type": "body",
                "target_path": "bizNo", "source_kind": "step_response",
                "source_expr": "$.step_0.response.data.extNo",
                "status": "need_review", "reason": "异名同值待确认",
                "evidence": ["sample_response:POST /api/orders@C:1:data.extNo"],
                "value": None,
                "alternatives": [{
                    "api_id": "POST /api/orders@C:1", "step_index": 0,
                    "field": "data.orderNo",
                    "source_expr": "$.step_0.response.data.orderNo",
                    "rule": "sample_response", "evidence_kind": "sample_response",
                }],
            }],
            "unresolved": [], "summary": {},
        }
        chain = {"id": "c1", "name": "反向链", "order_source": "reverse_target",
                 "steps": [{"api": i["id"]} for i in step_interfaces]}
        scenario, entry = build_flow_scenario(
            chain, step_interfaces, registry, {"nodes": [], "edges": []},
            inference, {}, {})
        bindings = scenario["steps"][1]["param_bindings"]
        target = [b for b in bindings if b["target_key"] == "body.bizNo"][0]
        assert target["alternatives"][0]["field"] == "data.orderNo"
        assert entry["summary"]["need_review_with_alternatives"] == 1
