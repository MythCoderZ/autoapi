"""K4 变更即时探针（Meta JiT）测试（借鉴 AI 接口测试平台第 5 篇）。

覆盖：
  - 只对 change_context 波及接口生成探针，DRS 仅作排序
  - 探针断言不含 5xx（5xx 即强捕获）
  - 路径参数无法解析的接口直接跳过（禁止臆造 id）
  - 预算上限生效、场景 id 符合 scenario schema 前缀
  - 汇总区分 caught / discarded
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import yaml

RUNNER_SCRIPTS = Path(__file__).resolve().parents[3] / "skills" / "api-scenario-runner" / "scripts"


def _load_diff_probe():
    path = RUNNER_SCRIPTS / "diff_probe.py"
    spec = importlib.util.spec_from_file_location("diff_probe_mod", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["diff_probe_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


dp = _load_diff_probe()

CHANGE_CONTEXT = {
    "changed_files": ["src/main/java/com/example/OrderService.java",
                      "src/main/java/com/example/PayController.java"],
    "api_references": [
        "POST /api/orders@OrderController:20",
        "POST /api/orders/{id}/pay@OrderController:88",
        "GET /api/orders@OrderController:11",
    ],
    "api_references_with_source": [
        {"id": "POST /api/orders@OrderController:20", "source": "direct"},
        {"id": "POST /api/orders/{id}/pay@OrderController:88", "source": "indirect"},
    ],
}

REGISTRY = {
    "interfaces": [
        {
            "id": "POST /api/orders@OrderController:20",
            "method": "POST",
            "full_path": "/api/orders",
            "request": {
                "path_params": [],
                "body_fields": [
                    {"name": "amount", "json_name": "amount", "type": "private int", "ignored": False},
                    {"name": "memo", "json_name": "memo", "type": "private string", "ignored": False},
                    {"name": "password", "json_name": "password", "type": "private string", "ignored": False},
                ],
            },
        },
        {
            "id": "POST /api/orders/{id}/pay@OrderController:88",
            "method": "POST",
            "full_path": "/api/orders/{id}/pay",
            "request": {"path_params": [{"name": "id"}], "body_fields": [{"name": "amount", "type": "private int"}]},
        },
        {
            "id": "GET /api/orders@OrderController:11",
            "method": "GET",
            "full_path": "/api/orders",
            "request": {"path_params": [],
                        "query_params": [{"name": "status", "type": "private string"},
                                         {"name": "page", "type": "private int"}]},
        },
    ]
}


class TestDiffProbe:
    def test_generate_only_for_changed_apis_and_skips_path_params(self, tmp_path):
        plan = dp.generate(CHANGE_CONTEXT, REGISTRY, str(tmp_path))
        assert plan["drs"]["level"] in ("medium", "high")
        api_ids = {p["api_id"] for p in plan["probes"]}
        # 波及接口里，POST /api/orders 与 GET /api/orders 可探；路径参数接口跳过
        assert "POST /api/orders@OrderController:20" in api_ids
        assert "GET /api/orders@OrderController:11" in api_ids
        assert "POST /api/orders/{id}/pay@OrderController:88" not in api_ids
        skipped = {s["api_id"]: s["reason"] for s in plan["skipped"]}
        assert skipped["POST /api/orders/{id}/pay@OrderController:88"] == "path_params_unresolved"

    def test_scenario_assertions_exclude_5xx_and_mark_ephemeral(self, tmp_path):
        dp.generate(CHANGE_CONTEXT, REGISTRY, str(tmp_path))
        files = list((tmp_path / "scenarios" / "diff_probe").glob("*.yaml"))
        assert files
        for fp in files:
            sc = yaml.safe_load(fp.read_text(encoding="utf-8"))
            assert sc["ephemeral"] is True
            assert sc["scenario_id"].startswith("scenario_diff_probe_")
            step = sc["steps"][0]
            expected = step["assertions"]["status_code"]["expected"]
            assert all(code < 500 for code in expected)
            assert step["evidence_kind"] == "fact"

    def test_sensitive_fields_not_mutated(self, tmp_path):
        dp.generate(CHANGE_CONTEXT, REGISTRY, str(tmp_path))
        for fp in (tmp_path / "scenarios" / "diff_probe").glob("*.yaml"):
            step = yaml.safe_load(fp.read_text(encoding="utf-8"))["steps"][0]
            body = step["request"].get("body") or {}
            assert "password" not in body

    def test_budget_limit(self, tmp_path):
        plan = dp.generate(CHANGE_CONTEXT, REGISTRY, str(tmp_path), max_probes=1)
        assert len(plan["probes"]) == 1

    def test_summarize_splits_caught_and_discarded(self, tmp_path):
        plan = dp.generate(CHANGE_CONTEXT, REGISTRY, str(tmp_path), max_probes=2)
        ids = [p["scenario_id"] for p in plan["probes"]]
        report = {
            "scenarios": [
                {"scenario_id": ids[0], "status": "defect_found"},
                {"scenario_id": ids[1], "status": "passed"},
            ]
        }
        report_path = tmp_path / "execution_report.json"
        report_path.write_text(json.dumps(report), encoding="utf-8")
        result = dp.summarize(str(tmp_path / "diff_probe_plan.json"),
                              str(report_path), str(tmp_path))
        assert result["caught_count"] == 1
        assert result["discarded_count"] == 1
        assert ids[1] in result["discarded_scenario_ids"]
