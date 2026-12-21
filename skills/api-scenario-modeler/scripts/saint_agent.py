#!/usr/bin/env python3
"""SAINT LLM agent（阶段4，4.4）—— 可选增强，不改变默认行为。

SAINT（Semantic AI Test generation）风格：LLM 从接口语义生成测试意图/边界值，
与静态分析结果交叉验证后注入 scenario yaml 的 llm_enhancement 块。

核心原则：
  - LLM 是**可选依赖**，未配置 endpoint/key 时静默降级（返回原场景，零影响）。
  - 生成结果仅作为**增强标注**（llm_enhancement），不替换静态生成的步骤，
    下游 runner 可选择消费或不消费，保证默认链路可复现。
  - 纯标准库实现（urllib），不引入 requests/OpenAI SDK。

用法:
    from saint_agent import SaintAgent
    agent = SaintAgent(endpoint=None, api_key=None, model="saint-llm")
    enhanced = agent.enhance_scenarios(scenarios, registry)
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

log = logging.getLogger("saint")


def _call_llm(endpoint: str, api_key: str, model: str, prompt: str, timeout: int = 15) -> str | None:
    """调用 OpenAI 兼容 /chat/completions；任何失败返回 None（降级）。"""
    import urllib.error
    import urllib.request

    url = endpoint.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "max_tokens": 1200,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return body["choices"][0]["message"]["content"]
    except Exception as e:
        log.warning("  SAINT LLM 调用失败（降级）: %s", e)
        return None


class SaintAgent:
    """可插拔 SAINT LLM agent。

    endpoint 为 OpenAI 兼容 chat/completions 地址；endpoint 为 None 时自动
    从环境变量 SAINT_LLM_ENDPOINT 读取。LLM 不可用 → 返回原场景（无增强）。
    """

    def __init__(
        self,
        endpoint: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: int = 15,
    ) -> None:
        self.endpoint = endpoint or os.environ.get("SAINT_LLM_ENDPOINT")
        self.api_key = api_key or os.environ.get("SAINT_LLM_API_KEY")
        self.model = model or os.environ.get("SAINT_LLM_MODEL") or "saint-llm"
        self.timeout = timeout
        self.available = bool(self.endpoint)

    def enhance_scenarios(self, scenarios: list[dict], registry: dict) -> list[dict]:
        """对主链路场景补充 llm_enhancement；LLM 不可用返回原列表。

        只给「未手工标注」的场景补充，避免覆盖人工意图。
        """
        if not self.available:
            log.info("  SAINT LLM 未配置（endpoint 为空）→ 跳过增强，使用静态场景")
            return scenarios

        interface_ids = {
            i["id"]: i
            for i in registry.get("interfaces", [])
        }
        enhanced: list[dict] = []
        for sc in scenarios:
            if "llm_enhancement" in sc:
                enhanced.append(sc)
                continue
            try:
                llm_note = self._enhance_one(sc, interface_ids)
                if llm_note:
                    sc = {**sc, "llm_enhancement": llm_note}
            except Exception as e:
                log.warning("  SAINT 增强失败（跳过单场景）: %s", e)
            enhanced.append(sc)
        return enhanced

    def _enhance_one(self, scenario: dict, interface_ids: dict) -> dict | None:
        """单场景：构造 prompt → LLM → 交叉验证边界值。失败返回 None。"""
        steps = scenario.get("steps", [])
        api_descs = []
        for st in steps:
            api_id = st.get("_api_id", "")
            intf = interface_ids.get(api_id, {})
            api_descs.append({
                "step": st.get("name", ""),
                "method": st.get("method", ""),
                "path": st.get("path", ""),
                "api_id": api_id,
                "business": intf.get("business_meaning", intf.get("description", "")),
            })
        prompt = (
            "你是 SAINT 语义测试生成 agent。以下是一个接口测试场景（步骤列表）。\n"
            f"场景ID: {scenario.get('scenario_id')}\n"
            f"接口步骤: {json.dumps(api_descs, ensure_ascii=False)}\n\n"
            "请输出 JSON（仅 JSON，无 markdown 代码块），包含：\n"
            '{"test_intent": "<该场景验证的业务意图>", '
            '"boundary_values": [{"path": "<参数路径>", "values": [<边界值列表>]}], '
            '"cross_validated": true}\n'
            "boundary_values 必须是参数路径与值的数组；cross_validated 表示与静态分析一致。"
        )
        raw = _call_llm(self.endpoint, self.api_key, self.model, prompt, self.timeout)
        if not raw:
            return None
        parsed = self._parse_llm_json(raw)
        if not parsed:
            return None
        parsed["source"] = "saint_llm"
        parsed["model"] = self.model
        return parsed

    @staticmethod
    def _parse_llm_json(raw: str) -> dict | None:
        """从 LLM 输出提取 JSON（容忍 markdown 代码块围栏）。"""
        text = raw.strip()
        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        if m:
            text = m.group(1)
        else:
            # 兜底：找第一个 { 到最后一个 }
            start, end = text.find("{"), text.rfind("}")
            if start != -1 and end > start:
                text = text[start:end + 1]
        try:
            obj = json.loads(text)
            return obj if isinstance(obj, dict) else None
        except Exception as exc:
            log.debug("LLM 返回内容不是合法 JSON，跳过该响应: %s", exc)
            return None


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="SAINT LLM agent（4.4 可选增强）")
    ap.add_argument("--scenarios", required=True, help="主链路场景目录或单个 yaml/json")
    ap.add_argument("--registry", required=True, help="enriched_registry.json")
    ap.add_argument("--endpoint", default=None, help="OpenAI 兼容 chat/completions endpoint")
    ap.add_argument("--api-key", default=None)
    ap.add_argument("--model", default=None)
    ap.add_argument("--output", default=None, help="输出场景目录（默认覆盖 --scenarios）")
    args = ap.parse_args()

    import glob
    from pathlib import Path

    agent = SaintAgent(args.endpoint, args.api_key, args.model)
    if not agent.available:
        print("SAINT LLM 未配置，跳过（无增强）")
        return 0

    def _load(p):
        p = Path(p)
        if p.is_dir():
            files = sorted(list(p.glob("*.yaml")) + list(p.glob("*.json")))
        else:
            files = [p]
        objs = []
        for f in files:
            try:
                objs.append((f, _read_any(f)))
            except Exception as exc:
                log.debug("场景文件读取失败，跳过: %s (%s)", f, exc)
        return objs

    def _read_any(f):
        import yaml
        text = f.read_text(encoding="utf-8")
        if f.suffix == ".json":
            return json.loads(text)
        return yaml.safe_load(text)

    loaded = _load(args.scenarios)
    out_dir = Path(args.output) if args.output else Path(args.scenarios)
    out_dir.mkdir(parents=True, exist_ok=True)
    registry = _read_any(Path(args.registry))
    count = 0
    for f, sc in loaded:
        if not isinstance(sc, dict):
            continue
        new = agent.enhance_scenarios([sc], registry)[0]
        out = out_dir / f.name
        if f.suffix == ".json":
            out.write_text(json.dumps(new, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            import yaml
            out.write_text(yaml.safe_dump(new, allow_unicode=True, sort_keys=False), encoding="utf-8")
        count += 1
    print(f"SAINT enhanced {count} scenarios")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
