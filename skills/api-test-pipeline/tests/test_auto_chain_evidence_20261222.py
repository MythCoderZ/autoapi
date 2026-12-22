"""自动业务链证据纪律回归（第 19 章遗留②）。

守护：
  - `_replace_param_in_step` 不把已注入的 ${ctx:...} 引用里的 {id} 二次替换成嵌套 ctx
  - 无 param_flows 上游边的路径参数保留 literal，并在 evidence_gaps 如实标注（不编造绑定）
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for _p in (ROOT / "skills" / "api-scenario-modeler" / "scripts",):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import modeler  # noqa: E402


class TestReplaceParamInStep:
    def test_bare_placeholder_does_not_nest_into_ctx_ref(self):
        """producer_api 含 {id} 的 ctx 引用，不得被后续 {id} 替换二次污染。"""
        existing = "${ctx:POST /api/admin/refunds/{id}/review@AdminController:105:data.apiId}"
        # path 里同时有独立 {id} 和已注入的 ctx 引用（其内部也含 {id}）
        step = {"path": f"/api/orders/{{id}}/refunds/{existing}"}
        ref = "${ctx:POST /api/refunds@R:35:data.id}"
        replaced = modeler._replace_param_in_step(step, "id", ref)
        assert replaced is True
        # 独立 {id} 被替换；已注入 ctx 引用保持原样（内部 {id} 不被二次替换）
        assert step["path"].startswith(f"/api/orders/{ref}/refunds/{existing}")
        assert "${ctx:" not in existing[6:], "ctx 引用内部不应出现嵌套 ctx"

    def test_dollar_placeholder_still_replaced(self):
        step = {"path": "/api/orders/${id}/pay"}
        assert modeler._replace_param_in_step(step, "id", "${ctx:P:1:data.id}") is True
        assert step["path"] == "/api/orders/${ctx:P:1:data.id}/pay"

    def test_bare_placeholder_normal_case(self):
        step = {"path": "/api/orders/{id}/pay"}
        assert modeler._replace_param_in_step(step, "id", "42") is True
        assert step["path"] == "/api/orders/42/pay"

    def test_body_param_replaced(self):
        step = {"request": {"body": {"orderId": 1}}}
        assert modeler._replace_param_in_step(step, "orderId", "${ctx:P:1:data.id}") is True
        assert step["request"]["body"]["orderId"] == "${ctx:P:1:data.id}"


class TestAutoChainEvidenceGaps:
    def test_gaps_marked_not_fabricated(self):
        """无上游边时 generate_auto_business_chains 应产出 evidence_gaps，不编造绑定。"""
        # 构造最小 registry/odg：一张表两个 producer（创建 + 带 {id} 的动作）
        intfs = [
            {"id": "POST /api/orders@O:1", "method": "POST", "full_path": "/api/orders",
             "controller": "O", "auth_required": False, "request": {"path_params": [],
             "body_type": "", "body_fields": [], "query_params": [], "fields": []},
             "response": {"status_codes": [200], "body_fields": []},
             "db": {"tables_touched": [{"table": "orders", "operation": "INSERT", "via": "sql"}]}},
            {"id": "POST /api/orders/{id}/pay@O:2", "method": "POST",
             "full_path": "/api/orders/{id}/pay", "controller": "O", "auth_required": False,
             "request": {"path_params": [{"name": "id", "type": "integer"}],
             "body_type": "", "body_fields": [], "query_params": [], "fields": []},
             "response": {"status_codes": [200], "body_fields": []},
             "db": {"tables_touched": [{"table": "orders", "operation": "UPDATE", "via": "sql"}]}},
        ]
        odg = {
            "topological_order": [i["id"] for i in intfs],
            "resource_nodes": [{
                "table_name": "orders", "evidence_kind": "ddl",
                "produced_by": [i["id"] for i in intfs], "consumed_by": [],
            }],
        }
        registry = {"param_flows": [], "auth_flow": {}, "http_status": {"strategy": "body_code"}}
        chains = modeler.generate_auto_business_chains(intfs, odg, registry)
        assert len(chains) == 1
        gaps = chains[0].get("evidence_gaps") or []
        assert gaps, "无 param_flows 边的路径参数应在 evidence_gaps 标注"
        assert any(g["param"] == "id" for g in gaps)
        assert "非本次链路锚定证据" in gaps[0]["reason"]
        # 关键：不得编造 ctx 绑定到 pay 步骤
        pay = next(s for s in chains[0]["steps"] if "pay" in str(s.get("path") or ""))
        assert "${ctx:" not in str(pay.get("path") or ""), "不应编造支付步骤的 ctx 绑定"
