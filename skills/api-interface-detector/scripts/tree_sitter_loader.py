"""tree-sitter Java AST 加载器 — 前置检查 + grammar 初始化 + 统一 parse 接口。

detector.py 等脚本通过 from tree_sitter_loader import load_parser, parse_java 使用。
tree-sitter 为可选增强：安装后走 AST 解析，未安装时明确报错并回退到正则路径。
"""
from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger("tree_sitter_loader")

_loaded: bool = False
_parser: Any = None
_language: Any = None


def _ensure_installed() -> bool:
    """检查 tree-sitter 和 tree-sitter-java 是否已安装。不做自动安装。

    P0-B：删除运行时自动 `pip install` 副作用。CI/生产环境不允许在扫描时
    静默安装依赖；未安装时返回 False，由调用方明确报错或降级到正则路径。
    """
    missing = []
    for pkg in ("tree_sitter", "tree_sitter_java"):
        try:
            importlib.import_module(pkg)
        except ImportError:
            missing.append(pkg.replace("_", "-"))
    if missing:
        log.warning(
            "tree-sitter 依赖缺失: %s（请通过 pyproject.toml 的 optional-dependencies 显式安装，"
            "或在检测时通过 --use-tree-sitter 显式要求）", missing,
        )
        return False
    return True


def load_parser() -> tuple[Any, Any]:
    """初始化 tree-sitter Language + Parser。缓存结果，重复调用直接返回。

    返回: (language, parser) 或 (None, None) 失败时。
    """
    global _loaded, _parser, _language
    if _loaded:
        return _language, _parser

    if not _ensure_installed():
        _loaded = True
        return None, None

    try:
        from tree_sitter import Language, Parser
        import tree_sitter_java

        _language = Language(tree_sitter_java.language())
        _parser = Parser(_language)
        _loaded = True
        log.info("tree-sitter Java AST parser 初始化成功")
        return _language, _parser
    except Exception as exc:
        log.error("tree-sitter 初始化失败: %s", exc)
        _loaded = True
        return None, None


def parse_java(source: str) -> Any:
    """解析 Java 源码字符串，返回 tree_sitter Tree 或 None。"""
    _, parser = load_parser()
    if parser is None:
        return None
    return parser.parse(source.encode("utf-8"))


def parse_java_file(file_path: str | Path) -> tuple[Any, str]:
    """解析 Java 文件。返回 (Tree, source_text)，失败时返回 (None, source_text)。"""
    path = Path(file_path)
    try:
        text = path.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return None, ""
    tree = parse_java(text)
    return tree, text


def is_available() -> bool:
    """tree-sitter + Java grammar 是否可用（已加载且初始化成功）。"""
    lang, _ = load_parser()
    return lang is not None


def query_all(tree: Any, language: Any, query_str: str) -> list[Any]:
    """对 AST 执行 tree-sitter query，返回所有匹配的 Capture 对象列表。"""
    if tree is None or language is None:
        return []
    try:
        query = language.query(query_str)
        return [capture for capture, _ in query.captures(tree.root_node)]
    except Exception as exc:
        # 查询语法与当前 grammar 版本不匹配时会走到这里；至少留痕，便于定位"为什么规则没命中"
        log.debug("tree-sitter query 执行失败（按无匹配处理）: %s", exc)
        return []


def walk(node: Any) -> list[Any]:
    """遍历 AST 所有节点（广度优先）。"""
    result = [node]
    stack = [node]
    while stack:
        current = stack.pop()
        for child in current.children:
            result.append(child)
            stack.append(child)
    return result
