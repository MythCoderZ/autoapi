"""业务验收主路径资产回归（审查文档第 17 章）。

守护 `project/flow_chains.yaml`（人工确认链）与「P0 必须有 DB 断言」的证据分级：
  - 正式链全部 confirmed、id/api 唯一、每个步骤都能在 registry 中唯一解析
  - 无 DB 写证据的自动场景降 P1，不让 quality_redlines 的一票否决阻断默认流水线
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for _p in (ROOT / "skills" / "api-scenario-modeler" / "scripts",
           ROOT / "skills" / "api-test-pipeline" / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import flow_chain  # noqa: E402
import modeler  # noqa: E402

CHAINS_PATH = ROOT / "project" / "flow_chains.yaml"


class TestBusinessAcceptanceChains:
    def test_asset_shape(self):
        chains = flow_chain.load_flow_chains(str(CHAINS_PATH))
        assert len(chains) >= 5, "正式业务验收链不应为空"
        ids = [c["id"] for c in chains]
        assert len(ids) == len(set(ids)), "链 id 必须唯一"
        for c in chains:
            assert c.get("confirmed") is True, f"{c['id']} 未人工确认，不会发布"
            assert c.get("name")
            assert len(c["steps"]) >= 2

    def test_every_step_resolves_uniquely(self):
        chains = flow_chain.load_flow_chains(str(CHAINS_PATH))
        refs = {s["api"] for c in chains for s in c["steps"]}
        intfs = []
        for ref in sorted(refs):
            method, path = flow_chain.split_endpoint(ref)
            assert method and path, f"非法链步骤: {ref}"
            intfs.append({"id": f"{ref}@DemoController:1", "method": method,
                          "full_path": path, "path": path})
        for c in chains:
            for step in c["steps"]:
                intf, how = flow_chain.resolve_interface(step["api"], intfs)
                assert intf is not None, f"{c['id']} 步骤无法解析: {step['api']}"
                assert how == "method_path", f"{c['id']} 歧义匹配: {step['api']} ({how})"


class TestPriorityByEvidence:
    def test_no_db_assert_p0_demoted_to_p1(self):
        sc = {"scenario_id": "scenario_public_crud", "priority": "P0",
              "tags": ["P0", "main-flow"], "steps": [{"method": "GET", "path": "/ping"}]}
        modeler._demote_priority_without_db_asserts(sc)
        assert sc["priority"] == "P1"
        assert sc["tags"] == ["P1", "main-flow"]

    def test_p0_with_db_assert_unchanged(self):
        sc = {"scenario_id": "scenario_order_crud", "priority": "P0",
              "tags": ["P0", "main-flow"],
              "steps": [{"method": "POST", "path": "/api/orders",
                         "db_asserts": [{"table": "orders", "operator": "exists"}]}]}
        modeler._demote_priority_without_db_asserts(sc)
        assert sc["priority"] == "P0"
        assert sc["tags"] == ["P0", "main-flow"]
