"""api-interface-detector framework adapters.

抽象统一的框架扫描接口。新增框架只需实现 FrameworkAdapter ABC。
当前内建: SpringBootAdapter, FastAPIAdapter (骨架)。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class EndpointInfo:
    """统一的端点数据结构 — 所有 framework adapter 必须产出此结构。"""
    http_method: str
    path: str
    full_path: str
    controller: str
    method_name: str
    description: str
    line: int
    location: str
    auth_required: bool = False
    body_type: str = ""
    body_is_dto: bool = False
    returns_entity: str = ""
    returns_async: bool = False
    path_params: list[dict] = field(default_factory=list)
    query_params: list[dict] = field(default_factory=list)
    profiles: list[str] = field(default_factory=list)
    conditional: bool = False
    condition_expression: str = ""


class FrameworkAdapter(ABC):
    """所有框架适配器的抽象基类。"""

    name: str = "base"

    @abstractmethod
    def detect(self, project_files: list[str]) -> float:
        """返回 0.0~1.0 的框架置信度 (1.0=确定使用此框架)。"""
        ...

    @abstractmethod
    def scan_endpoints(self, project_files: list[str]) -> list[EndpointInfo]:
        """扫描所有端点。"""
        ...

    def scan_exceptions(self, project_files: list[str]) -> list[dict[str, Any]]:
        """可选: 扫描异常处理器。默认返回空。"""
        return []

    def scan_auth(self, project_files: list[str]) -> dict[str, Any]:
        """可选: 扫描鉴权规则。默认返回空。"""
        return {"rules": [], "flow": {}, "notes": "default adapter auth scan"}

    def scan_entities(self, project_files: list[str]) -> list[dict[str, Any]]:
        """可选: 扫描实体表结构。默认返回空。"""
        return []


def auto_detect_adapter(project_files: list[str],
                        adapters: list[FrameworkAdapter] | None = None) -> FrameworkAdapter:
    """自动选择置信度最高的 adapter。"""
    if adapters is None:
        from .spring_boot import SpringBootAdapter
        from .fastapi import FastAPIAdapter
        adapters = [SpringBootAdapter(), FastAPIAdapter()]

    best: FrameworkAdapter | None = None
    best_score = 0.0
    for a in adapters:
        score = a.detect(project_files)
        if score > best_score:
            best_score = score
            best = a

    if best is None or best_score < 0.1:
        from .spring_boot import SpringBootAdapter
        return SpringBootAdapter()

    return best
