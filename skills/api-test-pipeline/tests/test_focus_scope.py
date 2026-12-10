"""--focus 作用域测试：change_driven 下只收窄影响选择，不缩小 registry。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

PIPELINE_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
ANALYZER_SCRIPTS = (Path(__file__).resolve().parent.parent.parent
                    / "api-impact-analyzer" / "scripts")
for p in (str(PIPELINE_SCRIPTS), str(ANALYZER_SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)


def _analyzer():
    import analyzer
    return analyzer


class TestDetectorFocusScope:
    def test_change_driven_never_narrows_registry(self):
        import orchestrator
        assert orchestrator._detector_focus_for("change_driven", "**/controller/**") is None
        assert orchestrator._detector_focus_for("full", "**/controller/**") == "**/controller/**"
        assert orchestrator._detector_focus_for("functional", None) is None

    def test_analyzer_receives_focus_only_in_change_driven(self):
        import orchestrator

        captured = {}

        def fake_run(cmd, *args, **kwargs):
            captured["cmd"] = cmd
            return 0, ""

        original = orchestrator._run
        orchestrator._run = fake_run
        try:
            orchestrator.step_analyzer(
                Path("registry.json"), "HEAD~1..HEAD", None, Path("."),
                "change_driven", focus="**/controller/**")
            assert "--focus" in captured["cmd"]

            captured.clear()
            orchestrator.step_analyzer(
                Path("registry.json"), "HEAD~1..HEAD", None, Path("."),
                "change_driven", focus=None)
            assert "--focus" not in captured["cmd"]
        finally:
            orchestrator._run = original


class TestFocusPathMatch:
    def test_controller_glob_matches_controller(self):
        a = _analyzer()
        assert a.focus_match_path(
            "src/main/java/com/x/controller/OrderController.java",
            ["**/controller/**"]) is True

    def test_controller_glob_does_not_match_service(self):
        a = _analyzer()
        assert a.focus_match_path(
            "src/main/java/com/x/service/OrderService.java",
            ["**/controller/**"]) is False

    def test_windows_separators_and_basename(self):
        a = _analyzer()
        assert a.focus_match_path(
            r"src\main\java\com\x\controller\OrderController.java",
            ["**/controller/*.java"]) is True
        assert a.focus_match_path(
            "src/main/java/com/x/controller/OrderController.java",
            ["OrderController.java"]) is True

    def test_empty_focus_matches_nothing(self):
        a = _analyzer()
        assert a.focus_match_path("src/main/java/A.java", None) is False
        assert a.focus_match_path("src/main/java/A.java", []) is False


class TestBuildChangeContextFocus:
    def _prepare_repo(self, tmp_path: Path) -> Path:
        repo = tmp_path / "repo"
        controller = repo / "src/main/java/com/x/controller/OrderController.java"
        service = repo / "src/main/java/com/x/service/OrderService.java"
        controller.parent.mkdir(parents=True)
        service.parent.mkdir(parents=True)
        controller.write_text(
            "package com.x.controller;\n"
            "@RestController public class OrderController {\n"
            "  public void list() {}\n}\n", encoding="utf-8")
        service.write_text(
            "package com.x.service;\n"
            "public class OrderService { public void run() {} }\n", encoding="utf-8")
        return repo

    def test_focus_filters_changed_files_but_not_registry(self, tmp_path, monkeypatch):
        a = _analyzer()
        repo = self._prepare_repo(tmp_path)

        class _Result:
            returncode = 0
            stdout = ("src/main/java/com/x/service/OrderService.java\n"
                      "src/main/java/com/x/controller/OrderController.java\n")
            stderr = ""

        monkeypatch.setattr(a.subprocess, "run", lambda *args, **kwargs: _Result())
        monkeypatch.setattr(a, "_git_range_shas", lambda *args, **kwargs: (None, None))
        monkeypatch.setattr(a, "_git_changed_line_ranges", lambda *args, **kwargs: [])
        monkeypatch.setattr(a, "_propagate_indirect_impact_via_call_graph",
                            lambda *args, **kwargs: ([], [], {"call_graph": {}, "scan_status": "complete"}))

        ctx = a.build_change_context(
            str(repo), "HEAD~1..HEAD", {"interfaces": []},
            focus_globs=["**/controller/**"])

        assert ctx is not None
        assert ctx["focus_filter"]["applied"] is True
        assert ctx["focus_filter"]["changed_files_before"] == 2
        assert ctx["focus_filter"]["changed_files_after"] == 1
        assert ctx["changed_files"] == [
            "src/main/java/com/x/controller/OrderController.java"]
        # focus 只影响变更选择，过滤前清单保留供审计
        assert ctx["focus_filter"]["globs"] == ["**/controller/**"]
        assert len(ctx["focus_filter"]["changed_files_unfiltered"]) == 2

    def test_focus_with_no_match_yields_empty_scope(self, tmp_path, monkeypatch):
        a = _analyzer()
        repo = self._prepare_repo(tmp_path)

        class _Result:
            returncode = 0
            stdout = "src/main/java/com/x/controller/OrderController.java\n"
            stderr = ""

        monkeypatch.setattr(a.subprocess, "run", lambda *args, **kwargs: _Result())
        monkeypatch.setattr(a, "_git_range_shas", lambda *args, **kwargs: (None, None))
        monkeypatch.setattr(a, "_git_changed_line_ranges", lambda *args, **kwargs: [])
        monkeypatch.setattr(a, "_propagate_indirect_impact_via_call_graph",
                            lambda *args, **kwargs: ([], [], {"call_graph": {}, "scan_status": "complete"}))

        ctx = a.build_change_context(
            str(repo), "HEAD~1..HEAD", {"interfaces": []},
            focus_globs=["**/not-matched/**"])
        assert ctx["focus_filter"]["changed_files_after"] == 0
        assert ctx["api_references"] == []
