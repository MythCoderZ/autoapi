"""Spring Boot framework adapter — 现有 detector.py 里 Spring Boot 专属逻辑的薄封装。

不做真实 Spring Boot 扫描, detect() 只看 .java 文件里有没有 @SpringBootApplication。
实际扫描逻辑仍由 detector.py 主文件负责, 这里只提供 adapter 骨架 + detect。
"""
from __future__ import annotations

import logging
import re
from typing import Any

from . import EndpointInfo, FrameworkAdapter

log = logging.getLogger("framework.spring_boot")


_SPRING_BOOT_SIGNATURES = [
    "@SpringBootApplication",
    "@RestController",
    "@Controller",
    "@RequestMapping",
    "@GetMapping", "@PostMapping", "@PutMapping", "@DeleteMapping", "@PatchMapping",
    "org.springframework.",
    "SpringApplication.run",
]


class SpringBootAdapter(FrameworkAdapter):
    name = "spring_boot"

    def detect(self, project_files: list[str]) -> float:
        java_files = [f for f in project_files if f.endswith(".java")]
        if not java_files:
            return 0.0

        hits = 0
        total = 0
        for fp in java_files[:200]:
            try:
                with open(fp, encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except Exception as exc:  # L5：读取失败跳过该文件，但留痕
                log.debug("读取文件失败，跳过 %s: %s", fp, exc)
                continue
            total += 1
            for sig in _SPRING_BOOT_SIGNATURES:
                if sig in text:
                    hits += 1
                    break

        if total == 0:
            return 0.0

        ratio = hits / total
        if any("@SpringBootApplication" in _read_text(fp) for fp in java_files[:50]):
            return min(1.0, 0.7 + ratio)
        return ratio * 0.8

    def scan_endpoints(self, project_files: list[str]) -> list[EndpointInfo]:
        return []

    def scan_exceptions(self, project_files: list[str]) -> list[dict[str, Any]]:
        return []

    def scan_auth(self, project_files: list[str]) -> dict[str, Any]:
        return {"rules": [], "flow": {}, "notes": "spring_boot adapter"}

    def scan_entities(self, project_files: list[str]) -> list[dict[str, Any]]:
        return []


def _read_text(fp: str) -> str:
    try:
        with open(fp, encoding="utf-8", errors="ignore") as f:
            return f.read()
    except Exception as exc:  # L5：读取失败按空文本处理，但留痕
        log.debug("读取文件失败，按空文本处理 %s: %s", fp, exc)
        return ""
