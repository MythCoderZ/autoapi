#!/usr/bin/env python3
"""
api_layer — codegen 接口层（每个接口一处定义）

职责只有两件事：
  1. collect_api_index(scenarios)  从场景集合抽取 (method, 归一化 path) → 接口定义
  2. render_api_layer(...)         把接口索引渲染成 Java 源码（<Module>Api.java）

不依赖 Jinja，也不 import codegen_runner（避免循环依赖）：
模板渲染函数由调用方传入（codegen_runner.render_string）。
"""

from __future__ import annotations

import re
from pathlib import Path

# {id} / {id:.+} 这类 Spring 路径占位符
PATH_PLACEHOLDER_RE = re.compile(r'\{[^}/]+\}')
# ${var} / ${ctx:PRODUCER:FIELD} 这类运行时变量引用
RUNTIME_VAR_RE = re.compile(r'\$\{[^}]+\}')
# _api_id 尾巴：@OrderController:37
API_ID_SUFFIX_RE = re.compile(r'@[^@]*$')


def split_api_id(api_id: str) -> tuple[str, str]:
    """拆 `_api_id` 为 (HTTP 方法, 路径模板)，并去掉 `@Controller:line` 尾巴。

    例：'PUT /api/orders/{id}@OrderController:53' -> ('PUT', '/api/orders/{id}')
    非法/空值返回 ('', '')。
    """
    if not api_id:
        return '', ''
    raw = API_ID_SUFFIX_RE.sub('', str(api_id).strip())
    parts = raw.split(' ', 1)
    if len(parts) != 2:
        return '', ''
    return parts[0].upper(), parts[1].strip()


def normalize_path(path: str) -> str:
    """路径归一化：{id} / ${id} / 纯数字段 / 负数段 统一成 {}。

    这样 `/api/orders/-1`、`/api/orders/${id}`、`/api/orders/999999999`
    都会合并为 `/api/orders/{}`。
    """
    segs = str(path or '').strip().split('/')
    out = []
    for seg in segs:
        if not seg:
            out.append(seg)
            continue
        if PATH_PLACEHOLDER_RE.fullmatch(seg) or RUNTIME_VAR_RE.fullmatch(seg):
            out.append('{}')
        elif re.fullmatch(r'-?\d+', seg):
            out.append('{}')
        else:
            out.append(seg)
    return '/'.join(out)


def _placeholder_name(seg: str, index: int) -> str:
    """从 `{id}` / `{filename:.+}` / `${orderId}` 中取参数名，非法则退化为 argN。"""
    name = seg.strip()
    if name.startswith('$'):
        name = name[1:]
    name = name.strip('{} ')
    name = name.split(':', 1)[0]
    name = re.sub(r'[^a-zA-Z0-9_]', '_', name).strip('_')
    if not name:
        return f'arg{index}'
    if name[0].isdigit():
        name = 'p' + name
    return name


def _pascal(name: str) -> str:
    parts = [p for p in re.split(r'[^a-zA-Z0-9]+', name) if p]
    return ''.join(p[:1].upper() + p[1:] for p in parts)


def _module_of(path_template: str) -> str:
    """模块名：`/api/` 之后的第一个静态段；退化 default。"""
    segs = [s for s in path_template.strip('/').split('/') if s]
    if segs and segs[0].lower() == 'api':
        segs = segs[1:]
    if not segs:
        return 'default'
    first = segs[0]
    if PATH_PLACEHOLDER_RE.fullmatch(first) or RUNTIME_VAR_RE.fullmatch(first):
        return 'default'
    return re.sub(r'[^a-zA-Z0-9_]', '_', first).lower() or 'default'


def _method_name(http_method: str, path_template: str) -> str:
    """`{verb}{静态段...}`，占位符段记为 `ById` / `By<Name>`。

    GET /api/orders/{id}            -> getOrdersById
    POST /api/orders/{id}/cancel    -> postOrdersByIdCancel
    PUT /api/admin/users/{id}/role  -> putAdminUsersByIdRole
    """
    segs = [s for s in path_template.strip('/').split('/') if s]
    if segs and segs[0].lower() == 'api':
        segs = segs[1:]
    parts = [http_method.lower()]
    for i, seg in enumerate(segs, start=1):
        if PATH_PLACEHOLDER_RE.fullmatch(seg) or RUNTIME_VAR_RE.fullmatch(seg):
            name = _placeholder_name(seg, i)
            parts.append('By' + _pascal(name))
        else:
            parts.append(_pascal(seg))
    return ''.join(parts) or 'request'


def _iter_steps(scenario: dict):
    """按 prep / main / cleanup 顺序遍历场景 step。"""
    for phase in ('prep', 'cleanup'):
        for step in ((scenario.get(phase) or {}).get('steps') or []):
            yield step
    for step in (scenario.get('steps') or []):
        yield step


def collect_api_index(scenarios: list[dict]) -> dict:
    """从场景集合抽取接口索引。

    返回 {(METHOD, norm_path): {
        'http_method', 'path_template', 'placeholders', 'module', 'module_class',
        'method_name', 'api_ids',
    }}

    规则：
      - 以 `_api_id` 为准（去 @Controller:line 尾巴）；缺失时回退 method + path。
      - `step.method != _api_id` 的方法（N8 方法覆盖）不进索引，由 Api.send 直发。
      - 同一 key 的多个 `_api_id` 合并，javadoc 里列出全部来源。
    """
    index: dict = {}
    for scenario in scenarios:
        for step in _iter_steps(scenario):
            api_id = step.get('_api_id') or ''
            step_method = (step.get('method') or 'GET').upper()
            step_path = step.get('path') or ''
            if api_id:
                api_method, api_path = split_api_id(api_id)
                if not api_method or not api_path:
                    continue
                # N8：step 实际方法与接口方法不一致，走通用发送器，不生成错误方法的接口
                if step_method != api_method:
                    continue
                http_method, path_template = api_method, api_path
            else:
                if not step_path:
                    continue
                http_method, path_template = step_method, step_path

            key = (http_method, normalize_path(path_template))
            ep = index.get(key)
            if ep is None:
                ep = {
                    'http_method': http_method,
                    'path_template': path_template,
                    'placeholders': [],
                    'module': _module_of(path_template),
                    'module_class': '',
                    'method_name': _method_name(http_method, path_template),
                    'api_ids': set(),
                }
                ep['placeholders'] = [
                    _placeholder_name(m.group(0), i)
                    for i, m in enumerate(PATH_PLACEHOLDER_RE.finditer(path_template), start=1)
                ]
                ep['module_class'] = _pascal(ep['module'] or 'default') + 'Api'
                index[key] = ep
            if api_id:
                ep['api_ids'].add(str(api_id))

    # 方法名冲突消解（同一模块内）：确定性追加 _2/_3
    used: dict = {}
    for key in sorted(index.keys()):
        ep = index[key]
        module_class = ep['module_class']
        name = ep['method_name']
        bucket = used.setdefault(module_class, set())
        if name in bucket:
            i = 2
            while f'{name}_{i}' in bucket:
                i += 1
            ep['method_name'] = f'{name}_{i}'
            name = ep['method_name']
        bucket.add(name)
    return index


def _java_str(value) -> str:
    if value is None:
        return 'null'
    s = str(value).replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\t', '\\t')
    return f'"{s}"'


def _path_expr(path_template: str, placeholders: list[str]) -> str:
    """生成接口方法的路径表达式：无占位符为字面量，有占位符为字符串拼接。"""
    matches = list(PATH_PLACEHOLDER_RE.finditer(path_template))
    if not matches:
        return _java_str(path_template)
    pieces: list[str] = []
    last = 0
    for i, m in enumerate(matches):
        literal = path_template[last:m.start()]
        if literal:
            pieces.append(_java_str(literal))
        pieces.append(placeholders[i] if i < len(placeholders) else f'arg{i + 1}')
        last = m.end()
    tail = path_template[last:]
    if tail:
        pieces.append(_java_str(tail))
    if not pieces:
        return _java_str(path_template)
    return ' + '.join(pieces)


def render_api_layer(index: dict, backend: dict, package: str, output_dir: Path,
                     renderer) -> list[Path]:
    """把接口索引渲染成 `<pkg>/api/<Module>Api.java`。

    先在内存里算完全部文件内容，再落盘：渲染异常时不会留下半个目录，
    调用方可安全地整体回退 flat 布局。

    renderer: `render_string(template, context)`，由 codegen_runner 传入。
    """
    entry = backend.get('entry_templates', {}) or {}
    class_tpl_name = entry.get('api_class')
    method_tpl_name = entry.get('api_method')
    if not class_tpl_name or not method_tpl_name:
        raise ValueError('backend entry_templates 缺少 api_class / api_method 模板')

    template_dir = backend['_template_dir']
    class_tpl_path = template_dir / class_tpl_name
    method_tpl_path = template_dir / method_tpl_name
    if not class_tpl_path.exists() or not method_tpl_path.exists():
        raise FileNotFoundError(f'接口层模板缺失: {class_tpl_path} / {method_tpl_path}')

    class_tpl = class_tpl_path.read_text(encoding='utf-8')
    method_tpl = method_tpl_path.read_text(encoding='utf-8')

    api_package = package + '.api'
    grouped: dict = {}
    for key in sorted(index.keys()):
        ep = index[key]
        grouped.setdefault(ep['module_class'], []).append(ep)

    files: dict[Path, str] = {}
    pkg_dir = output_dir / 'src' / 'test' / 'java' / package.replace('.', '/') / 'api'
    for module_class in sorted(grouped.keys()):
        methods = []
        for ep in sorted(grouped[module_class], key=lambda e: (e['method_name'], e['path_template'])):
            placeholders = ep.get('placeholders') or []
            path_param_part = ''.join(f', String {p}' for p in placeholders)
            method_ctx = {
                'api_id_list': ', '.join(sorted(ep.get('api_ids') or [])) or
                               f"{ep['http_method']} {ep['path_template']}",
                'http_method': ep['http_method'],
                'path_template': ep['path_template'],
                'method_name': ep['method_name'],
                'path_param_part': path_param_part,
                'path_expr': _path_expr(ep['path_template'], placeholders),
            }
            methods.append(renderer(method_tpl, method_ctx))
        class_ctx = {
            'api_package': api_package,
            'module_class': module_class,
            'api_methods': '\n\n'.join(methods),
        }
        files[pkg_dir / f'{module_class}.java'] = renderer(class_tpl, class_ctx)

    written: list[Path] = []
    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        written.append(path)
    return written
