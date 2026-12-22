"""业务验收链加载与证据分级回归（审查文档第 17/18 章）。

守护 flow_chain 的加载/解析机制与「P0 必须有 DB 断言」的证据分级：
  - 链文件结构、confirmed 门槛、步骤唯一解析（用临时 fixture，不绑定任何项目）
  - 无 DB 写证据的自动场景降 P1，不让 quality_redlines 的一票否决阻断默认流水线

注意：具体项目的业务验收链属于该项目自身资产（如 project/flow_chains.yaml），
不在 skills 内置。本测试用临时 fixture 验证机制。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
for _p in (ROOT / "skills" / "api-scenario-modeler" / "scripts",
           ROOT / "skills" / "api-test-pipeline" / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import flow_chain  # noqa: E402
import modeler  # noqa: E402


def _chains_file(tmp_path: Path, confirmed: bool = True) -> Path:
    data = {"chains": [{
        "id": "sample_order_flow",
        "name": "示例：下单-支付-查单",
        "confirmed": confirmed,
        "steps": [
            {"api": "POST /api/orders"},
            {"api": "POST /api/orders/{id}/pay"},
            {"api": "GET /api/orders/{id}"},
        ],
    }]}
    path = tmp_path / "flow_chains.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


class TestBusinessAcceptanceChains:
    def test_asset_shape(self, tmp_path: Path):
        chains = flow_chain.load_flow_chains(str(_chains_file(tmp_path)))
        assert len(chains) == 1
        chain = chains[0]
        assert chain["confirmed"] is True
        assert chain["name"]
        assert len(chain["steps"]) >= 2

    def test_unconfirmed_chain_is_not_published(self, tmp_path: Path):
        chains = flow_chain.load_flow_chains(str(_chains_file(tmp_path, confirmed=False)))
        assert chains[0]["confirmed"] is False

    def test_every_step_resolves_uniquely(self, tmp_path: Path):
        chains = flow_chain.load_flow_chains(str(_chains_file(tmp_path)))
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


def test_skills_docs_do_not_hardcode_range_chain():
    """skills 文档不得把某个项目的链文件/条数写死成内置资产。"""
    docs = [
        ROOT / "skills" / "api-scenario-modeler" / "SKILL.md",
        ROOT / "skills" / "api-test-pipeline" / "SKILL.md",
    ]
    for doc in docs:
        text = doc.read_text(encoding="utf-8")
        assert "project/flow_chains.yaml" not in text, \
            f"{doc.name} 不应写死靶场链文件路径"
        assert "7 条" not in text, f"{doc.name} 不应写死靶场链条数"
