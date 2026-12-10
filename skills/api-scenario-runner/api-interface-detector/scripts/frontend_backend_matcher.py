"""
frontend_backend_matcher.py — 前后端接口多策略匹配。

设计前提:
  - 前后端不一定是 1:1：一个前端可能调多个后端微服务，一个后端也可能被多个前端调
  - URL 可能经过 API Gateway 重写（/api/user-service/users → /users）
  - 前端可能是 template literal (`/users/${id}`)，后端是 Spring 风格 (/users/{id})

匹配策略（按优先级从高到低）:
  1. EXACT       — 归一化后完全一致（100% 确定）
  2. SUBSTRING   — 后端 URL 是前端 URL 的子串（前端带网关前缀）
  3. PATH_PARAM  — 路径参数风格不同但归一化后一致
  4. FUZZY       — 去掉所有前缀后，剩余路径相似度 > 阈值（兜底）
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from typing import Any

log = logging.getLogger("frontend_backend_matcher")


def _normalize_backend_url(url: str) -> str:
    """后端 URL 归一化 — 和前端用同一套规则"""
    u = url.strip().rstrip('/')
    # 剥离 http(s) 前缀
    u = re.sub(r'^https?://[^/]+', '', u)
    # 统一路径参数风格 → {param}
    u = re.sub(r'/\$\{[^}]+\}', '/{param}', u)
    u = re.sub(r'/:[\w]+',      '/{param}', u)
    u = re.sub(r'/<[^>]+>',     '/{param}', u)
    u = re.sub(r'/\{[^}]+\}',   '/{param}', u)
    return u.lower()


def match_frontend_backend(
    frontend_graph: dict[str, Any],
    backend_interfaces: list[dict[str, Any]],
    gateway_routes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """匹配前端调用与后端接口

    Args:
        frontend_graph: scan_frontends() 的返回值
        backend_interfaces: detector scan_controllers 产出的接口列表
        gateway_routes: 可选 API Gateway 路由配置

    Returns:
        {
            "matched": [
                {
                    "frontend_method": "POST",
                    "frontend_url": "/controller/users/login",
                    "normalized_frontend": "/users/login",
                    "backend_method": "POST",
                    "backend_path": "/users/login",
                    "backend_name": "sonic-server",
                    "match_strategy": "EXACT",
                    "confidence": 1.0,
                    "frontend_calls": [ ... ]  // 前端具体调用点
                }
            ],
            "unmatched_frontend": [ ... ],  // 前端调了但后端找不到
            "unmatched_backend": [ ... ],   // 后端有但前端没调过
            "summary": {
                "frontend_unique_calls": 34,
                "backend_total": 137,
                "matched_pairs": 34,
                "match_rate": 1.0,
                "backend_never_called": 93,
                "frontend_callers_per_backend": { ... },
            }
        }
    """
    # 构建后端接口索引
    backend_index: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for iface in backend_interfaces:
        method = iface.get('http_method', iface.get('method', '')).upper()
        path = iface.get('full_path', iface.get('path', ''))
        norm = _normalize_backend_url(path)
        backend_index[(method, norm)].append(iface)

    # 后端原始路径 → 归一化映射（用于子串匹配）
    backend_raw_paths: list[tuple[str, str, str]] = []  # (method, raw_path, norm_path)
    for iface in backend_interfaces:
        method = iface.get('http_method', iface.get('method', '')).upper()
        path = iface.get('full_path', iface.get('path', ''))
        norm = _normalize_backend_url(path)
        backend_raw_paths.append((method, path, norm))

    unique_calls = frontend_graph.get('unique_calls', {})
    matched: list[dict[str, Any]] = []
    matched_backend_keys: set[tuple[str, str]] = set()
    unmatched_frontend: list[dict[str, Any]] = []
    frontend_callers_per_backend: dict[str, set[str]] = defaultdict(set)

    # 构建 call 反索引: (method, norm_url) → [具体 call 记录]
    call_index: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for c in frontend_graph.get('calls', []):
        key = (c['method'], c['normalized_url'])
        call_index[key].append(c)

    # ── 对每个前端唯一调用，找匹配的后端接口 ──
    for (fe_method, fe_norm_url), fe_info in unique_calls.items():
        fe_calls = call_index.get((fe_method, fe_norm_url), [])
        matched_entry = None

        # 策略 1: EXACT — 归一化后完全一致
        if (fe_method, fe_norm_url) in backend_index:
            for be_iface in backend_index[(fe_method, fe_norm_url)]:
                matched_entry = _build_match(fe_method, fe_norm_url, be_iface, fe_calls, 'EXACT', 1.0)
                break

        # 策略 2: SUBSTRING — 前端 URL 包含后端路径
        if not matched_entry:
            for be_method, be_raw, be_norm in backend_raw_paths:
                if be_method != fe_method:
                    continue
                # 前端归一化 URL 包含后端归一化 URL
                if be_norm and be_norm in fe_norm_url and be_norm != fe_norm_url:
                    # 排除后端路径太短导致误匹配（比如 "/" 或 "/list"）
                    if len(be_norm) >= 4:
                        for be_iface in backend_index.get((be_method, be_norm), []):
                            matched_entry = _build_match(fe_method, fe_norm_url, be_iface, fe_calls, 'SUBSTRING', 0.95)
                            break
                if matched_entry:
                    break

        # 策略 3: PATH_PARAM — 路径参数数量一致（归一化就是这个效果，理论上策略 1 覆盖了）
        # 策略 4: FUZZY — 去掉所有常见前缀后剩余部分相似度
        if not matched_entry:
            for be_method, be_raw, be_norm in backend_raw_paths:
                if be_method != fe_method:
                    continue
                # 去掉第一段后比较（比如 fe /controller/users/login → /users/login  已经归一化过了）
                # 尝试去掉网关前缀后再比较
                fe_parts = [p for p in fe_norm_url.split('/') if p]
                be_parts = [p for p in be_norm.split('/') if p]
                # 尾部比较：取较短的一侧，看尾部是否匹配
                if fe_parts and be_parts and len(fe_parts) >= 2 and len(be_parts) >= 2:
                    min_len = min(len(fe_parts), len(be_parts))
                    if fe_parts[-min_len:] == be_parts[-min_len:]:
                        for be_iface in backend_index.get((be_method, be_norm), []):
                            matched_entry = _build_match(fe_method, fe_norm_url, be_iface, fe_calls, 'FUZZY_TAIL', 0.8)
                            break
                if matched_entry:
                    break

        if matched_entry:
            matched.append(matched_entry)
            matched_backend_keys.add((
                matched_entry['backend_method'],
                _normalize_backend_url(matched_entry['backend_path']),
            ))
            # 记录哪个前端调了哪个后端接口
            for c in fe_calls:
                frontend_callers_per_backend[matched_entry['backend_path']].add(c['frontend'])
        else:
            unmatched_frontend.append({
                "method": fe_method,
                "normalized_url": fe_norm_url,
                "raw_urls": list(set(c['raw_url'] for c in fe_calls)),
                "frontend_sources": list(set(c['frontend'] for c in fe_calls)),
                "files": list(set(c['file'] for c in fe_calls)),
                "call_count": fe_info.get('count', len(fe_calls)),
            })

    # ── 后端哪些接口从未被前端调用 ──
    unmatched_backend: list[dict[str, Any]] = []
    for iface in backend_interfaces:
        method = iface.get('http_method', iface.get('method', '')).upper()
        path = iface.get('full_path', iface.get('path', ''))
        norm = _normalize_backend_url(path)
        if (method, norm) not in matched_backend_keys:
            unmatched_backend.append({
                "method": method,
                "path": path,
                "controller": iface.get('controller', ''),
                "description": iface.get('description', ''),
                "backend_name": iface.get('_backend_name', ''),
            })

    # 汇总
    summary = {
        "frontend_unique_calls": len(unique_calls),
        "backend_total": len(backend_interfaces),
        "matched_pairs": len(matched),
        "match_rate": round(len(matched) / max(len(unique_calls), 1), 3),
        "backend_never_called": len(unmatched_backend),
        "frontend_callers_per_backend_path": {
            k: sorted(list(v)) for k, v in frontend_callers_per_backend.items()
        },
        "strategy_distribution": {},
    }

    # 统计匹配策略分布
    for m in matched:
        s = m['match_strategy']
        summary['strategy_distribution'][s] = summary['strategy_distribution'].get(s, 0) + 1

    log.info("🎯 匹配完成: %d/%d 前端调用匹配成功, %d 后端接口从未被前端调用",
             len(matched), len(unique_calls), len(unmatched_backend))
    log.info("   匹配策略分布: %s", summary['strategy_distribution'])

    return {
        "matched": matched,
        "unmatched_frontend": unmatched_frontend,
        "unmatched_backend": unmatched_backend,
        "summary": summary,
    }


def _build_match(fe_method: str, fe_norm_url: str, be_iface: dict[str, Any],
                 fe_calls: list[dict[str, Any]], strategy: str,
                 confidence: float) -> dict[str, Any]:
    """构建一条匹配结果"""
    return {
        "frontend_method": fe_method,
        "normalized_frontend": fe_norm_url,
        "frontend_raw_urls": sorted(set(c['raw_url'] for c in fe_calls)),
        "backend_method": be_iface.get('http_method', be_iface.get('method', '')).upper(),
        "backend_path": be_iface.get('full_path', be_iface.get('path', '')),
        "backend_controller": be_iface.get('controller', ''),
        "backend_name": be_iface.get('_backend_name', ''),
        "match_strategy": strategy,
        "confidence": confidence,
        "frontend_calls": [
            {
                "frontend": c['frontend'],
                "file": c['file'],
                "component": c['component'],
                "line": c['line'],
                "raw_url": c['raw_url'],
                "has_then_after": c['has_then_after'],
                "has_await": c['has_await'],
            }
            for c in fe_calls
        ],
        "frontend_callers": sorted(set(c['frontend'] for c in fe_calls)),
        "call_count": len(fe_calls),
    }


def merge_frontend_into_registry(
    registry: dict[str, Any],
    match_result: dict[str, Any],
) -> dict[str, Any]:
    """把前端匹配结果合并到 api_registry

    在每个 interface 上加:
      .frontend_consumers = [ { frontend, component, call_count, ... } ]
      .frontend_callers = ["sonic-client-web", ...]
      .frontend_priority_score = 0.0 ~ 1.0  (有前端调用 = 高优先级)

    在 registry 根上加:
      .frontend = { summary, matched_pairs, unmatched_frontend, unmatched_backend }
    """
    # 建立 backend_path → match 的反索引
    path_match_index: dict[tuple[str, str], dict[str, Any]] = {}
    for m in match_result['matched']:
        key = (m['backend_method'], m['backend_path'])
        path_match_index[key] = m

    # 给每个 interface 加前端信息
    for iface in registry.get('interfaces', []):
        method = iface.get('http_method', iface.get('method', '')).upper()
        path = iface.get('full_path', iface.get('path', ''))
        key = (method, path)

        match = path_match_index.get(key)
        if match:
            consumers = []
            for c in match['frontend_calls']:
                consumers.append({
                    "frontend": c['frontend'],
                    "component": c['component'],
                    "file": c['file'],
                    "line": c['line'],
                    "raw_url": c['raw_url'],
                    "call_source": "axios",  # 简化，实际可以从 call 里带
                    "has_then_after": c['has_then_after'],
                    "has_await": c['has_await'],
                })
            iface['frontend_consumers'] = consumers
            iface['frontend_callers'] = match['frontend_callers']
            iface['frontend_call_count'] = match['call_count']
            iface['frontend_priority_score'] = match['confidence'] * min(match['call_count'] / 5.0, 1.0)
        else:
            iface['frontend_consumers'] = []
            iface['frontend_callers'] = []
            iface['frontend_call_count'] = 0
            iface['frontend_priority_score'] = 0.0

    # 给 registry 根加 frontend 汇总
    summary = match_result['summary']
    registry['frontend'] = {
        "enabled": True,
        "summary": summary,
        # 只保留摘要级别的 matched 信息，详细 call 在 interfaces 里
        "matched_count": summary['matched_pairs'],
        "unmatched_frontend_count": len(match_result['unmatched_frontend']),
        "unmatched_backend_count": len(match_result['unmatched_backend']),
        "backend_never_called_percent": round(
            summary['backend_never_called'] / max(summary['backend_total'], 1) * 100, 1
        ),
        # 列出从未被调用的后端接口（用于 modeler 降级）
        "backend_never_called": [
            {
                "method": u['method'],
                "path": u['path'],
                "controller": u['controller'],
            }
            for u in match_result['unmatched_backend'][:50]  # 限制数量
        ],
    }

    log.info("✅ 前端合并完成:")
    log.info("   registry.frontend.enabled = True")
    log.info("   %d 个 interface 有 frontend_consumers",
             sum(1 for i in registry['interfaces'] if i.get('frontend_consumers')))
    log.info("   backend_never_called: %d/%d (%.0f%%)",
             summary['backend_never_called'], summary['backend_total'],
             summary['backend_never_called'] / max(summary['backend_total'], 1) * 100)

    return registry
