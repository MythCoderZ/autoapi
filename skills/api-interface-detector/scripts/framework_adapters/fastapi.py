"""FastAPI framework adapter — 骨架实现, 可在后续迭代中增量完善。"""
from __future__ import annotations

import logging
from typing import Any

from . import EndpointInfo, FrameworkAdapter

log = logging.getLogger("framework.fastapi")


_FASTAPI_SIGNATURES = [
    "from fastapi import",
    "import fastapi",
    "FastAPI(",
    "@app.get", "@app.post", "@app.put", "@app.delete", "@app.patch",
    "@router.get", "@router.post", "@router.put", "@router.delete", "@router.patch",
]


class FastAPIAdapter(FrameworkAdapter):
    name = "fastapi"

    def detect(self, project_files: list[str]) -> float:
        py_files = [f for f in project_files if f.endswith(".py")]
        if not py_files:
            return 0.0

        hits = 0
        for fp in py_files[:200]:
            try:
                with open(fp, encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except Exception as exc:  # L5：读取失败跳过该文件，但留痕
                log.debug("读取文件失败，跳过 %s: %s", fp, exc)
                continue
            for sig in _FASTAPI_SIGNATURES:
                if sig in text:
                    hits += 1
                    break

        return min(1.0, hits / max(len(py_files[:200]), 1) * 1.5)

    def scan_endpoints(self, project_files: list[str]) -> list[EndpointInfo]:
        """扫描 FastAPI 路由: @app.get("/path") def x(): ..."""
        import re

        endpoints: list[EndpointInfo] = []
        route_decorators = ["@app.get", "@app.post", "@app.put", "@app.delete", "@app.patch",
                            "@router.get", "@router.post", "@router.put", "@router.delete", "@router.patch"]

        for fp in project_files:
            if not fp.endswith(".py"):
                continue
            try:
                with open(fp, encoding="utf-8", errors="ignore") as f:
                    lines = f.readlines()
            except Exception as exc:  # L5：读取失败跳过该文件，但留痕
                log.debug("读取文件失败，跳过 %s: %s", fp, exc)
                continue

            for i, line in enumerate(lines):
                for rd in route_decorators:
                    if rd in line:
                        m = re.search(r"@(?:app|router)\.(get|post|put|delete|patch)\s*\(\s*['\"]([^'\"]+)['\"]", line)
                        if not m:
                            continue
                        method = m.group(1).upper()
                        path = m.group(2)
                        fn_match = re.search(r"def\s+(\w+)", lines[i + 1] if i + 1 < len(lines) else "")
                        fn_name = fn_match.group(1) if fn_match else f"unknown_{i}"
                        endpoints.append(EndpointInfo(
                            http_method=method,
                            path=path,
                            full_path=path,
                            controller="fastapi",
                            method_name=fn_name,
                            description=f"FastAPI: {method} {path}",
                            line=i + 1,
                            location=fp,
                        ))
        return endpoints
