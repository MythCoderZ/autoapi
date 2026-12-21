"""T1 编排层专项单测：覆盖此前零测试的编排决策逻辑。

覆盖:
  - `--from-step` 换算成前置阶段跳过标志
  - 并行组（modeler ‖ neg_modeler）真正并发、异常转 False
  - step_feedback：ODG 边成功率 / Wilson 下界 / 分母口径（P0-4）
  - checkpoint 指纹一致才允许复用上游产物（A2 invalidate_on_change）
  - 新鲜度门禁留档语义（E1）
  - 失败策略：仅报告质量问题的 rc=1 不阻断
  - 场景目录收集 / 合并对账（同名同内容去重、同名异内容冲突）
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


@pytest.fixture()
def orch():
    import orchestrator

    return orchestrator


# ── --from-step 换算 ──────────────────────────────────────────────

class TestFromStepConversion:
    """L3：--from-step 必须精确换算成「跳过哪些前置阶段」。"""

    def test_none_skips_nothing(self, orch):
        assert orch.resolve_from_step(None) == {
            "skip_detector": False,
            "skip_analyzer": False,
            "skip_modeler": False,
            "skip_neg_modeler": False,
        }

    @pytest.mark.parametrize("stage,expected", [
        ("detector", (False, False, False, False)),
        ("analyzer", (True, False, False, False)),
        ("modeler", (True, True, False, False)),
        ("neg-modeler", (True, True, True, False)),
        ("runner", (True, True, True, True)),
    ])
    def test_stage_to_skip_flags(self, orch, stage, expected):
        got = orch.resolve_from_step(stage)
        assert (got["skip_detector"], got["skip_analyzer"],
                got["skip_modeler"], got["skip_neg_modeler"]) == expected

    def test_invalid_stage_raises(self, orch):
        with pytest.raises(ValueError):
            orch.resolve_from_step("deploy")


# ── 并行组 ────────────────────────────────────────────────────────

class TestParallelGroup:
    """A1：声明的 parallel_group: modeling 必须真正并行执行。"""

    def test_tasks_run_concurrently(self, orch):
        barrier = threading.Barrier(2, timeout=2)

        def _peer():
            barrier.wait()  # 串行执行时第二个任务会等超时并抛 BrokenBarrierError
            return True

        results = orch.run_parallel({"modeler": _peer, "neg_modeler": _peer})
        assert results == {"modeler": True, "neg_modeler": True}

    def test_exception_turns_into_false(self, orch):
        def _boom():
            raise RuntimeError("模型生成炸了")

        results = orch.run_parallel({"modeler": lambda: True, "neg_modeler": _boom})
        assert results["modeler"] is True
        assert results["neg_modeler"] is False

    def test_empty_tasks(self, orch):
        assert orch.run_parallel({}) == {}

    def test_safe_call_does_not_swallow_return(self, orch):
        assert orch._safe_call("ok", lambda: True) is True
        assert orch._safe_call("bad", lambda: (_ for _ in ()).throw(ValueError("x"))) is False


# ── step_feedback / Wilson ────────────────────────────────────────

def _write_odg(directory: Path, edges: list[dict]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "odg.json"
    path.write_text(json.dumps({"edges": edges}), encoding="utf-8")
    return path


def _write_report(directory: Path, steps: list[dict], name: str = "s1_report.json") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(json.dumps({"steps": steps}), encoding="utf-8")
    return path


class TestStepFeedback:
    """Step 6：Runner→Analyzer 闭环统计口径。"""

    def _edge(self, frm="A", to="B", etype="param_match"):
        return {"from": frm, "to": to, "type": etype}

    def test_success_edge_stats(self, tmp_path: Path, orch):
        odg = _write_odg(tmp_path / "analyzer", [self._edge()])
        runner = tmp_path / "engine"
        _write_report(runner, [
            {"name": "a", "api_id": "A", "status": "passed"},
            {"name": "b", "api_id": "B", "status": "passed"},
        ])

        fb_path = orch.step_feedback(odg, runner, tmp_path)
        assert fb_path is not None
        fb = json.loads(fb_path.read_text(encoding="utf-8"))
        edge = fb["edges"][0]
        assert edge["appearances"] == 1 and edge["attempts"] == 1
        assert edge["passed"] == 1 and edge["failed"] == 0
        assert edge["success_rate"] == 1.0
        # Wilson 下界必须低于点估计，且由单一事实源（flow_rules）计算
        assert 0.0 < edge["wilson_lower_bound"] < 1.0

    def test_successor_failure_counts_as_failed(self, tmp_path: Path, orch):
        odg = _write_odg(tmp_path / "analyzer", [self._edge()])
        runner = tmp_path / "engine"
        _write_report(runner, [
            {"name": "a", "api_id": "A", "status": "passed"},
            {"name": "b", "api_id": "B", "status": "failed"},
        ])
        fb = json.loads(orch.step_feedback(odg, runner, tmp_path).read_text(encoding="utf-8"))
        edge = fb["edges"][0]
        assert (edge["appearances"], edge["passed"], edge["failed"]) == (1, 0, 1)
        assert edge["success_rate"] == 0.0

    def test_predecessor_failure_excluded_from_denominator(self, tmp_path: Path, orch):
        """P0-4：前驱失败时该边不可判定，不得计入分母（否则误剪边）。"""
        odg = _write_odg(tmp_path / "analyzer", [self._edge()])
        runner = tmp_path / "engine"
        _write_report(runner, [
            {"name": "a", "api_id": "A", "status": "failed"},
            {"name": "b", "api_id": "B", "status": "passed"},
        ])
        fb = json.loads(orch.step_feedback(odg, runner, tmp_path).read_text(encoding="utf-8"))
        # appearances 为 0 的边不进入 feedback
        assert fb["edges"] == []
        assert fb["edges_with_data"] == 0

    @pytest.mark.parametrize("status", ["SKIPPED_PLAN_ONLY", "SKIPPED_ABORTED",
                                        "SKIPPED_CONDITION", "SKIPPED_PREP_FAILED",
                                        "error", "blocked"])
    def test_non_judgeable_statuses_excluded(self, tmp_path: Path, orch, status):
        """环境/依赖/未执行类状态不是被测服务缺陷，不进分母。"""
        odg = _write_odg(tmp_path / "analyzer", [self._edge()])
        runner = tmp_path / "engine"
        _write_report(runner, [
            {"name": "a", "api_id": "A", "status": status},
            {"name": "b", "api_id": "B", "status": "passed"},
        ])
        fb = json.loads(orch.step_feedback(odg, runner, tmp_path).read_text(encoding="utf-8"))
        assert fb["edges"] == []

    def test_self_healed_counts_as_passed(self, tmp_path: Path, orch):
        odg = _write_odg(tmp_path / "analyzer", [self._edge()])
        runner = tmp_path / "engine"
        _write_report(runner, [
            {"name": "a", "api_id": "A", "status": "passed"},
            {"name": "b", "api_id": "B", "status": "SELF_HEALED"},
        ])
        fb = json.loads(orch.step_feedback(odg, runner, tmp_path).read_text(encoding="utf-8"))
        assert fb["edges"][0]["passed"] == 1

    def test_edge_reported_once_per_pair_type(self, tmp_path: Path, orch):
        """同一 (from,to) 不重复计数：多份报告各自累计一次。"""
        odg = _write_odg(tmp_path / "analyzer", [self._edge()])
        runner = tmp_path / "engine"
        for i in range(3):
            _write_report(runner, [
                {"name": "a", "api_id": "A", "status": "passed"},
                {"name": "b", "api_id": "B", "status": "passed"},
            ], name=f"s{i}_report.json")
        fb = json.loads(orch.step_feedback(odg, runner, tmp_path).read_text(encoding="utf-8"))
        assert fb["reports_scanned"] == 3
        assert fb["edges"][0]["appearances"] == 3

    def test_missing_inputs_return_none(self, tmp_path: Path, orch):
        assert orch.step_feedback(tmp_path / "nope.json", tmp_path / "engine", tmp_path) is None
        odg = _write_odg(tmp_path / "analyzer", [self._edge()])
        assert orch.step_feedback(odg, tmp_path / "no_runner", tmp_path) is None
        assert orch.step_feedback(odg, tmp_path / "empty_runner", tmp_path) is None

    def test_wilson_single_source(self, orch):
        """T3：Wilson 只保留 flow_rules 一处实现。"""
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]
                               / "api-interface-detector" / "scripts"))
        import flow_rules

        assert orch.wilson_lower_bound(8, 10) == flow_rules.wilson_lower_bound(8, 10)


# ── checkpoint 复用 ──────────────────────────────────────────────

class TestCheckpointReuse:
    """A2：指纹一致才允许复用上游产物。"""

    def test_roundtrip_and_stage_merge(self, tmp_path: Path, orch):
        orch.write_checkpoint(tmp_path, "fp-1", {"detect": True})
        orch.write_checkpoint(tmp_path, "fp-1", {"impact": True, "model": None})
        data = orch.load_checkpoint(tmp_path)
        assert data["fingerprint"] == "fp-1"
        assert data["stages"] == {"detect": True, "impact": True}

    def test_missing_checkpoint_allows_reuse_with_warning(self, orch):
        assert orch.may_skip_stage("detect", None, "fp-1") is True

    def test_same_fingerprint_allows_reuse(self, orch):
        assert orch.may_skip_stage("detect", "fp-1", "fp-1") is True

    def test_changed_fingerprint_forces_rerun(self, orch):
        assert orch.may_skip_stage("detect", "fp-1", "fp-2") is False

    def test_corrupted_checkpoint_treated_as_absent(self, tmp_path: Path, orch):
        (tmp_path / orch.CHECKPOINT_FILE).write_text("{not json", encoding="utf-8")
        assert orch.load_checkpoint(tmp_path) == {}


# ── 新鲜度门禁 ────────────────────────────────────────────────────

class TestFreshnessArchive:
    """E1：新鲜度留档口径。"""

    def test_passed_false_when_any_stale(self, tmp_path: Path, orch):
        orch._write_freshness(tmp_path, [
            {"stage": "analyzer", "fresh": True},
            {"stage": "runner:modeler", "fresh": False, "reason": "stale"},
        ])
        data = json.loads((tmp_path / "artifact_freshness.json").read_text(encoding="utf-8"))
        assert data["passed"] is False
        assert len(data["records"]) == 2

    def test_passed_true_when_none_is_stale(self, tmp_path: Path, orch):
        orch._write_freshness(tmp_path, [
            {"stage": "analyzer", "fresh": True},
            {"stage": "runner:modeler", "fresh": None, "reason": "产物缺失"},
        ])
        data = json.loads((tmp_path / "artifact_freshness.json").read_text(encoding="utf-8"))
        assert data["passed"] is True

    def test_missing_artifact_is_skipped_not_failed(self, tmp_path: Path, orch):
        rec = orch._check_freshness("analyzer", tmp_path / "c.json", tmp_path / "p.json")
        assert rec["fresh"] is None
        assert "缺失" in rec["reason"]


# ── 失败策略 ──────────────────────────────────────────────────────

class TestFailurePolicy:
    """报告质量问题（not_verified）不得升级成流水线失败。"""

    def _report(self, directory: Path, payload: dict) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "execution_report.json").write_text(
            json.dumps(payload), encoding="utf-8")

    def test_quality_only_when_not_verified(self, tmp_path: Path, orch):
        self._report(tmp_path, {"scenarios": [{"status": "not_verified"}]})
        assert orch._engine_failures_are_quality_only(tmp_path) is True

    def test_not_quality_only_with_failed_scenarios(self, tmp_path: Path, orch):
        self._report(tmp_path, {"scenarios": [{"status": "not_verified"}],
                                "failed_scenarios": 1})
        assert orch._engine_failures_are_quality_only(tmp_path) is False

    def test_not_quality_only_with_defects(self, tmp_path: Path, orch):
        self._report(tmp_path, {"scenarios": [{"status": "not_verified"}],
                                "defect_scenarios": 1})
        assert orch._engine_failures_are_quality_only(tmp_path) is False

    def test_not_quality_only_when_all_passed(self, tmp_path: Path, orch):
        self._report(tmp_path, {"scenarios": [{"status": "passed"}]})
        assert orch._engine_failures_are_quality_only(tmp_path) is False

    def test_missing_report_is_not_quality_only(self, tmp_path: Path, orch):
        assert orch._engine_failures_are_quality_only(tmp_path) is False


# ── 场景目录收集与合并 ────────────────────────────────────────────

class TestScenarioAssembly:
    """Stage 5 前的场景目录收集与合并对账。"""

    def test_collect_only_existing_scenario_dirs(self, tmp_path: Path, orch):
        a = tmp_path / "modeler" / "scenarios"
        a.mkdir(parents=True)
        b = tmp_path / "neg_modeler"  # 没有 scenarios 子目录
        b.mkdir()
        assert orch._collect_scenario_dirs(tmp_path / "modeler", b) == [a]

    def test_has_yaml(self, tmp_path: Path, orch):
        assert orch._has_yaml(tmp_path) is False
        (tmp_path / "s.yaml").write_text("id: s1\n", encoding="utf-8")
        assert orch._has_yaml(tmp_path) is True

    def test_merge_dedupes_identical_and_copies_unique(self, tmp_path: Path, orch):
        d1 = tmp_path / "d1"
        d2 = tmp_path / "d2"
        for d in (d1, d2):
            d.mkdir()
        (d1 / "a.yaml").write_text("id: a\n", encoding="utf-8")
        (d1 / "dup.yaml").write_text("id: same\n", encoding="utf-8")
        (d2 / "dup.yaml").write_text("id: same\n", encoding="utf-8")
        (d2 / "b.yaml").write_text("id: b\n", encoding="utf-8")

        merged = tmp_path / "merged"
        audit = orch._merge_scenarios_safe([d1, d2], merged)

        assert audit["discovered"] == 4
        assert audit["copied"] == 3
        assert audit["deduped"] == 1
        assert audit["conflict_count"] == 0
        assert sorted(p.name for p in merged.glob("*.yaml")) == ["a.yaml", "b.yaml", "dup.yaml"]

    def test_merge_reports_conflict_on_different_content(self, tmp_path: Path, orch):
        d1 = tmp_path / "d1"
        d2 = tmp_path / "d2"
        for d in (d1, d2):
            d.mkdir()
        (d1 / "same.yaml").write_text("id: one\n", encoding="utf-8")
        (d2 / "same.yaml").write_text("id: two\n", encoding="utf-8")

        audit = orch._merge_scenarios_safe([d1, d2], tmp_path / "merged")
        assert audit["conflict_count"] == 1
        assert audit["conflicts"][0]["basename"] == "same.yaml"
        # 冲突时不得静默覆盖，调用方据 conflict_count 决定阻断
        assert not (tmp_path / "merged" / "same.yaml").exists()
