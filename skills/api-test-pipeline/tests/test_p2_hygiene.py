"""P2 工程质量债中已落地项（缓存/连接复用/入口异常）回归测试。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MODELER_SCRIPTS = ROOT / "skills" / "api-scenario-modeler" / "scripts"
RUNNER_SCRIPTS = ROOT / "skills" / "api-scenario-runner" / "scripts"
ANALYZER_SCRIPTS = ROOT / "skills" / "api-impact-analyzer" / "scripts"
DETECTOR_SCRIPTS = ROOT / "skills" / "api-interface-detector" / "scripts"
NEG_SCRIPTS = ROOT / "skills" / "api-negative-scenario-modeler" / "scripts"
PIPELINE_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
for _p in (MODELER_SCRIPTS, RUNNER_SCRIPTS, ANALYZER_SCRIPTS,
           DETECTOR_SCRIPTS, NEG_SCRIPTS, PIPELINE_SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


class TestFlowDataCache:
    """flow_data.yaml 按 mtime/size 缓存，文件变化后必须失效。"""

    def test_cache_hit_and_invalidate(self, tmp_path: Path):
        import flow_data

        path = tmp_path / "flow_data.yaml"
        path.write_text("values:\n  order_id: 42\n", encoding="utf-8")
        first = flow_data.load_flow_data(str(path))
        assert first["order_id"] == 42

        # 命中缓存时返回深拷贝：修改返回值不影响下次读取
        first["order_id"] = 999
        assert flow_data.load_flow_data(str(path))["order_id"] == 42

        path.write_text("values:\n  order_id: 43\n", encoding="utf-8")
        assert flow_data.load_flow_data(str(path))["order_id"] == 43


class TestDbConnectionReuse:
    """connect() 复用存活连接，避免每条断言都重连。"""

    def test_reuses_existing_connection(self):
        from engine.db_helper import DbHelper

        class _FakeConn:
            closed = False

            def ping(self, reconnect: bool = True):
                return None

        helper = DbHelper({"type": "mysql"})
        helper._conn = _FakeConn()
        assert helper.connect() is True
        assert isinstance(helper._conn, _FakeConn)

    def test_closed_connection_replaced(self):
        from engine.db_helper import DbHelper

        class _ClosedConn:
            closed = True

        helper = DbHelper({"type": "nosuchdb"})
        helper._conn = _ClosedConn()
        # 已关闭 → 丢弃并尝试新建；未知驱动必然失败，但不能抛异常
        assert helper.connect() is False


class TestTarjanIterative:
    """C4/6.2：Tarjan 改迭代实现后语义不变，且深图不再 RecursionError。"""

    def test_detects_cycle(self):
        import analyzer

        adj = {"a": {"b"}, "b": {"c"}, "c": {"a"}, "d": {"e"}, "e": set()}
        sccs = {frozenset(s) for s in analyzer._tarjan_scc(sorted(adj), adj)}
        assert frozenset({"a", "b", "c"}) in sccs
        assert frozenset({"d"}) in sccs

    def test_deep_chain_no_recursion_error(self):
        import analyzer

        n = 5000
        adj = {f"n{i}": {f"n{i + 1}"} for i in range(n - 1)}
        adj[f"n{n - 1}"] = set()
        sccs = analyzer._tarjan_scc(list(adj), adj)
        assert len(sccs) == n  # 链上每个节点各成一个 SCC


class TestGovernanceConfidenceCoercion:
    """6.2：confidence 出现 "medium" 等非数值时不能让指标计算崩溃。"""

    def test_string_confidence_does_not_crash(self):
        import governance_metrics

        odg = {"edges": [{"from": "A", "to": "B", "type": "param_match",
                          "confidence": "medium", "state": "supported"}]}
        metrics = governance_metrics.compute(odg, None, None)
        assert metrics
        assert odg["edges"][0]["confidence"] == "medium"


class TestFlowSnapshotFeedback:
    """6.2：快照必须携带 feedback，否则离线重放结果与原始产物不一致。"""

    def test_snapshot_carries_feedback(self, tmp_path: Path):
        import flow_metrics

        registry = {
            "interfaces": [],
            "_feedback": {"edges": [{"from": "A", "to": "B", "attempts": 5}]},
        }
        reg_path = tmp_path / "detector" / "api_registry.json"
        reg_path.parent.mkdir(parents=True)
        reg_path.write_text(json.dumps(registry), encoding="utf-8")

        snap = flow_metrics.snapshot_from_registry(reg_path)
        assert snap["feedback"]["edges"][0]["attempts"] == 5


class TestFreshnessGate:
    """T4：纳秒级比较 + 内容指纹，识别「内容变了但 mtime 被还原」。"""

    def test_equal_mtime_treated_as_fresh(self, tmp_path: Path):
        import orchestrator

        producer = tmp_path / "api_registry.json"
        consumer = tmp_path / "enriched_registry.json"
        producer.write_text("{\"a\": 1}", encoding="utf-8")
        consumer.write_text("{}", encoding="utf-8")
        st = producer.stat()
        os.utime(consumer, ns=(st.st_atime_ns, st.st_mtime_ns))
        rec = orchestrator._check_freshness("analyzer", consumer, producer)
        assert rec["fresh"] is True

    def test_content_change_with_restored_mtime_is_stale(self, tmp_path: Path):
        import orchestrator

        producer = tmp_path / "api_registry.json"
        consumer = tmp_path / "enriched_registry.json"
        producer.write_text("{\"a\": 1}", encoding="utf-8")
        consumer.write_text("{}", encoding="utf-8")
        st = producer.stat()
        os.utime(consumer, ns=(st.st_atime_ns, st.st_mtime_ns + 10 ** 9))
        first = orchestrator._check_freshness("analyzer", consumer, producer)
        assert first["fresh"] is True

        # 内容变化但把 mtime 还原成旧值：mtime 判不出来，必须靠指纹拦下
        producer.write_text("{\"a\": 2}", encoding="utf-8")
        os.utime(producer, ns=(st.st_atime_ns, st.st_mtime_ns))
        second = orchestrator._check_freshness("analyzer", consumer, producer, first)
        assert second["fresh"] is False
        assert "digest" in second["reason"]


class TestFrontendFileCache:
    """C6：同一前端文件只读一次，且非 UTF-8 内容不再导致整文件跳过。"""

    def test_reads_once_and_tolerates_bad_bytes(self, tmp_path: Path):
        import frontend_detector

        frontend_detector._CONTENT_CACHE.clear()
        fp = tmp_path / "a.vue"
        fp.write_bytes(b"axios.get('/x')\n\xff\xfe bad bytes")
        first = frontend_detector._read_text(str(fp))
        assert first is not None and "axios.get" in first

        fp.unlink()  # 缓存命中的证据：文件已删除仍能返回同样内容
        assert frontend_detector._read_text(str(fp)) == first
        assert frontend_detector._read_text(str(tmp_path / "missing.vue")) is None


class TestFocusPatternDegrade:
    """6.2：--focus 传入非法正则时应降级为字面量匹配，而不是抛 re.error。"""

    def test_invalid_regex_falls_back_to_literal(self):
        import modeler

        registry = {"interfaces": [{"id": "GET /a(b"}, {"id": "GET /other"}]}
        assert modeler.parse_focus_apis("GET /a(b", None, registry) == ["GET /a(b"]

        intfs = [{"id": "GET /a(b"}, {"id": "GET /other"}]
        matched = modeler.filter_interfaces(intfs, ["GET /a("])
        assert [i["id"] for i in matched] == ["GET /a(b"]


class TestTouchedTableNames:
    """6.2：tables_touched 元素可能是 dict，作为字典 key 会抛 TypeError。"""

    def test_dict_entries_normalized(self):
        import modeler

        intf = {"db": {"tables_touched": [{"table": "orders", "operation": "INSERT"}, "users"]}}
        assert modeler._touched_table_names(intf) == ["orders", "users"]

        registry = {"implicit_constraints": {"tables": {"orders": {"unique_columns": ["order_no"]}}}}
        assert modeler._unique_columns_for(intf, registry) == {"order_no"}


class TestNegModelerCallGraphSource:
    """6.2：focus 扩展与回归场景必须共用同一份调用图边。"""

    def test_falls_back_to_odg_edges(self):
        import neg_modeler as nm

        assert nm._call_graph_edges(None) == []
        plain = {"edges": [{"from": "A", "to": "B"}]}
        assert nm._call_graph_edges(plain) == plain["edges"]

        both = {"lightweight_call_graph": {"edges": [{"from": "A", "to": "B"}]},
                "edges": [{"from": "X", "to": "Y"}]}
        assert nm._call_graph_edges(both) == both["lightweight_call_graph"]["edges"]
