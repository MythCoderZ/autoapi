"""
frontend_detector.py — 扫描前端项目，提取 API 调用图。

支持:
  - Vue (.vue) / React (.jsx/.tsx) / 原生 JS/TS 单文件
  - 多前端路径（逗号分隔）
  - axios / fetch / 自封装 request 的常见调用模式
  - URL 归一化（网关前缀剥离、路径参数统一）
  - baseURL 识别（axios.defaults.baseURL）
  - API Gateway 路由配置解析（Spring Cloud Gateway / Kong）

不做（MVP 范围）:
  - 跨函数 .then/await 链追踪
  - 运行时动态 URL（变量拼的）
  - Node.js 后端（非前端）

产出: FrontendCallGraph
  {
    "frontends": { "frontend-name": { "path": ..., "framework": ... } },
    "calls": [
      {
        "frontend": "sonic-client-web",
        "file": "src/views/Login.vue",
        "component": "Login",
        "line": 44,
        "method": "POST",
        "raw_url": "/controller/users/login",
        "normalized_url": "/users/login",
        "call_source": "axios",
        "has_then_after": true,
        "has_await": false,
      }
    ],
    "unique_calls": { ("POST", "/users/login"): { count: 3, files: [...] } },
    "base_urls": { "sonic-client-web": "/controller" },
    "gateway_routes": [...],  // 如果有 gateway 配置
  }
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

log = logging.getLogger("frontend_detector")

# 调用点向后看多少行来判断 .then/await 续接
_LOOKAHEAD_LINES = 15
# 包装函数体内搜索 URL 字面量的最大窗口（字符）
_WRAPPER_BLOCK_CHARS = 1200

# ── 调用模式正则 ─────────────────────────────────────────────

# axios.get/post/put/delete(url, ...)
_AXIOS_DIRECT = re.compile(
    r'(?:axios|this\.axios|window\.axios)\.(get|post|put|delete|patch)\s*\(\s*'
    r'["\']([^"\']+)["\']',
    re.IGNORECASE,
)

# http.get / request.post / api.method (自封装)
_HTTP_WRAPPERS = re.compile(
    r'(?:http|req|request|api|client|svc|_fetch)\.(get|post|put|delete|patch)\s*\(\s*'
    r'["\']([^"\']+)["\']',
    re.IGNORECASE,
)

# axios(url, { method: 'POST' })
_AXIOS_CONFIG = re.compile(
    r'(?:axios|http|request)\s*\(\s*["\']([^"\']+)["\']\s*,\s*\{[^}]*?method\s*:\s*["\'](\w+)["\']',
    re.DOTALL | re.IGNORECASE,
)

# http({ url: '/xxx', method: 'POST' }) — config 对象作为唯一参数 (URL 在前)
_CONFIG_FIRST_URL = re.compile(
    r'(?:axios|http|request|api|client)\s*\(\s*\{[^}]*?url\s*:\s*["\']([^"\']+)["\'][^}]*?method\s*:\s*["\'](\w+)["\']',
    re.DOTALL | re.IGNORECASE,
)
# http({ method: 'POST', url: '/xxx' }) — method 在前
_CONFIG_FIRST_METHOD = re.compile(
    r'(?:axios|http|request|api|client)\s*\(\s*\{[^}]*?method\s*:\s*["\'](\w+)["\'][^}]*?url\s*:\s*["\']([^"\']+)["\']',
    re.DOTALL | re.IGNORECASE,
)

# fetch(url, { method: 'POST' })
_FETCH_CONFIG = re.compile(
    r'fetch\s*\(\s*["\']([^"\']+)["\']\s*(?:,\s*\{[^}]*?method\s*:\s*["\'](\w+)["\'])?',
    re.DOTALL | re.IGNORECASE,
)

# URL 模板字符串: axios.get(`/users/${id}`)
_TEMPLATE_CALL = re.compile(
    r'(?:axios|http|request)\.(get|post|put|delete|patch)\s*\(\s*`([^`]+)`',
    re.IGNORECASE,
)

# axios.defaults.baseURL = "..."
_BASE_URL = re.compile(
    r'(?:axios|http|request)\.defaults\.baseURL\s*=\s*["\']([^"\']+)["\']',
    re.IGNORECASE,
)

# ── then 链 / 条件分支 / store 追踪 正则 ───────────────────────

# .then(resp => { ... axios.next() ... }) 回调体内的下一个 axios 调用
_THEN_CALLBACK_AXIOS = re.compile(
    r'\.then\s*\(\s*(?:\w+)\s*(?::\s*\w+)?\s*=>\s*\{([^}]*?)\}',
    re.DOTALL,
)

# async func 内 `await first(); const r = await second();` — 捕获连续 await
_AWAIT_SEQ = re.compile(
    r'await\s+(?:(?:axios|http|request|api)\.(?:get|post|put|delete|patch)\s*\(\s*["\']([^"\']+)["\']'
    r'|(?:axios|http|request)\s*\(\s*["\']([^"\']+)["\'])',
    re.IGNORECASE,
)

# 条件分支: if (resp.code === 2000) { axios.next() }
# 变体: resp.data.code, res.code, data.code, that.$modal.msgSuccess 后的调用
_CONDITIONAL_BLOCK = re.compile(
    r'if\s*\(\s*(?:resp|res|response|result|data)\.code\s*(?:===|==|!==|!=)\s*(\d+)'
    r'[^}]*?\{([^}]{0,500}?)(?:axios|http|request|api)\.(get|post|put|delete|patch)\s*\(\s*["\']([^"\']+)["\']',
    re.DOTALL | re.IGNORECASE,
)

# Vuex / Pinia store 调用
_VUEX_COMMIT = re.compile(
    r'(?:store|this\.\$store|pinia)\.(?:commit|dispatch)\s*\(\s*["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_VUEX_HELPER = re.compile(
    r'(?:mapActions|mapMutations)\s*\(\s*["\']([^"\']+)["\']',
    re.IGNORECASE,
)

# ── 网关前缀黑名单（归一化时自动剥离） ────────────────────────

_GATEWAY_PREFIXES = [
    '/api/gateway', '/api/v1', '/api/v2', '/api/v3',
    '/api', '/gateway', '/controller', '/admin', '/api-admin',
    '/v1', '/v2', '/v3', '/v4', '/v5',
    '/services', '/service',
]


def _detect_framework(file_paths: list[str]) -> str:
    """检测前端项目类型"""
    vue_count = sum(1 for f in file_paths if f.endswith('.vue'))
    jsx_count = sum(1 for f in file_paths if f.endswith(('.jsx', '.tsx')))
    ts_count  = sum(1 for f in file_paths if f.endswith('.ts'))
    if vue_count > 0:
        return "vue"
    if jsx_count > 0:
        return "react"
    if ts_count > 0:
        return "vanilla-ts"
    return "vanilla-js"


def _normalize_url(url: str, base_url: str = "") -> str:
    """URL 归一化 — 剥离网关前缀 + 统一路径参数

    Example:
        '/controller/users/login'    → '/users/login'
        '/api/v1/orders/{id}'        → '/orders/{param}'
        `${baseURL}/users/${userId}` → '/users/{param}'
    """
    u = url.strip().rstrip('/')

    # 去掉 baseURL 前缀
    if base_url and u.startswith(base_url):
        u = u[len(base_url):]

    # 剥离 http(s) 协议
    u = re.sub(r'^https?://[^/]+', '', u)

    # 统一各种路径参数风格 → {param}
    u = re.sub(r'/\$\{[^}]+\}', '/{param}', u)   # JS 模板 ${id}
    u = re.sub(r'/:[\w]+',      '/{param}', u)   # Express :id
    u = re.sub(r'/<[^>]+>',     '/{param}', u)   # Flask <id>
    u = re.sub(r'/\{[^}]+\}',   '/{param}', u)   # Spring {id} (已经是这个风格的不动)

    # 剥离网关前缀（从长到短尝试）
    for prefix in sorted(_GATEWAY_PREFIXES, key=len, reverse=True):
        if u == prefix:
            u = ""
            break
        if u.startswith(prefix + '/'):
            u = u[len(prefix):]
            break

    # 如果剥离后变空，保留原始（可能是根路径）
    if not u:
        u = url.rstrip('/')

    return u.lower()


def _extract_component_name(file_path: str) -> str:
    """从文件路径提取组件名"""
    basename = os.path.basename(file_path)
    name, _ = os.path.splitext(basename)
    return name


def _glob_frontend_files(root: str) -> list[str]:
    """扫描前端文件"""
    result = []
    for dp, dn, fns in os.walk(root):
        # 跳过 node_modules / dist / build / .git
        dn[:] = [d for d in dn if d not in (
            'node_modules', '.git', 'dist', 'build', '.next', '.nuxt',
            'coverage', 'target', '__pycache__', '.idea', '.vscode',
        )]
        for f in fns:
            if f.endswith(('.vue', '.js', '.ts', '.jsx', '.tsx', '.svelte')):
                result.append(os.path.join(dp, f))
    return result


# C6: 前端文件内容缓存 —— 同一次扫描中同一个文件会被多个阶段（baseURL / framework
# 识别 / 调用点 / then 链 / 包装函数索引 / store）重复读取 6 次以上；改为按绝对路径
# 只读一次并复用，且统一 errors="ignore"，避免个别非 UTF-8 文件被整文件跳过。
_CONTENT_CACHE: dict[str, str | None] = {}


def _read_text(fp: str) -> str | None:
    """读取前端文件内容（进程内缓存，解码错误忽略；不可读返回 None）。"""
    key = os.path.abspath(fp)
    if key in _CONTENT_CACHE:
        return _CONTENT_CACHE[key]
    try:
        with open(key, encoding="utf-8", errors="ignore") as f:
            text: str | None = f.read()
    except OSError:
        text = None
    _CONTENT_CACHE[key] = text
    return text


def scan_base_urls(file_paths: list[str]) -> dict[str, str]:
    """扫描 axios baseURL 配置"""
    base_urls = {}
    for fp in file_paths:
        content = _read_text(fp)
        if content is None:
            continue
        for m in _BASE_URL.finditer(content):
            url = m.group(1).rstrip('/')
            fname = os.path.basename(fp)
            base_urls[fname] = url
            log.debug("  baseURL found: %s = %s (in %s)", fp, url, fname)
    # 也查 .env / .env.development / vite.config 里的 VITE_API_BASE_URL
    return base_urls


def scan_frontends(frontend_paths: str | list[str]) -> dict[str, Any]:
    """扫描前端项目，返回 FrontendCallGraph

    Args:
        frontend_paths: 单个路径或逗号分隔的多路径
    """
    if isinstance(frontend_paths, str):
        paths = [p.strip() for p in frontend_paths.split(",") if p.strip()]
    else:
        paths = list(frontend_paths)

    _CONTENT_CACHE.clear()  # 每轮扫描重新读取，避免复用上一轮内容

    all_calls: list[dict[str, Any]] = []
    frontends_info: dict[str, dict[str, Any]] = {}
    base_urls_global: dict[str, str] = {}

    for fp in paths:
        fp = fp.strip()
        if not os.path.isdir(fp):
            log.warning("前端路径不存在，跳过: %s", fp)
            continue

        fe_name = os.path.basename(os.path.abspath(fp))
        log.info("扫描前端: %s (%s)", fe_name, fp)

        file_paths = _glob_frontend_files(fp)
        framework = _detect_framework(file_paths)
        frontends_info[fe_name] = {
            "path": os.path.abspath(fp),
            "framework": framework,
            "file_count": len(file_paths),
        }
        log.info("  framework=%s, files=%d", framework, len(file_paths))

        # 扫描 baseURL
        bus = scan_base_urls(file_paths)
        # 取最长的那个作为项目级 baseURL
        if bus:
            project_base = max(bus.values(), key=len)
            base_urls_global[fe_name] = project_base
            log.info("  baseURL=%s", project_base)

        # 扫描每个文件
        for fpath in file_paths:
            content = _read_text(fpath)
            if content is None:
                continue
            lines = content.splitlines(keepends=True)

            component = _extract_component_name(fpath)
            rel_path = os.path.relpath(fpath, fp)

            # 模式 0: config-first — 多行 content 匹配 (RuoYi-Vue, mall-admin-web 等)
            for m in _CONFIG_FIRST_URL.finditer(content):
                raw_url, method = m.group(1), m.group(2).upper()
                # 找到 URL 在原始 content 中的大致行号
                line_no = content[:m.start()].count('\n') + 1
                call = _make_call(fe_name, rel_path, component, line_no, method, raw_url,
                                  '', base_urls_global.get(fe_name, ''), 'config_first', content)
                if call:
                    all_calls.append(call)
            for m in _CONFIG_FIRST_METHOD.finditer(content):
                method, raw_url = m.group(1).upper(), m.group(2)
                line_no = content[:m.start()].count('\n') + 1
                call = _make_call(fe_name, rel_path, component, line_no, method, raw_url,
                                  '', base_urls_global.get(fe_name, ''), 'config_first', content)
                if call:
                    all_calls.append(call)

            for i, line in enumerate(lines):
                # 模式 1: axios.method(url)
                for m in _AXIOS_DIRECT.finditer(line):
                    method, raw_url = m.group(1).upper(), m.group(2)
                    # 看后续行有没有 .then 或 await
                    later = ''.join(lines[i + 1:i + 1 + _LOOKAHEAD_LINES])
                    call = _make_call(fe_name, rel_path, component, i+1, method, raw_url,
                                      later, base_urls_global.get(fe_name, ''), 'axios', content)
                    if call:
                        all_calls.append(call)

                # 模式 2: http.request.method(url) — 自封装
                for m in _HTTP_WRAPPERS.finditer(line):
                    method, raw_url = m.group(1).upper(), m.group(2)
                    later = ''.join(lines[i + 1:i + 1 + _LOOKAHEAD_LINES])
                    call = _make_call(fe_name, rel_path, component, i+1, method, raw_url,
                                      later, base_urls_global.get(fe_name, ''), 'wrapper', content)
                    if call:
                        all_calls.append(call)

                # 模式 3: axios(url, {method})
                for m in _AXIOS_CONFIG.finditer(line):
                    raw_url, method = m.group(1), m.group(2).upper()
                    call = _make_call(fe_name, rel_path, component, i+1, method, raw_url,
                                      '', base_urls_global.get(fe_name, ''), 'axios_config', content)
                    if call:
                        all_calls.append(call)

                # 模式 4: fetch(url, {method})
                for m in _FETCH_CONFIG.finditer(line):
                    raw_url = m.group(1)
                    method = (m.group(2) or 'GET').upper()
                    call = _make_call(fe_name, rel_path, component, i+1, method, raw_url,
                                      '', base_urls_global.get(fe_name, ''), 'fetch', content)
                    if call:
                        all_calls.append(call)

                # 模式 5: 模板字符串 axios.method(`url`)
                for m in _TEMPLATE_CALL.finditer(line):
                    method, raw_url = m.group(1).upper(), m.group(2)
                    later = ''.join(lines[i + 1:i + 1 + _LOOKAHEAD_LINES])
                    call = _make_call(fe_name, rel_path, component, i+1, method, raw_url,
                                      later, base_urls_global.get(fe_name, ''), 'template', content)
                    if call:
                        all_calls.append(call)

    # 去重 + 聚合 unique_calls
    unique_counter: Counter = Counter()
    unique_files: dict[tuple[str, str], list[str]] = defaultdict(list)
    for c in all_calls:
        key = (c['method'], c['normalized_url'])
        unique_counter[key] += 1
        fe_fname = f"{c['frontend']}:{c['file']}"
        if fe_fname not in unique_files[key]:
            unique_files[key].append(fe_fname)

    unique_calls = {}
    for (m, u), count in unique_counter.items():
        unique_calls[(m, u)] = {
            "count": count,
            "files": unique_files[(m, u)],
        }

    result = {
        "frontends": frontends_info,
        "base_urls": base_urls_global,
        "calls": all_calls,
        "unique_calls": unique_calls,
        "total_files": sum(fi["file_count"] for fi in frontends_info.values()),
        "total_call_lines": len(all_calls),
        "unique_call_count": len(unique_calls),
    }

    # P2 扩展: then 链 + 条件分支 + Vuex/Pinia store 追踪
    log.info("🔗 追踪 then 链 / 条件分支 / store 调用...")
    result['then_chains'] = _scan_then_chains(result, paths, base_urls_global)
    result['conditional_chains'] = _scan_conditional_chains(result, paths, base_urls_global)
    # 现代前端通过 src/api 包装函数调用接口，需先建索引再识别调用序列
    wrapper_index = _build_wrapper_index(paths, base_urls_global)
    wrapper_then, wrapper_cond = _scan_wrapper_call_chains(paths, base_urls_global, wrapper_index)
    if wrapper_then or wrapper_cond:
        log.info("   包装函数链: %d 个 API 函数, %d then 链, %d 条件链",
                 sum(len(v) for v in wrapper_index.values()),
                 len(wrapper_then), len(wrapper_cond))
    result['then_chains'].extend(wrapper_then)
    result['conditional_chains'].extend(wrapper_cond)
    result['store_invocations'] = _scan_store_calls(result, paths)

    log.info("📡 前端扫描完成: %d 个前端, %d 处调用, %d 个唯一接口, %d then链, %d 条件链, %d store调用",
             len(frontends_info), len(all_calls), len(unique_calls),
             len(result['then_chains']), len(result['conditional_chains']),
             len(result['store_invocations']))
    return result


# ── P2-1: then 链两阶段追踪 ─────────────────────────────────

def _scan_then_chains(result: dict[str, Any], paths: list[str],
                      base_urls: dict[str, str]) -> list[dict[str, Any]]:
    """跨 .then / await 链追踪: 从第一个 axios → .then 回调里的下一个 axios

    产出 edge: { from: "POST /login", to: "GET /profile", type: "then_chain",
                 frontend, file, line, confidence }
    """
    edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()  # (fe, from, to, type)

    for path in paths:
        fe_name = os.path.basename(os.path.abspath(path))
        burl = base_urls.get(fe_name, '')
        for fpath in _glob_frontend_files(path):
            content = _read_text(fpath)
            if content is None:
                continue
            rel = os.path.relpath(fpath, path)

            # 阶段 1: 找 .then(resp => { ... }) 回调块
            for m in _THEN_CALLBACK_AXIOS.finditer(content):
                callback_body = m.group(1)
                then_block_start = m.start()

                # 在回调里找下一个 axios 调用
                inner_calls = []
                for pat in (_AXIOS_DIRECT, _HTTP_WRAPPERS, _AXIOS_CONFIG, _TEMPLATE_CALL):
                    for im in pat.finditer(callback_body):
                        if pat == _AXIOS_CONFIG:
                            inner_calls.append((im.start(), im.group(2).upper(), im.group(1)))
                        else:
                            inner_calls.append((im.start(), im.group(1).upper(), im.group(2)))
                inner_calls.sort(key=lambda x: x[0])
                if not inner_calls:
                    continue

                # 找到 then 之前最近的一个 axios 调用 (from)
                before_block = content[:then_block_start]
                last_call = None
                for pat in (_AXIOS_DIRECT, _HTTP_WRAPPERS, _AXIOS_CONFIG, _TEMPLATE_CALL):
                    for bm in pat.finditer(before_block):
                        if pat == _AXIOS_CONFIG:
                            last_call = (bm.end(), bm.group(2).upper(), bm.group(1))
                        else:
                            last_call = (bm.end(), bm.group(1).upper(), bm.group(2))

                if last_call is None:
                    continue

                from_method, from_url = last_call[1], _normalize_url(last_call[2], burl)
                for _, to_method, to_url in inner_calls:
                    norm_to = _normalize_url(to_url, burl)
                    key = (fe_name, from_method + from_url, to_method + norm_to, 'then_chain')
                    if key in seen:
                        continue
                    seen.add(key)
                    edges.append({
                        "from_method": from_method,
                        "from_url": from_url,
                        "to_method": to_method,
                        "to_url": norm_to,
                        "chain_type": "then_chain",
                        "frontend": fe_name,
                        "file": rel,
                        "confidence": 0.9,
                    })

            # 阶段 2: 找 await 连续调用（async 函数内）
            all_awaits = list(_AWAIT_SEQ.finditer(content))
            for i in range(len(all_awaits) - 1):
                cur_m = all_awaits[i]
                nxt_m = all_awaits[i + 1]
                from_url = cur_m.group(1) or cur_m.group(2)
                to_url = nxt_m.group(1) or nxt_m.group(2)
                if not from_url or not to_url:
                    continue
                # 粗略判断是否在同一个 async 函数内
                between = content[cur_m.start():nxt_m.start()]
                # 简单启发: 中间没有 } 独立成段
                norm_from = _normalize_url(from_url, burl)
                norm_to = _normalize_url(to_url, burl)
                key = (fe_name, 'GET' + norm_from, 'GET' + norm_to, 'await_seq')
                if key in seen or norm_from == norm_to:
                    continue
                seen.add(key)
                edges.append({
                    "from_method": "GET",  # await 序列不精确, 保守写 GET
                    "from_url": norm_from,
                    "to_method": "GET",
                    "to_url": norm_to,
                    "chain_type": "await_sequence",
                    "frontend": fe_name,
                    "file": rel,
                    "confidence": 0.6,
                })

    return edges


# ── P2-1b: API 包装函数调用序列（现代前端的真实写法） ─────────────

# export function listUser(query) { return request({ url: '/system/user/list', method: 'get' }) }
_WRAPPER_FN_DECL = re.compile(
    r'export\s+(?:async\s+)?(?:function\s+([A-Za-z_$][\w$]*)'
    r'|const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>)',
)
_URL_LITERAL = re.compile(r'url\s*:\s*["\'`]([^"\'`]+)["\'`]')
_METHOD_LITERAL = re.compile(r'method\s*:\s*["\'`]?([a-zA-Z]+)["\'`]?')
_BARE_URL = re.compile(r'(?:request|http|axios)\s*\(\s*["\'`]([^"\'`]+)["\'`]')


def _balanced_block(text: str, open_idx: int) -> str:
    """从 `{` 开始截取配平的代码块（粗略跳过字符串，避免被 } 截断）。"""
    depth = 0
    quote = ""
    esc = False
    for i in range(open_idx, len(text)):
        ch = text[i]
        if quote:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "\"'`":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1:i]
    return text[open_idx + 1:]


def _brace_depth_map(content: str) -> list[int]:
    """逐字符的花括号深度（跳过字符串/模板串），用于判断调用是否在同一回调内。"""
    depths = [0] * (len(content) + 1)
    depth = 0
    quote = ""
    esc = False
    i = 0
    while i < len(content):
        ch = content[i]
        depths[i] = depth
        if quote:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                quote = ""
        elif ch in "\"'`":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    depths[len(content)] = depth
    return depths


def _find_call_body(content: str, then_pos: int) -> str:
    """取 `.then(...)` 回调体：支持 res => {...} / (res) => {...} / function(res){...}。"""
    paren = content.find("(", then_pos)
    if paren < 0:
        return ""
    arrow = content.find("=>", paren)
    if arrow >= 0 and arrow - paren <= 160:
        brace = content.find("{", arrow)
        if brace >= 0 and brace - arrow <= 8:
            return _balanced_block(content, brace)
        close = content.find(")", arrow)
        return content[arrow + 2:close if close > 0 else arrow + 400]
    # function (res) { ... }
    brace = content.find("{", paren)
    if brace >= 0 and brace - paren <= 80:
        return _balanced_block(content, brace)
    return ""


def _build_wrapper_index(paths: list[str], base_urls: dict[str, str]) -> dict[str, dict[str, tuple[str, str]]]:
    """构建 前端项目 → API 包装函数名 → (method, normalized_url) 索引。"""
    index: dict[str, dict[str, tuple[str, str]]] = {}
    for path in paths:
        fe_name = os.path.basename(os.path.abspath(path))
        burl = base_urls.get(fe_name, "")
        per_fe: dict[str, tuple[str, str]] = {}
        for fpath in _glob_frontend_files(path):
            content = _read_text(fpath)
            if content is None:
                continue
            decls = list(_WRAPPER_FN_DECL.finditer(content))
            for i, m in enumerate(decls):
                name = m.group(1) or m.group(2)
                end = decls[i + 1].start() if i + 1 < len(decls) else len(content)
                block = content[m.end():min(end, m.end() + _WRAPPER_BLOCK_CHARS)]
                um = _URL_LITERAL.search(block) or _BARE_URL.search(block)
                if not um:
                    continue
                raw_url = um.group(1)
                # 处理字符串拼接：url: '/order/' + id → /order/{param}
                suffix = block[um.end():um.end() + 40].lstrip()
                if raw_url.endswith("/") or suffix.startswith("+"):
                    raw_url = raw_url.rstrip("/") + "/{param}"
                mm = _METHOD_LITERAL.search(block)
                method = (mm.group(1) if mm else "get").upper()
                per_fe[name] = (method, _normalize_url(raw_url, burl))
        if per_fe:
            index[fe_name] = per_fe
    return index


def _scan_wrapper_call_chains(paths: list[str], base_urls: dict[str, str],
                              wrapper_index: dict[str, dict[str, tuple[str, str]]]
                              ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """扫描包装函数调用序列：`login().then(() => getInfo())` / `await a(); await b()`。

    现代 Vue/React 项目几乎不在视图层直连 axios，而是调用 `src/api/*.js` 里的
    包装函数。这里先建立"函数名 → 接口"索引，再在调用点识别 then/条件/await 序列。
    """
    then_edges: list[dict[str, Any]] = []
    cond_edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()

    for path in paths:
        fe_name = os.path.basename(os.path.abspath(path))
        fn_index = wrapper_index.get(fe_name, {})
        if not fn_index:
            continue
        burl = base_urls.get(fe_name, "")
        call_re = re.compile(
            r'(?<![\w$.])(?:' + "|".join(re.escape(n) for n in sorted(fn_index, key=len, reverse=True))
            + r')\s*\(')

        for fpath in _glob_frontend_files(path):
            content = _read_text(fpath)
            if content is None:
                continue
            rel = os.path.relpath(fpath, path)

            def _resolve(match) -> tuple[str, str] | None:
                name = match.group(0).split("(")[0].strip().lstrip("$.")
                return fn_index.get(name)

            def _emit(from_call, to_call, chain_type: str, cond: str, pos: int,
                      confidence: float | None = None) -> None:
                if not from_call or not to_call:
                    return
                fm, fu = from_call
                tm, tu = to_call
                if fu == tu:
                    return
                key = (fe_name, fm + fu, tm + tu, chain_type)
                if key in seen:
                    return
                seen.add(key)
                edge = {
                    "from_method": fm,
                    "from_url": fu,
                    "to_method": tm,
                    "to_url": tu,
                    "chain_type": chain_type,
                    "frontend": fe_name,
                    "file": rel,
                    "line": content[:pos].count("\n") + 1,
                    "confidence": confidence if confidence is not None else
                    {"then_chain": 0.88, "conditional_chain": 0.85,
                     "await_sequence": 0.6}[chain_type],
                }
                if cond:
                    edge["condition_code"] = cond[:120]
                # 三类边都进入 then_edges：链类型由 chain_type 区分
                then_edges.append(edge)

            for m in call_re.finditer(content):
                from_call = _resolve(m)
                if not from_call:
                    continue
                then_pos = content.find(".then", m.end(), m.end() + 100)
                if then_pos < 0:
                    continue
                body = _find_call_body(content, then_pos)
                if not body:
                    continue
                body_start = then_pos
                inner = list(call_re.finditer(body))
                # 条件分支内的调用单独标记（用绝对偏移，避免 id() 复用）
                cond_offsets: set[int] = set()
                for cm in re.finditer(r'if\s*\(([^)]{0,160})\)\s*\{', body):
                    block = _balanced_block(body, cm.end() - 1)
                    cond_text = cm.group(1).strip()
                    for im in call_re.finditer(block):
                        cond_offsets.add(cm.end() - 1 + 1 + im.start())
                        _emit(from_call, _resolve(im), "conditional_chain", cond_text,
                              body_start + cm.start())
                for im in inner:
                    to_call = _resolve(im)
                    if not to_call:
                        continue
                    if im.start() in cond_offsets:
                        continue
                    _emit(from_call, to_call, "then_chain", "", body_start + im.start())

            # await 序列：同一文件内相邻的包装函数 await 调用
            await_re = re.compile(r'await\s+(?:' + "|".join(
                re.escape(n) for n in sorted(fn_index, key=len, reverse=True)) + r')\s*\(')
            awaits = list(await_re.finditer(content))
            for cur, nxt in zip(awaits, awaits[1:]):
                if nxt.start() - cur.start() > 1200:
                    continue
                between = content[cur.end():nxt.start()]
                if re.search(r'^\s*\}\s*$', between, re.M):
                    continue
                # 分支互斥（if/else）里的两个调用不是先后关系
                if re.search(r'\belse\b', between):
                    continue
                from_call = fn_index.get(cur.group(0)[5:].split("(")[0].strip())
                to_call = fn_index.get(nxt.group(0)[5:].split("(")[0].strip())
                if not from_call or not to_call:
                    continue
                _emit(from_call, to_call, "await_sequence", "", cur.start())

            # 跨 .then 的链式调用：delUser(ids)}).then(() => { getUserList() }
            # 两个包装函数调用之间只隔一个 .then 回调边界，属于真实的先后关系。
            calls = list(call_re.finditer(content))
            depths = _brace_depth_map(content) if calls else []
            for a, b in zip(calls, calls[1:]):
                between = content[a.end():b.start()]
                if len(between) > 400 or not _THEN_CONTINUATION.match(between):
                    continue
                # b 必须真正位于 then 回调内部（深度 +1），否则只是相邻的并行调用
                if depths and depths[b.start()] <= depths[a.end()]:
                    continue
                # 出现独立成行的 `}` / `},` 说明已经跨出回调或方法
                if re.search(r'^\s*\}\s*,?\s*$', between, re.M):
                    continue
                # 出现新的方法/函数定义说明是相邻两个方法，不是链式调用
                if re.search(r'^\s*(?:async\s+)?[A-Za-z_$][\w$]*\s*\([^)]*\)\s*\{\s*$',
                             between, re.M):
                    continue
                _emit(_resolve(a), _resolve(b), "then_chain", "", a.start(),
                      confidence=0.72)

    cond_edges = [e for e in then_edges if e["chain_type"] == "conditional_chain"]
    then_edges = [e for e in then_edges if e["chain_type"] != "conditional_chain"]
    return then_edges, cond_edges


# 跨 `.then` 的链式调用：必须以 ")}.then(() => {" 这类纯链式衔接开头，
# 且中间不能再出现独立成行的 `}`（回调已结束）
_THEN_CONTINUATION = re.compile(
    r'^\s*\)?\s*\}?\s*\)?\s*\.then\s*\(\s*'
    r'(?:(?:async\s+)?function\s*\([^)]*\)|(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>)'
    r'\s*\{\s*',
    re.S,
)

# ── P2-2: 条件分支链识别 ────────────────────────────────────

def _scan_conditional_chains(result: dict[str, Any], paths: list[str],
                              base_urls: dict[str, str]) -> list[dict[str, Any]]:
    """识别 if (resp.code === 2000) { axios.next() } 条件分支

    产出 edge: { from, to, condition, chain_type: "conditional_chain", ... }
    """
    edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    for path in paths:
        fe_name = os.path.basename(os.path.abspath(path))
        burl = base_urls.get(fe_name, '')
        for fpath in _glob_frontend_files(path):
            content = _read_text(fpath)
            if content is None:
                continue
            rel = os.path.relpath(fpath, path)

            for m in _CONDITIONAL_BLOCK.finditer(content):
                code_val = m.group(1)
                cond_block = m.group(2)
                to_method = m.group(3).upper()
                to_url = m.group(4)
                norm_to = _normalize_url(to_url, burl)

                # 尝试回溯条件块之前的最近 axios 作为 from
                before = content[:m.start()]
                last_call = None
                for pat in (_AXIOS_DIRECT, _HTTP_WRAPPERS):
                    for bm in pat.finditer(before):
                        last_call = bm
                if last_call is None:
                    continue
                fm = last_call.group(1).upper()
                fu = _normalize_url(last_call.group(2), burl)

                key = (fe_name, fm + fu, to_method + norm_to)
                if key in seen or fu == norm_to:
                    continue
                seen.add(key)

                edges.append({
                    "from_method": fm,
                    "from_url": fu,
                    "to_method": to_method,
                    "to_url": norm_to,
                    "condition_code": code_val,
                    "chain_type": "conditional_chain",
                    "frontend": fe_name,
                    "file": rel,
                    "confidence": 0.85,
                })

    return edges


# ── P2-3: Vuex / Pinia store 追踪 ───────────────────────────

def _scan_store_calls(result: dict[str, Any], paths: list[str]) -> list[dict[str, Any]]:
    """识别前端 store 层的 mutation/action 调用

    产出: { store_name, action/mutation, frontend, file, called_from }
    """
    invocations: list[dict[str, Any]] = []
    store_files: dict[str, dict[str, Any]] = {}

    for path in paths:
        fe_name = os.path.basename(os.path.abspath(path))
        for fpath in _glob_frontend_files(path):
            content = _read_text(fpath)
            if content is None:
                continue
            rel = os.path.relpath(fpath, path)

            # 识别 store 文件
            if '/store/' in fpath.replace('\\', '/') or '/stores/' in fpath.replace('\\', '/'):
                store_files[rel] = {"content": content, "frontend": fe_name}

            # 识别调用点
            for m in _VUEX_COMMIT.finditer(content):
                action = m.group(1)
                invocations.append({
                    "frontend": fe_name,
                    "file": rel,
                    "store_action": action,
                    "called_from": rel,
                    "type": "vuex_dispatch",
                })
            for m in _VUEX_HELPER.finditer(content):
                action = m.group(1)
                invocations.append({
                    "frontend": fe_name,
                    "file": rel,
                    "store_action": action,
                    "called_from": rel,
                    "type": "vuex_helper",
                })

    # 在 store 文件里找哪些 action 包了 axios
    store_api_map: dict[str, list[str]] = {}
    for rel, info in store_files.items():
        store_content = info['content']
        apis_in_store = []
        for pat in (_AXIOS_DIRECT, _HTTP_WRAPPERS, _AXIOS_CONFIG):
            for m in pat.finditer(store_content):
                if pat == _AXIOS_CONFIG:
                    apis_in_store.append(_normalize_url(m.group(1)))
                else:
                    apis_in_store.append(_normalize_url(m.group(2)))
        if apis_in_store:
            store_api_map[rel] = list(set(apis_in_store))

    # 把 store 里的 API 调用附加到 invocations
    for inv in invocations:
        for store_rel, apis in store_api_map.items():
            # 粗略: 同前端的 store 文件可能被该 action 影响 (简化处理)
            if inv['frontend'] == store_files[store_rel]['frontend']:
                inv['store_apis'] = apis
                inv['store_file'] = store_rel

    log.info("  store 分析: %d 个 store 文件, %d 处 store 调用, %d 个 store 包 API",
             len(store_files), len(invocations), len(store_api_map))
    return invocations


# C10: `_make_call` 需要看调用行附近的上下文判断有没有 .then(。旧实现用
# `line*20` 估算字符偏移，遇到长行/缩进会定位错；改为按真实行边界切片。
# 行首偏移表按内容对象缓存（只保留当前文件一份，避免内存膨胀）。
_LINE_OFFSETS_CACHE: dict[int, tuple[str, list[int]]] = {}


def _line_window(content: str, line: int, radius: int = 10) -> str:
    """返回 content 中以第 line 行（1 起）为中心、上下各 radius 行的真实切片。"""
    if not content:
        return ""
    key = id(content)
    cached = _LINE_OFFSETS_CACHE.get(key)
    if cached is None or cached[0] is not content:
        offsets = [0]
        for idx, ch in enumerate(content):
            if ch == "\n":
                offsets.append(idx + 1)
        _LINE_OFFSETS_CACHE.clear()
        _LINE_OFFSETS_CACHE[key] = (content, offsets)
        cached = (content, offsets)
    offsets = cached[1]
    start = offsets[max(0, min(line - 1 - radius, len(offsets) - 1))]
    end_idx = min(len(offsets), line + radius)
    end = offsets[end_idx] if end_idx < len(offsets) else len(content)
    return content[start:end]


def _make_call(frontend: str, file: str, component: str, line: int,
               method: str, raw_url: str, later: str, base_url: str,
               call_source: str, full_content: str) -> dict[str, Any] | None:
    """构造一条 call 记录，过滤掉非 API 的 URL"""
    # 跳过明显不是 API 的 URL
    if raw_url.startswith(('#', '//', 'data:', 'javascript:')):
        return None
    if raw_url.endswith(('.png', '.jpg', '.gif', '.svg', '.css', '.ico', '.woff', '.ttf')):
        return None
    if raw_url in ('', '/', '*'):
        return None

    # 归一化
    normalized = _normalize_url(raw_url, base_url)

    # 检测 then / await 链（简单版：看后续有没有 .then() 或 await 关键字）
    has_then = '.then(' in later or '.then(' in _line_window(full_content, line)
    has_await = 'await ' in later

    return {
        "frontend": frontend,
        "file": file,
        "component": component,
        "line": line,
        "method": method,
        "raw_url": raw_url,
        "normalized_url": normalized,
        "call_source": call_source,
        "has_then_after": has_then,
        "has_await": has_await,
    }


# ── API Gateway 路由扫描 ─────────────────────────────────────

def scan_gateway_routes(gateway_path: str) -> list[dict[str, Any]]:
    """扫描 Spring Cloud Gateway / Kong 等 API Gateway 路由配置"""
    routes = []
    if not os.path.isdir(gateway_path):
        log.warning("gateway path 不存在: %s", gateway_path)
        return routes

    log.info("扫描 API Gateway 路由配置: %s", gateway_path)

    for dp, dn, fns in os.walk(gateway_path):
        dn[:] = [d for d in dn if d not in ('target', '.git', 'node_modules')]
        for f in fns:
            if not f.endswith(('.yml', '.yaml', '.properties', '.json', '.java')):
                continue
            fp = os.path.join(dp, f)
            content = _read_text(fp)
            if content is None:
                continue

            # Spring Cloud Gateway YAML
            for m in re.finditer(
                r'- id:\s*(\S+).*?uri:\s*(\S+).*?(?:predicates:.*?Path=([^\s,]+))?',
                content, re.DOTALL | re.IGNORECASE,
            ):
                routes.append({
                    "id": m.group(1),
                    "uri": m.group(2),
                    "path_predicate": m.group(3) or "*",
                    "source_file": fp,
                })

            # application.yml 里的 spring.cloud.gateway.routes
            for m in re.finditer(
                r'Path=([^\s,\']+)', content, re.IGNORECASE,
            ):
                routes.append({
                    "id": "",
                    "uri": "",
                    "path_predicate": m.group(1),
                    "source_file": fp,
                })

    log.info("  发现 %d 条 gateway 路由", len(routes))
    return routes
