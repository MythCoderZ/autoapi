"""K5 巡检清单与 K6 提取深搜兜底测试（借鉴 AI 接口测试平台第 5 篇）。

覆盖：
  - 巡检清单：P0 优先排序、覆盖接口数、连续失败阈值告警、建议频率
  - 清单 id 加载：可解析 / 不可读时抛错（runner 据此返回 rc=3）
  - K6：默认只留痕不注入，显式开启才注入且标 inference
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import yaml

RUNNER_SCRIPTS = Path(__file__).resolve().parents[3] / "skills" / "api-scenario-runner" / "scripts"
if str(RUNNER_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(RUNNER_SCRIPTS))


def _load(name: str, filename: str):
    path = RUNNER_SCRIPTS / filename
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


im = _load("inspection_manifest_mod", "inspection_manifest.py")


def _scenario(sid: str, priority: str, api_id: str) -> dict:
    return {
        "scenario_id": sid,
        "priority": priority,
        "scenario_type": "positive",
        "tags": ["smoke"],
        "steps": [{"name": f"{sid}_step", "method": "GET", "path": "/api/x",
                   "_api_id": api_id, "evidence_kind": "fact"}],
    }


def _write_scenarios(tmp: Path) -> Path:
    d = tmp / "scenarios"
    d.mkdir()
    (d / "a.yaml").write_text(yaml.safe_dump(
        _scenario("scenario_a", "P0", "GET /api/orders@C:1")), encoding="utf-8")
    (d / "b.yaml").write_text(yaml.safe_dump(
        _scenario("scenario_b", "P2", "GET /api/health@C:2")), encoding="utf-8")
    return d


def _write_history(tmp: Path) -> Path:
    d = tmp / "history"
    d.mkdir()
    for i, (a_status, b_status) in enumerate([("failed", "failed"), ("defect_found", "passed")]):
        payload = {
            "generated_at": f"2026-12-18T0{i}:00:00Z",
            "scenarios": [
                {"scenario_id": "scenario_a", "status": a_status},
                {"scenario_id": "scenario_b", "status": b_status},
            ],
        }
        (d / f"execution_report-{i}.json").write_text(json.dumps(payload), encoding="utf-8")
    return d


class TestInspectionManifest:
    def test_manifest_kpis_and_alarm(self, tmp_path):
        sc_dir = _write_scenarios(tmp_path)
        hist = _write_history(tmp_path)
        payload = im.build([str(sc_dir)], str(hist), None, alarm_consecutive=2)
        assert [e["scenario_id"] for e in payload["entries"]] == ["scenario_a", "scenario_b"]
        assert payload["kpis"]["total_scenarios"] == 2
        assert payload["kpis"]["covered_apis"] == 2
        # a 连续两轮失败 → 告警；b 最近一轮通过 → 不告警
        assert payload["kpis"]["alarm_scenarios"] == ["scenario_a"]
        assert payload["entries"][0]["consecutive_failures"] == 2
        assert payload["entries"][1]["consecutive_failures"] == 0
        # 含 P0 → 建议更高频
        assert payload["suggested_frequency"] == "hourly"

    def test_manifest_writes_files(self, tmp_path):
        sc_dir = _write_scenarios(tmp_path)
        rc = im.main(["--scenario-dir", str(sc_dir), "--output", str(tmp_path / "out")])
        assert rc == 0
        assert (tmp_path / "out" / "inspection_manifest.json").is_file()
        assert "巡检集合" in (tmp_path / "out" / "inspection_manifest.md").read_text(encoding="utf-8")

    def test_runner_loads_ids_and_rejects_missing_file(self, tmp_path):
        from engine_runner import _load_inspection_ids
        p = tmp_path / "m.json"
        p.write_text(json.dumps({"entries": [{"scenario_id": "scenario_a"},
                                             {"scenario_id": "scenario_b", "enabled": True}]}),
                     encoding="utf-8")
        assert _load_inspection_ids(str(p)) == {"scenario_a", "scenario_b"}
        try:
            _load_inspection_ids(str(tmp_path / "missing.json"))
        except OSError:
            return
        raise AssertionError("清单缺失时应抛 OSError 供 runner 返回 rc=3")


class _Resp:
    def __init__(self, body: dict):
        self._body = body
        self.status_code = 200
        self.headers = {}

    def json(self):
        return self._body


class TestExtractDeepSearch:
    def _run(self, allow: bool):
        from engine.extractor import extract_vars
        from engine.variable_pool import VariablesPool
        pool = VariablesPool()
        resp = _Resp({"data": {"result": {"orderId": 42}}})
        results = extract_vars(resp, [{"name": "orderId", "jsonpath": "$.data.orderId"}],
                               pool, producer="GET /api/orders", allow_deep_search=allow)
        return results, pool

    def test_default_only_records_candidate(self):
        results, pool = self._run(False)
        assert results[0]["extracted"] is False
        assert results[0]["fallback_candidate"]["path"] == "data.result.orderId"
        assert "orderId" not in pool.provenance()

    def test_enabled_injects_with_inference_evidence(self):
        results, pool = self._run(True)
        assert results[0]["extracted"] is True
        assert results[0]["extraction_fallback"] == "deep_search"
        assert results[0]["evidence_kind"] == "inference"
        assert "orderId" in pool.provenance()

    def test_exact_path_has_no_fallback(self):
        from engine.extractor import extract_vars
        from engine.variable_pool import VariablesPool
        pool = VariablesPool()
        resp = _Resp({"data": {"orderId": 7}})
        results = extract_vars(resp, [{"name": "orderId", "jsonpath": "$.data.orderId"}], pool)
        assert results[0]["extracted"] is True
        assert "fallback_candidate" not in results[0]
