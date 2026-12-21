"""full-flow 借鉴项收尾回归（B1 模板接线 / A4 运行时规则消费）。

覆盖：
  - B1：coverage_gap.markdown.tpl 可被渲染；占位符不全时返回 None 由调用方降级
  - B1：模板上下文只声明「未接入」的数据源，不臆造表级/边级数字
  - A4：`layer=runtime` 的人工业务规则只在命中本轮执行接口时进入报告
"""
from __future__ import annotations

import sys
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[3]
PIPELINE_SCRIPTS = API_ROOT / "skills" / "api-test-pipeline" / "scripts"
RUNNER_SCRIPTS = API_ROOT / "skills" / "api-scenario-runner" / "scripts"
for _p in (PIPELINE_SCRIPTS, RUNNER_SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import orchestrator  # noqa: E402
import engine_runner  # noqa: E402


_TPL = """# tpl

```markdown
# 覆盖率缺口报告 — {{project_name}}

> API 总数：{{total_interfaces}}
> 接口覆盖：{{covered_interfaces}}（{{interface_coverage}}）

{{uncovered_interfaces_table}}
```
"""


# ── B1：模板渲染 ───────────────────────────────────────────────────

class TestCoverageGapTemplate:
    def test_renders_fenced_template(self):
        out = orchestrator.render_coverage_gap_report(
            _TPL, {"project_name": "demo", "total_interfaces": 10,
                   "covered_interfaces": 8, "interface_coverage": "80.00%",
                   "uncovered_interfaces_table": "| `GET /x` | C | - | P2 | 未生成场景 |"})
        assert out is not None
        assert "demo" in out and "80.00%" in out
        assert "{{" not in out
        assert out.startswith("# 覆盖率缺口报告")

    def test_missing_placeholder_returns_none(self):
        assert orchestrator.render_coverage_gap_report(
            _TPL, {"project_name": "demo"}) is None

    def test_empty_template_returns_none(self):
        assert orchestrator.render_coverage_gap_report("", {}) is None

    def test_repo_template_is_renderable(self):
        """仓库内的真实模板必须能被 render 覆盖（防止模板与上下文再次脱节）。"""
        tpl_path = (API_ROOT / "skills" / "api-scenario-modeler" / "templates"
                    / "coverage_gap.markdown.tpl")
        registry = {"project": {"name": "demo"}, "interfaces": [
            {"id": "GET /a", "method": "GET", "controller": "A"},
            {"id": "POST /b", "method": "POST", "controller": "B"},
        ]}
        coverage = {"total_apis_in_registry": 2, "covered_api_ids": ["GET /a"],
                    "generated_coverage": {"covered_apis": 1, "coverage_rate": 0.5},
                    "uncovered_api_ids": ["POST /b"],
                    "uncovered_reason": {"not_generated": ["POST /b"]}}
        rendered = orchestrator.render_coverage_gap_report(
            tpl_path.read_text(encoding="utf-8"),
            orchestrator.build_coverage_gap_context(registry, coverage))
        assert rendered is not None
        assert "`POST /b`" in rendered
        assert "未接入" in rendered


class TestCoverageGapContext:
    def test_rows_carry_controller_tables_and_priority(self):
        registry = {"interfaces": [{
            "id": "POST /orders", "method": "POST", "controller": "OrderController",
            "db": {"tables_touched": [{"table": "orders"}]},
        }]}
        coverage = {"total_apis_in_registry": 1,
                    "generated_coverage": {"covered_apis": 0, "coverage_rate": 0.0},
                    "uncovered_api_ids": ["POST /orders"],
                    "uncovered_reason": {"generated_but_failed": ["POST /orders"]}}
        ctx = orchestrator.build_coverage_gap_context(registry, coverage)
        row = ctx["uncovered_interfaces_table"]
        assert "OrderController" in row and "orders" in row
        assert "P1" in row and "生成但执行失败" in row
        assert ctx["covered_tables"] == "未接入"

    def test_method_coverage_from_registry(self):
        registry = {"interfaces": [
            {"id": "GET /a", "method": "GET"},
            {"id": "POST /b", "method": "POST"},
        ]}
        coverage = {"covered_api_ids": ["GET /a"]}
        ctx = orchestrator.build_coverage_gap_context(registry, coverage)
        assert ctx["covered_methods"] == 1
        assert ctx["total_methods"] == 2
        assert ctx["method_coverage"] == "50.00%"


# ── A4：运行时控制层规则消费 ───────────────────────────────────────

class TestRuntimeKnowledge:
    def _bk(self):
        return {"entries": [
            {"api_id": "POST /orders", "kind": "implicit_constraint",
             "layer": "runtime", "field": "amount", "claim": "金额上限 50000",
             "confirmed_by": "zhangsan"},
            {"api_id": "POST /orders", "kind": "business_note",
             "layer": "eligibility", "claim": "仅 VIP 可用"},
            {"api_id": "POST /unrelated", "kind": "implicit_constraint",
             "layer": "runtime", "claim": "本轮未执行"},
        ]}

    def _reports(self):
        return [{"scenario_id": "s1", "steps": [
            {"api_id": "POST /orders", "status": "passed"}]}]

    def test_only_runtime_entries_on_executed_api(self):
        items = engine_runner.collect_runtime_knowledge(self._bk(), self._reports())
        assert len(items) == 1
        item = items[0]
        assert item["api_id"] == "POST /orders"
        assert item["claim"] == "金额上限 50000"
        assert item["status"] == "unverified"
        assert item["confirmed_by"] == "zhangsan"

    def test_no_business_knowledge_returns_empty(self):
        assert engine_runner.collect_runtime_knowledge(None, self._reports()) == []

    def test_no_layer_entries_returns_empty(self):
        bk = {"entries": [{"api_id": "POST /orders", "claim": "未分层"}]}
        assert engine_runner.collect_runtime_knowledge(bk, self._reports()) == []
