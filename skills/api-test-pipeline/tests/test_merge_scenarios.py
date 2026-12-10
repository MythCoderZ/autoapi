"""P0-3 修复测试: 直接调用 orchestrator._merge_scenarios_safe。

覆盖:
  - basename 唯一 → 正常复制
  - basename 相同、内容 hash 相同 → 去重
  - basename 相同、内容 hash 不同 → 冲突，conflict_count > 0
  - 冲突文件不落盘，调用方据此阻断流水线
"""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _merge(scenario_dirs: list[Path], merged_dir: Path) -> dict:
    """调用真实实现，避免测试内联复制逻辑导致生产回退无法被发现。"""
    import orchestrator
    return orchestrator._merge_scenarios_safe(scenario_dirs, merged_dir)


def _write_yaml(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class TestMergeScenariosSafe:
    def test_unique_files_merged(self, tmp_path: Path):
        src1 = tmp_path / "dir1"
        src2 = tmp_path / "dir2"
        _write_yaml(src1 / "scenario_a.yaml", "name: a\n")
        _write_yaml(src2 / "scenario_b.yaml", "name: b\n")

        merged = tmp_path / "merged"
        result = _merge([src1, src2], merged)
        assert result["discovered"] == 2
        assert result["copied"] == 2
        assert result["deduped"] == 0
        assert result["conflict_count"] == 0
        assert (merged / "scenario_a.yaml").is_file()
        assert (merged / "scenario_b.yaml").is_file()

    def test_same_name_same_content_deduped(self, tmp_path: Path):
        src1 = tmp_path / "dir1"
        src2 = tmp_path / "dir2"
        content = "name: dup\n"
        _write_yaml(src1 / "same.yaml", content)
        _write_yaml(src2 / "same.yaml", content)

        merged = tmp_path / "merged"
        result = _merge([src1, src2], merged)
        assert result["discovered"] == 2
        assert result["copied"] == 1
        assert result["deduped"] == 1
        assert result["conflict_count"] == 0

    def test_same_name_different_content_detected(self, tmp_path: Path):
        src1 = tmp_path / "dir1"
        src2 = tmp_path / "dir2"
        _write_yaml(src1 / "conflict.yaml", "name: one\n")
        _write_yaml(src2 / "conflict.yaml", "name: two\n")

        merged = tmp_path / "merged"
        result = _merge([src1, src2], merged)
        assert result["discovered"] == 2
        assert result["conflict_count"] == 1
        assert result["conflicts"][0]["basename"] == "conflict.yaml"

    def test_mixed_scenarios(self, tmp_path: Path):
        src1 = tmp_path / "modeler" / "scenarios"
        src2 = tmp_path / "neg_modeler" / "scenarios"
        _write_yaml(src1 / "scenario_user.yaml", "name: user\n")
        _write_yaml(src1 / "scenario_order.yaml", "name: order-v1\n")
        _write_yaml(src2 / "scenario_user.yaml", "name: user\n")
        _write_yaml(src2 / "scenario_order.yaml", "name: order-v2\n")
        _write_yaml(src2 / "scenario_auth.yaml", "name: auth-uniq\n")

        merged = tmp_path / "merged"
        result = _merge([src1, src2], merged)
        assert result["discovered"] == 5
        assert result["deduped"] == 1
        assert result["conflict_count"] == 1
        assert result["copied"] == 2
        assert (merged / "scenario_user.yaml").is_file()
        assert (merged / "scenario_auth.yaml").is_file()
        # 冲突文件不复制，避免 engine/codegen 选中不同版本
        assert not (merged / "scenario_order.yaml").is_file()

    def test_empty_dirs_no_crash(self, tmp_path: Path):
        result = _merge([tmp_path / "nonexistent"], tmp_path / "merged")
        assert result["discovered"] == 0
        assert result["copied"] == 0
        assert result["conflict_count"] == 0
