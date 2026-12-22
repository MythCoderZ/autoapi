"""属性探索（N15）：可选独立步骤，为场景生成边界值回归变体。

目标：默认用例只有人工构造值；对核心字段补充边界值探索（空串/0/-1/超大值等）。
实现：零依赖兜底（确定性边界值）；若安装了 Hypothesis，可加 --use-hypothesis
      用其策略额外取样（纯 Python 依赖，未安装则自动跳过）。

安全边界：
- 默认只变异 GET/HEAD 场景（--include-writes 才处理写接口），避免脏数据。
- 变体步骤标记 evidence_kind=inference，断言降级为"可接受状态码集合"，
  失败只记推断告警（不计缺陷），避免把边界探索误判为真实缺陷。
- 已带 property_variant 标记的场景不再二次变异，避免重复爆炸。

用法：
  python property_explore.py --scenarios ./out/modeler/scenarios \
      --output ./out/modeler/scenarios/regression/property [--max-variants 3]
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("property_explore")

_READ_METHODS = {"GET", "HEAD", "OPTIONS"}
_ACCEPTED_STATUS = [200, 400, 404, 422]


def _boundary_values(value: Any) -> list[Any]:
    if isinstance(value, bool):
        return [not value]
    if isinstance(value, int):
        return [0, -1, 2147483647]
    if isinstance(value, float):
        return [0.0, -1.0, 1e308]
    if isinstance(value, str):
        return ["", "x" * 256, value + " "]
    return []


def _hypothesis_values(value: Any) -> list[Any]:
    """Hypothesis 可选增强：安装时按其策略取样一个值。"""
    try:
        from hypothesis import strategies as st
    except ImportError:
        return []
    try:
        if isinstance(value, bool):
            return [st.booleans().example()]
        if isinstance(value, int):
            return [st.integers().example()]
        if isinstance(value, float):
            return [st.floats(allow_nan=False, allow_infinity=False).example()]
        if isinstance(value, str):
            return [st.text(max_size=32).example()]
    except Exception as exc:
        # Hypothesis 取样失败（策略冲突/版本差异）时退化为不生成该值，留痕便于排查
        log.debug("Hypothesis 取样失败，跳过该值: %s", exc)
        return []
    return []


def _iter_leaves(node: Any, prefix: tuple = ()):
    if isinstance(node, dict):
        for key, val in node.items():
            yield from _iter_leaves(val, prefix + (key,))
    elif isinstance(node, list):
        for idx, val in enumerate(node):
            yield from _iter_leaves(val, prefix + (idx,))
    else:
        yield prefix, node


def _set_leaf(node: Any, path: tuple, value: Any) -> None:
    cur = node
    for key in path[:-1]:
        cur = cur[key]
    cur[path[-1]] = value


_VAR_REF_RE = re.compile(r"\$\{([A-Za-z_][\w]*)\}")


def _protected_vars(scenario: dict) -> set[str]:
    """认证链 / 前置链引用的变量不可当作被测输入变异。

    这些变量供 roles.auth（注册/登录）与 prep 步骤使用：一旦被边界值变异
    （例如把 test_username 改成空串），前缀步骤鉴权失败，后续所有步骤返回
    鉴权错误并被误判为被测服务缺陷（假红）。
    """
    texts: list[str] = [
        json.dumps(scenario.get("roles") or [], ensure_ascii=False),
        json.dumps(scenario.get("setup") or {}, ensure_ascii=False),
    ]
    for step in scenario.get("steps") or []:
        if not isinstance(step, dict):
            continue
        name = str(step.get("name") or "")
        if name.startswith("prep") or name.startswith("auth") or step.get("phase") in ("prep", "setup"):
            texts.append(json.dumps(step, ensure_ascii=False))
    protected: set[str] = set()
    for text in texts:
        protected.update(_VAR_REF_RE.findall(text))
    return protected


def _targets(scenario: dict, include_writes: bool) -> list[dict]:
    """收集可变异点：variables 的 literal 值 + 读接口 request.body 叶子。"""
    targets: list[dict] = []
    protected = _protected_vars(scenario)
    for var in scenario.get("variables") or []:
        if var.get("strategy", "literal") != "literal":
            continue
        if var.get("name") in protected:
            continue
        value = var.get("value")
        # 空值（含 auto_token 这类待运行期填充的占位变量）没有边界探索意义
        if value is None or value == "":
            continue
        if isinstance(value, (bool, int, float, str)):
            targets.append({"kind": "variable", "name": var.get("name"), "value": value})
    for step in scenario.get("steps") or []:
        method = str(step.get("method", "")).upper()
        if method not in _READ_METHODS and not include_writes:
            continue
        body = (step.get("request") or {}).get("body") if isinstance(step.get("request"), dict) else None
        for path, value in _iter_leaves(body):
            if isinstance(value, (bool, int, float, str)):
                targets.append({"kind": "body", "step": step, "path": path, "value": value})
    return targets


def explore_scenario(scenario: dict, max_variants: int = 3,
                     include_writes: bool = False,
                     use_hypothesis: bool = False) -> list[dict]:
    """生成边界值变体场景列表（不改动入参）。"""
    variants: list[dict] = []
    targets = _targets(scenario, include_writes)
    for target in targets:
        candidates = _boundary_values(target["value"])
        if use_hypothesis:
            candidates += _hypothesis_values(target["value"])
        for idx, candidate in enumerate(candidates, start=1):
            if len(variants) >= max_variants:
                return variants
            variant = copy.deepcopy(scenario)
            sid = scenario.get("scenario_id", "scenario")
            variant["scenario_id"] = f"{sid}_prop{len(variants) + 1}"
            variant["description"] = (str(scenario.get("description", "")) +
                                      f" [property: {target['kind']}#{idx}]")
            variant["scenario_type"] = "regression"
            variant["priority"] = "P2"
            tags = list(scenario.get("tags") or [])
            if "property" not in tags:
                tags.append("property")
            variant["tags"] = tags
            variant["property_variant"] = {
                "source_scenario": sid,
                "target": target["kind"],
                "name": target.get("name"),
                "path": list(target.get("path") or []),
                "value": candidate,
            }
            if target["kind"] == "variable":
                for var in variant.get("variables") or []:
                    if var.get("name") == target["name"]:
                        var["value"] = candidate
                # 引用该变量的步骤同样降级断言：边界入参的可接受结果未知
                ref = "${" + str(target["name"]) + "}"
                for step in variant.get("steps") or []:
                    if ref in json.dumps(step, ensure_ascii=False):
                        step["evidence_kind"] = "inference"
                        step["assertions"] = {"status_code": {
                            "operator": "in", "expected": list(_ACCEPTED_STATUS)}}
                        step["applicability"] = "condition_unknown"
            else:
                step_index = next(
                    (i for i, s in enumerate(variant.get("steps") or [])
                     if s.get("name") == target["step"].get("name")), None)
                if step_index is None:
                    continue
                step = variant["steps"][step_index]
                body = copy.deepcopy((step.get("request") or {}).get("body"))
                _set_leaf(body, target["path"], candidate)
                step.setdefault("request", {})["body"] = body
                # 边界输入的可接受结果未知：断言降级为"可接受状态码集合 + 推断证据"
                step["evidence_kind"] = "inference"
                step["assertions"] = {"status_code": {"operator": "in",
                                                      "expected": list(_ACCEPTED_STATUS)}}
                step["applicability"] = "condition_unknown"
            variants.append(variant)
    return variants


def main() -> int:
    parser = argparse.ArgumentParser(description="N15 属性探索（边界值回归变体）")
    parser.add_argument("--scenarios", required=True, help="场景 yaml 文件或目录")
    parser.add_argument("--output", required=True, help="变体输出目录")
    parser.add_argument("--max-variants", type=int, default=3, help="每个场景最多变体数")
    parser.add_argument("--include-writes", action="store_true", help="同时变异写接口 body")
    parser.add_argument("--use-hypothesis", action="store_true",
                        help="安装 Hypothesis 时额外策略取样")
    args = parser.parse_args()

    src = Path(args.scenarios)
    files = [src] if src.is_file() else sorted(
        p for p in src.rglob("*.yaml") if p.is_file()) + sorted(
        p for p in src.rglob("*.yml") if p.is_file())
    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest = {"generated": [], "skipped_variants": 0, "source_files": len(files)}
    for fp in files:
        try:
            with open(fp, encoding="utf-8") as f:
                scenario = yaml.safe_load(f) or {}
        except (OSError, yaml.YAMLError):
            continue
        if scenario.get("property_variant"):
            manifest["skipped_variants"] += 1
            continue
        variants = explore_scenario(scenario, max_variants=args.max_variants,
                                    include_writes=args.include_writes,
                                    use_hypothesis=args.use_hypothesis)
        for variant in variants:
            dest = out_dir / f"{variant['scenario_id']}.yaml"
            with open(dest, "w", encoding="utf-8") as f:
                yaml.safe_dump(variant, f, allow_unicode=True, sort_keys=False)
            manifest["generated"].append({
                "file": str(dest),
                "source": str(fp),
                "target": variant["property_variant"],
            })

    with open(out_dir / "property_manifest.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    print(json.dumps({"generated": len(manifest["generated"]),
                      "skipped_variants": manifest["skipped_variants"],
                      "output": str(out_dir)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
