#!/usr/bin/env python3
"""
api-scenario-runner — codegen 模式
scenario YAML → Java + TestNG 可编译项目骨架

用法:
  python codegen_runner.py \
      --scenario <yaml_or_dir> \
      --framework restassured_testng \
      --output   <dir> \
      --package   com.example.api \
      --group-id  com.example \
      --artifact-id api-tests
"""

import argparse
import json as _json
import logging
import re
import sys
from datetime import datetime
from pathlib import Path

import yaml

from api_layer import collect_api_index, normalize_path, render_api_layer, split_api_id

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("codegen")

# 环境依赖校验：bootstrap 位于 api-test-pipeline/（编排层），子项目单独运行也引用之。
try:
    _broot = Path(__file__).resolve().parent.parent.parent  # API 根
    sys.path.insert(0, str(_broot / "api-test-pipeline"))
    from bootstrap import ensure_deps
    if not ensure_deps():
        log.error("codegen 所需依赖缺失且自动安装失败，请手动安装：pip install PyYAML")
        sys.exit(3)
except ImportError:
    log.error("bootstrap 缺失，无法校验依赖；请确认 api-test-pipeline 包含 bootstrap.py")

CODEGEN_BACKENDS_DIR = Path(__file__).resolve().parent.parent / "codegen" / "backends"

PLACEHOLDER_RE = re.compile(
    r'\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}'
    r'|\{([a-zA-Z_][a-zA-Z0-9_]*)\}'
)
# 接口路径里的 Spring 占位符（{id} / {filename:.+}）
PATH_PLACEHOLDER_RE = re.compile(r'\{[^}/]+\}')
# 运行时变量引用（${id} / ${ctx:PRODUCER:FIELD}）
RUNTIME_VAR_RE = re.compile(r'\$\{[^}]+\}')


def render_string(template: str, context: dict) -> str:
    """同时替换 {key} 和 {{ key }} 两种占位符；剩余的 {{ / }} 还原为 Java 字面量 { / }。"""
    def _sub(m: re.Match) -> str:
        key = m.group(1) or m.group(2)
        if key in context:
            return str(context[key])
        return m.group(0)
    result = PLACEHOLDER_RE.sub(_sub, template)
    result = result.replace('{{', '{').replace('}}', '}')
    return result


def to_java_identifier(name: str) -> str:
    s = re.sub(r'[^a-zA-Z0-9_]', '_', name)
    if s and s[0].isdigit():
        s = '_' + s
    return s


def to_snake_case(name: str) -> str:
    s = re.sub(r'[^a-zA-Z0-9]', '_', name)
    s = re.sub(r'_+', '_', s)
    return s.lower().strip('_') or 'step'


def to_class_name(scenario_id: str) -> str:
    parts = re.split(r'[^a-zA-Z0-9]+', scenario_id)
    head = ''.join(p[:1].upper() + p[1:] for p in parts if p)
    return (head or 'Scenario') + "Test"


def java_string_literal(s) -> str:
    if s is None:
        return "null"
    s = str(s).replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\t', '\\t')
    return f'"{s}"'


def expand_runtime_placeholders(s: str) -> str:
    """把 {uuid} / {timestamp} / {faker.xxx} 等 inline 模板占位符替换为 Java 运行时拼接表达式。"""
    s = re.sub(r'\{uuid\}', '" + UUID.randomUUID().toString() + "', s)
    s = re.sub(r'\{timestamp\}', '" + String.valueOf(System.currentTimeMillis()) + "', s)
    s = re.sub(r'\{faker\.([a-zA-Z_.()]+)\}', r'" + faker.\1 + "', s)
    return s


def _contains_var_ref(s) -> bool:
    """检测字符串是否含 ${var} / ${ctx:PRODUCER:FIELD} 引用，需要 resolveVars 处理。"""
    return bool(re.search(r'\$\{[^}]+\}', str(s) if s else ''))


def java_literal(val) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return str(val)
    return java_string_literal(val)


def discover_backends() -> dict:
    backends = {}
    if not CODEGEN_BACKENDS_DIR.exists():
        print(f"[WARN] codegen/backends dir not found at {CODEGEN_BACKENDS_DIR}", file=sys.stderr)
        return backends
    for child in sorted(CODEGEN_BACKENDS_DIR.iterdir()):
        if not child.is_dir():
            continue
        if child.name.startswith('_'):
            continue
        yaml_path = child / "backend.yaml"
        if not yaml_path.exists():
            continue
        try:
            with open(yaml_path, 'r', encoding='utf-8') as f:
                meta = yaml.safe_load(f)
            meta['_dir'] = child
            meta['_yaml_path'] = yaml_path
            meta['_template_dir'] = child / meta.get('template_dir', 'templates/')
            fid = meta.get('framework_id', child.name)
            backends[fid] = meta
        except Exception as e:
            print(f"[WARN] load backend {yaml_path}: {e}", file=sys.stderr)
    return backends


def load_scenarios(scenario_path: str) -> list:
    p = Path(scenario_path)
    if not p.exists():
        raise FileNotFoundError(f"scenario path not found: {scenario_path}")
    yamls = []
    if p.is_dir():
        for ext in ('*.yaml', '*.yml'):
            yamls.extend(sorted(p.rglob(ext)))
    else:
        yamls = [p]
    scenarios = []
    for y in yamls:
        with open(y, 'r', encoding='utf-8') as f:
            s = yaml.safe_load(f)
        if isinstance(s, dict):
            s['_source_path'] = str(y)
            scenarios.append(s)
    return scenarios


def translate_variables_init(variables: list) -> str:
    if not variables:
        return "// (no variables defined)"
    lines = []
    for v in variables:
        name = v.get('name', '')
        val = v.get('value', '')
        strategy = v.get('strategy', 'literal')

        if strategy == 'uuid':
            expr = (_value_template_to_java_expr(val, 'UUID.randomUUID().toString()', '{uuid}')
                    if isinstance(val, str) and '{uuid}' in val
                    else 'UUID.randomUUID().toString()')
        elif strategy == 'timestamp':
            expr = _value_template_to_java_expr(val, 'String.valueOf(System.currentTimeMillis())', '{timestamp}')
        elif strategy == 'faker':
            faker_expr = v.get('faker_expr', 'name().username()')
            expr = f'faker.{faker_expr}'
        elif strategy == 'inline_uuid':
            expr = '"test-user-" + UUID.randomUUID().toString().substring(0, 8)'
        elif strategy == 'inline_timestamp':
            expr = '"test-project-" + System.currentTimeMillis()'
        elif strategy == 'large_payload':
            try:
                size = max(1, int(v.get('size', 1000000)))
            except (TypeError, ValueError):
                size = 1000000
            expr = f"repeatChar('x', {size})"
        else:
            # literal：允许 ${other_var} 引用（如 test_username = test-user-${run_uuid}）
            if isinstance(val, str) and '${' in val:
                expr = f'resolveVars({java_string_literal(val)})'
            else:
                expr = java_string_literal(val)

        lines.append(f'vars.put({java_string_literal(name)}, {expr});')
    return "\n        ".join(lines)


def _value_template_to_java_expr(val, runtime_expr, placeholder) -> str:
    """把含 placeholder 的值（如 'test-user-{uuid}'）转成 Java 拼接表达式。"""
    if not isinstance(val, str) or placeholder not in val:
        if isinstance(val, str) and '{' in val:
            return expand_runtime_placeholders(val)
        return java_string_literal(val)
    parts = []
    remaining = val
    while placeholder in remaining:
        prefix, _, remaining = remaining.partition(placeholder)
        if prefix:
            parts.append(java_string_literal(prefix))
        parts.append(runtime_expr)
    if remaining:
        parts.append(java_string_literal(remaining))
    return ' + '.join(parts)


SAFE_CLEANUP_PREFIXES = ("DELETE", "UPDATE")


def check_cleanup_sql(sql) -> tuple[bool, str]:
    """DB 清理安全红线（与 engine/db_helper.py 保持一致）。

    只允许 DELETE/UPDATE，且必须带 WHERE；其余一律拒绝。
    """
    normalized = " ".join(str(sql or "").strip().split()).upper()
    if not normalized:
        return False, "空 SQL"
    if not normalized.startswith(SAFE_CLEANUP_PREFIXES):
        return False, "只允许 DELETE/UPDATE"
    if not re.search(r"\bWHERE\b", normalized):
        return False, "缺少 WHERE 条件（禁止全表删除/更新）"
    return True, ""


def translate_db_cleanup(sql_list: list) -> str:
    if not sql_list:
        return "new String[]{}"
    exprs = []
    rejected = []
    for s in sql_list:
        ok, reason = check_cleanup_sql(s)
        if not ok:
            rejected.append((s, reason))
            print(f"  [SAFETY] 拒绝生成清理语句: {s}  ({reason})", file=sys.stderr)
            continue
        if _contains_var_ref(s):
            exprs.append(f'resolveVars({java_string_literal(s)})')
        else:
            exprs.append(java_string_literal(s))
    if not exprs:
        if rejected:
            return "/* [SAFETY] all cleanup statements rejected (no WHERE) */ new String[]{}"
        return "new String[]{}"
    items = ",\n                ".join(exprs)
    header = ""
    if rejected:
        notes = " ".join(
            f"/* [SAFETY SKIPPED] {str(s).replace('*/', '* /')} ({reason}) */"
            for s, reason in rejected
        )
        header = f"{notes}\n            "
    return f"{header}new String[]{{\n                {items}\n            }}"


def translate_body_setup(request: dict, layout: str = 'flat') -> str:
    body = request.get('body')
    if body is None:
        return ""
    lines = []
    _gen_map_init(body, '__body', lines, indent_base=4)
    if layout == 'layered':
        # 分层布局：只构造 __body，由接口层统一设置 content-type / body
        return "\n".join(lines)
    lines.append('    RequestSpecification specWithBody = spec.contentType("application/json")')
    lines.append('            .body(__body);')
    lines.append('    spec = specWithBody;')
    return "\n".join(lines)


def _gen_map_init(obj, var_name: str, out_lines: list, indent_base: int = 4) -> None:
    """把 Python dict/list 转成 Java Map/List 初始化语句。"""
    indent = " " * indent_base
    if isinstance(obj, dict):
        out_lines.append(f'{indent}Map<String, Object> {var_name} = new LinkedHashMap<>();')
        for k, v in obj.items():
            java_k = java_string_literal(str(k))
            if isinstance(v, dict):
                sub = f'{var_name}_{k}'
                sub = re.sub(r'[^a-zA-Z0-9_]', '_', sub)
                _gen_map_init(v, sub, out_lines, indent_base)
                out_lines.append(f'{indent}{var_name}.put({java_k}, {sub});')
            elif isinstance(v, list):
                sub = f'{var_name}_{k}'
                sub = re.sub(r'[^a-zA-Z0-9_]', '_', sub)
                _gen_list_init(v, sub, out_lines, indent_base)
                out_lines.append(f'{indent}{var_name}.put({java_k}, {sub});')
            else:
                out_lines.append(f'{indent}{var_name}.put({java_k}, {_py_val_to_java_expr(v)});')
    elif isinstance(obj, list):
        _gen_list_init(obj, var_name, out_lines, indent_base)
    else:
        out_lines.append(f'{indent}Object {var_name} = {_py_val_to_java_expr(obj)};')


def _gen_list_init(lst: list, var_name: str, out_lines: list, indent_base: int = 4) -> None:
    indent = " " * indent_base
    out_lines.append(f'{indent}List<Object> {var_name} = new ArrayList<>();')
    for item in lst:
        if isinstance(item, dict):
            sub = f'{var_name}_item'
            _gen_map_init(item, sub, out_lines, indent_base)
            out_lines.append(f'{indent}{var_name}.add({sub});')
        elif isinstance(item, list):
            sub = f'{var_name}_item'
            _gen_list_init(item, sub, out_lines, indent_base)
            out_lines.append(f'{indent}{var_name}.add({sub});')
        else:
            out_lines.append(f'{indent}{var_name}.add({_py_val_to_java_expr(item)});')


def _py_val_to_java_expr(v) -> str:
    """把 Python 值（str/int/float/bool/None）转成 Java 表达式。"""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        if _contains_var_ref(v):
            return f'resolveVars({java_string_literal(v)})'
        if '{uuid}' in v or '{timestamp}' in v or '{faker.' in v:
            return _expand_str_to_java_concat(v)
        return java_string_literal(v)
    return java_string_literal(str(v))


def _expand_str_to_java_concat(s: str) -> str:
    """把含 {uuid}/{timestamp}/{faker.xxx} 的字符串转成 Java + 拼接表达式。"""
    parts = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == '{':
            end = s.find('}', i)
            if end == -1:
                parts.append(java_string_literal(s[i:]))
                break
            placeholder = s[i:end + 1]
            runtime_expr = {
                '{uuid}': 'UUID.randomUUID().toString()',
                '{timestamp}': 'String.valueOf(System.currentTimeMillis())',
            }.get(placeholder)
            if runtime_expr is None and placeholder.startswith('{faker.'):
                faker_call = placeholder[7:-1]
                runtime_expr = f'faker.{faker_call}'
            if runtime_expr is not None:
                parts.append(runtime_expr)
            else:
                parts.append(java_string_literal(placeholder))
            i = end + 1
        else:
            j = i
            while j < n and s[j] != '{':
                j += 1
            parts.append(java_string_literal(s[i:j]))
            i = j
    return ' + '.join(parts)


def translate_query_setup(request: dict, layout: str = 'flat') -> str:
    query = request.get('query') or {}
    if not query:
        return ""
    if layout == 'layered':
        # 分层布局：构造 __query map，由接口层统一 queryParams
        lines = ['    Map<String, Object> __query = new LinkedHashMap<>();']
        for k, v in query.items():
            lines.append(f'    __query.put({java_string_literal(k)}, {_py_val_to_java_expr(v)});')
        return "\n".join(lines)
    parts = [f'.queryParam({java_string_literal(k)}, {_py_val_to_java_expr(v)})' for k, v in query.items()]
    return f'spec = spec{"".join(parts)};'


def translate_header_setup(request: dict, layout: str = 'flat') -> str:
    headers = request.get('headers') or {}
    if not headers:
        return ""
    if layout == 'layered':
        # 分层布局：合并进 authHeaders（content-type 由接口层按 body 决定）
        lines = [
            f'    authHeaders.put({java_string_literal(k)}, {_py_val_to_java_expr(v)});'
            for k, v in headers.items()
            if k.lower() != 'content-type'
        ]
        return "\n".join(lines)
    lines = [
        f'spec.header({java_string_literal(k)}, {_py_val_to_java_expr(v)});'
        for k, v in headers.items()
        if k.lower() != 'content-type'
    ]
    if not lines:
        return ""
    return "    " + "\n    ".join(lines)


def translate_retry(retry) -> tuple:
    if not retry:
        return "", ""
    max_attempts = int(retry.get('max_attempts', 3))
    interval_ms = int(retry.get('interval_ms', 1000))
    on_error_only = bool(retry.get('on_error_only', True))

    if on_error_only:
        start = (
            f"    // retry: on_error_only, max {max_attempts} times\n"
            f"    Response resp = null;\n"
            f"    Exception lastError = null;\n"
            f"    for (int __attempt = 1; __attempt <= {max_attempts}; __attempt++) {{\n"
        )
        end = (
            f"        try {{ if (__attempt < {max_attempts}) Thread.sleep({interval_ms}); }} catch (InterruptedException __ie) {{ Thread.currentThread().interrupt(); break; }}\n"
            f"    }}\n"
            f"    if (resp == null && lastError != null) throw new RuntimeException(\"retry exhausted\", lastError);\n"
        )
    else:
        start = (
            f"    // retry poll_until (max {max_attempts} times, {interval_ms}ms interval)\n"
            f"    Response resp = null;\n"
            f"    for (int __attempt = 1; __attempt <= {max_attempts}; __attempt++) {{\n"
        )
        end = (
            f"        if (__attempt < {max_attempts}) {{\n"
            f"            try {{ Thread.sleep({interval_ms}); }} catch (InterruptedException __ie) {{ Thread.currentThread().interrupt(); break; }}\n"
            f"        }}\n"
            f"    }}\n"
        )
    return start, end


def translate_status_assertion(expected) -> str:
    if expected is None or expected == "":
        return ""
    # 负向/混合场景：status_code 可能是 {"operator": "in", "expected": [...]}
    if isinstance(expected, dict):
        op = str(expected.get("operator") or "eq").lower()
        exp = expected.get("expected")
        if op == "in" and isinstance(exp, (list, tuple, set)):
            codes = [int(c) for c in exp if not isinstance(c, bool)]
            if not codes:
                return ""
            arr = ", ".join(str(c) for c in codes)
            return (
                f'// status assertion: expect in [{arr}]\n'
                f'    soft.assertTrue(Arrays.asList({arr}).contains(resp.getStatusCode()),'
                f' "HTTP status " + resp.getStatusCode() + " not in [{arr}]");'
            )
        if op not in ("eq", "") or exp is None:
            return f'// unsupported status_code operator: {op}'
        expected = exp
    code = int(expected)
    neg = code < 0
    abs_code = abs(code)
    if neg:
        return (
            f'// negative scenario: expected_status = {code}\n'
            f'    soft.assertTrue(resp.getStatusCode() == {abs_code} || resp.getStatusCode() >= 400,'
            f' "Expected error status matching {abs_code}, got " + resp.getStatusCode());'
        )
    return f'soft.assertEquals(resp.getStatusCode(), {code}, "HTTP status mismatch");'


def translate_jsonpath_assertions(jp_list) -> str:
    """P0-4 修复: 补全所有 Python engine 支持的 JSONPath 操作符，
    未支持操作符生成期抛出 ValueError（禁止静默注释降级）。

    Python engine 支持: exists, not_exists, eq, ne, in, gt, ge, lt, le,
                       contains, regex, type
    """
    if not jp_list:
        return ""
    lines = []
    for item in jp_list:
        path = item.get('path', '')
        op = item.get('operator', 'exists')
        expected = item.get('expected')
        msg = item.get('message', f'jsonpath {path} {op}')
        jp = java_string_literal(path)
        msg_lit = java_string_literal(msg)

        if op == 'exists':
            lines.append(f'soft.assertNotNull(resp.path({jp}), {msg_lit});')
        elif op == 'not_exists':
            lines.append(f'soft.assertNull(resp.path({jp}), {msg_lit});')
        elif op == 'eq':
            exp = _expected_java_expr(expected) if expected is not None else "null"
            lines.append(f'soft.assertEquals(String.valueOf(resp.path({jp})), {exp}, {msg_lit});')
        elif op == 'ne':
            exp = _expected_java_expr(expected) if expected is not None else "null"
            lines.append(f'soft.assertNotEquals(String.valueOf(resp.path({jp})), {exp}, {msg_lit});')
        elif op in ('gt', '>'):
            lines.append(f'soft.assertTrue(((Number) resp.path({jp})).doubleValue() > {float(expected)}, {msg_lit});')
        elif op == 'ge':
            lines.append(f'soft.assertTrue(((Number) resp.path({jp})).doubleValue() >= {float(expected)}, {msg_lit});')
        elif op in ('lt', '<'):
            lines.append(f'soft.assertTrue(((Number) resp.path({jp})).doubleValue() < {float(expected)}, {msg_lit});')
        elif op == 'le':
            lines.append(f'soft.assertTrue(((Number) resp.path({jp})).doubleValue() <= {float(expected)}, {msg_lit});')
        # P0-4: 对齐 Python engine 的 len_* / count_eq（列表长度断言）
        elif op in ('len_eq', 'count_eq'):
            lines.append(
                f'soft.assertEquals(((java.util.List) resp.path({jp})).size(), '
                f'{int(expected)}, {msg_lit});')
        elif op == 'len_gt':
            lines.append(
                f'soft.assertTrue(((java.util.List) resp.path({jp})).size() > '
                f'{int(expected)}, {msg_lit});')
        elif op == 'len_ge':
            lines.append(
                f'soft.assertTrue(((java.util.List) resp.path({jp})).size() >= '
                f'{int(expected)}, {msg_lit});')
        elif op == 'len_lt':
            lines.append(
                f'soft.assertTrue(((java.util.List) resp.path({jp})).size() < '
                f'{int(expected)}, {msg_lit});')
        elif op == 'len_le':
            lines.append(
                f'soft.assertTrue(((java.util.List) resp.path({jp})).size() <= '
                f'{int(expected)}, {msg_lit});')
        elif op == 'contains':
            exp = _expected_java_expr(expected)
            lines.append(f'soft.assertTrue(String.valueOf(resp.path({jp})).contains({exp}), {msg_lit});')
        # P0-4: regex 操作符（Python）→ Java 用 String.matches（支持正则），等价于 matches 操作符
        elif op in ('regex', 'matches'):
            exp = _expected_java_expr(expected)
            lines.append(f'soft.assertTrue(String.valueOf(resp.path({jp})).matches({exp}), {msg_lit});')
        elif op == 'in':
            # Python: actual in [expected...] → Java: Arrays.asList(exp...).contains(actual)
            _items = expected if isinstance(expected, list) else []
            if _items:
                _exp_items = ", ".join(_expected_java_expr(x) for x in _items)
                lines.append(
                    f'soft.assertTrue(java.util.Arrays.asList({_exp_items}).contains(String.valueOf(resp.path({jp}))), {msg_lit});')
            else:
                lines.append(f'// "in" operator requires list expected, got empty for {path}')
        elif op == 'type':
            # Python type 映射 → Java instanceof / getClass checks
            type_map = {
                "string": "instanceof String",
                "integer": "instanceof Number && ((Number) resp.path({jp})).toString().matches(\"-?\\\\d+\")",
                "number": "instanceof Number",
                "boolean": "instanceof Boolean",
                "array": "instanceof java.util.List || resp.path({jp}) instanceof Object[]",
                "object": "instanceof java.util.Map",
                "null": "== null",
            }
            _jt = type_map.get(str(expected).lower(), None)
            if _jt:
                _jt_fmt = _jt.format(jp=jp)
                lines.append(f'soft.assertTrue(resp.path({jp}) {_jt_fmt}, {msg_lit});')
            else:
                lines.append(f'// unsupported type "{expected}" for jsonpath {path}')
        else:
            # P0-4: 禁止静默注释降级，生成期抛出异常暴露不支持操作符
            raise ValueError(
                f"jsonpath operator '{op}' is not supported by Java codegen "
                f"(path={path}). Supported: exists, not_exists, eq, ne, in, "
                f"gt, ge, lt, le, len_eq, len_gt, len_ge, len_lt, len_le, "
                f"count_eq, contains, regex, type")
    return "\n    ".join(lines)


def _expected_java_expr(expected) -> str:
    """把 expected 值转成 Java 表达式，处理 ${var} 引用。"""
    if expected is None:
        return "null"
    s = str(expected)
    if _contains_var_ref(s):
        return f'resolveVars({java_string_literal(s)})'
    return java_string_literal(s)


def translate_header_assertions(h_list) -> str:
    if not h_list:
        return ""
    lines = []
    for h in h_list:
        name = h.get('name', '')
        op = h.get('operator', 'eq')
        expected = h.get('expected', '')
        msg = h.get('message', f'Header {name} {op}')
        n = java_string_literal(name)
        if op == 'exists':
            lines.append(f'soft.assertNotNull(resp.getHeader({n}), {java_string_literal(msg)});')
        elif op == 'eq':
            lines.append(f'soft.assertEquals(resp.getHeader({n}), {java_string_literal(expected)}, {java_string_literal(msg)});')
        elif op == 'contains':
            lines.append(f'soft.assertTrue(resp.getHeader({n}) != null && resp.getHeader({n}).contains({java_string_literal(expected)}), {java_string_literal(msg)});')
    return "\n    ".join(lines)


def translate_schema_assertion(schema) -> str:
    """P0-4 修复: 生成可编译的 RestAssured JsonSchemaValidator 断言。

    - assertions.schema 的常见形态是 inline JSON Schema 对象：直接内联为字面量，
      避免依赖未拷贝到 classpath 的 schema 文件（Python engine 也是按 inline 校验）；
    - 仅当显式提供 path/字符串时才走 classpath 资源；
    - 校验失败通过 soft.fail 记账，不吞掉断言。
    """
    if not schema:
        return ""
    if isinstance(schema, dict):
        ref = schema.get('path', '')
        if 'path' in schema and not ref:
            return ""
        if ref:
            matcher = ('io.restassured.module.jsv.JsonSchemaValidator'
                       f'.matchesJsonSchemaInClasspath({java_string_literal(ref)})')
        else:
            schema_literal = java_string_literal(_json.dumps(schema, ensure_ascii=False))
            matcher = ('io.restassured.module.jsv.JsonSchemaValidator'
                       f'.matchesJsonSchema({schema_literal})')
    else:
        matcher = ('io.restassured.module.jsv.JsonSchemaValidator'
                   f'.matchesJsonSchemaInClasspath({java_string_literal(str(schema))})')
    return (
        f'// schema validation via RestAssured JsonSchemaValidator\n'
        f'try {{\n'
        f'    resp.then().body({matcher});\n'
        f'}} catch (AssertionError __schemaErr) {{\n'
        f'    soft.fail("Schema validation failed: " + __schemaErr.getMessage());\n'
        f'}}'
    )


def translate_extract_vars(extract_list) -> str:
    """P0-4 修复: 原实现 extract 失败仅打 WARN，与 Python engine 的"required extract 失败→步骤失败"语义不一致。
    现按 extract.required 区分处理: required=True（默认）时 extract 失败触发 soft assertion 失败，
    required=False 时降级为 WARN（非必需变量）。"""
    if not extract_list:
        return ""
    blocks = []
    for e in extract_list:
        name = java_string_literal(e.get('name', 'var'))
        required = bool(e.get('required', True))  # 默认 required=True，与 Python engine 一致
        transform = e.get('transform', 'identity')
        convert = ''
        if transform == "toString":
            convert = '__v = String.valueOf(__v);'
        elif '{value}' in transform:
            prefix, suffix = transform.split('{value}', 1)
            convert = (f'__v = {java_string_literal(prefix)} + __v + '
                       f'{java_string_literal(suffix)};')

        # P0-4: required extract 失败应触发 assertion 失败（让步骤失败），
        # 非 required 的保留原降级行为
        _fail_on_extract = (
            f'if (__v == null) {{ soft.fail("Required extract failed: {e.get("name", "var")} is null"); }}'
            if required else
            f'if (__v == null) {{ System.err.println("[WARN] Optional extract {e.get("name", "var")} is null"); }}'
        )
        _catch_body = (
            f'soft.fail("Required extract failed: {e.get("name", "var")}: " + __ex.getMessage());'
            if required else
            f'System.err.println("[WARN] Extract {e.get("name", "var")} failed: " + __ex.getMessage());'
        )

        if e.get('header'):
            header = java_string_literal(e.get('header'))
            blocks.append(
                f'try {{\n'
                f'            Object __v = resp.getHeader({header});\n'
                f'            {_fail_on_extract}\n'
                f'            {convert}\n'
                f'            vars.put({name}, __v);\n'
                f'        }} catch (Exception __ex) {{ {_catch_body} }}'
            )
            continue

        jp = java_string_literal(e.get('jsonpath', '$'))
        blocks.append(
            f'try {{\n'
            f'            Object __v = JsonPath.from(resp.asString()).get({jp});\n'
            f'            {_fail_on_extract}\n'
            f'            {convert}\n'
            f'            vars.put({name}, __v);\n'
            f'        }} catch (Exception __ex) {{ {_catch_body} }}'
        )
    return "    " + "\n    ".join(blocks)


def translate_db_asserts(db_list) -> str:
    if not db_list:
        return ""
    lines = [
        'try (Connection __conn = DbHelper.getConnection()) {',
        '    if (__conn != null) {',
    ]
    for dba in db_list:
        table = dba.get('table', '')
        column = dba.get('column', '')
        op = dba.get('operator', 'exists')
        expect = dba.get('expect')
        desc = dba.get('description', f'{table}.{column} {op}')

        if expect is not None:
            where = f"{column} = ?"
            if _contains_var_ref(expect):
                param_expr = f'resolveVars({java_string_literal(str(expect))})'
            else:
                param_expr = java_string_literal(str(expect))
            params = f'new Object[]{{ {param_expr} }}'
        else:
            where = '1=1'
            params = 'null'

        t = java_string_literal(table)
        c = java_string_literal(column)
        w = java_string_literal(where)

        if op == 'exists':
            lines.append(f'DbHelper.recordExists(__conn, {t}, {w}, {params});  // {desc}')
        elif op == 'not_exists':
            lines.append(f'DbHelper.recordNotExists(__conn, {t}, {w}, {params});  // {desc}')
        elif op == 'eq':
            lines.append(f'DbHelper.fieldEq(__conn, {t}, {c}, {w}, {params}, {java_string_literal(str(expect))});  // {desc}')
        elif op in ('count', 'count_eq'):
            lines.append(f'DbHelper.countEq(__conn, {t}, {w}, {params}, {int(expect) if expect else 0});  // {desc}')
        elif op in ('count_gt', 'gt'):
            lines.append(f'DbHelper.countGt(__conn, {t}, {w}, {params}, {int(expect) if expect else 0});  // {desc}')
        else:
            lines.append(f'// DB operator {op} not supported: {desc}')
    lines += ['    }', '} catch (Exception __e) { soft.fail("DB assert failed: " + __e.getMessage()); }']
    return "\n    ".join(lines)


def _build_switch(method: str, indent: str = "    ") -> str:
    return (
        f'{indent}switch ("{method}".toUpperCase()) {{\n'
        f'{indent}    case "GET":    resp = spec.get(url);    break;\n'
        f'{indent}    case "POST":   resp = spec.post(url);   break;\n'
        f'{indent}    case "PUT":    resp = spec.put(url);    break;\n'
        f'{indent}    case "PATCH":  resp = spec.patch(url);  break;\n'
        f'{indent}    case "DELETE": resp = spec.delete(url); break;\n'
        f'{indent}    default: throw new IllegalArgumentException("Unsupported method: {method}");\n'
        f'{indent}}}'
    )


def _path_arg_exprs(step_path: str, placeholders: list) -> list:
    """把 step.path 里的实际值对齐到接口方法的路径参数。

    - step.path 含 ${...}：按出现顺序与 canonical 占位符对齐（ctx 值可能含 `/`，不能按 `/` 切）
    - 否则按 `/` 分段对齐，数字段作为字符串字面量传入
    """
    if not placeholders:
        return []
    runtime_vars = RUNTIME_VAR_RE.findall(step_path or '')
    if runtime_vars:
        exprs = [f'resolveVars({java_string_literal(v)})' for v in runtime_vars]
    else:
        segs = [s for s in str(step_path or '').strip('/').split('/') if s]
        exprs = []
        for seg in segs:
            if PATH_PLACEHOLDER_RE.fullmatch(seg) or re.fullmatch(r'-?\d+', seg):
                exprs.append(java_string_literal(seg))
    # 数量对齐：多截少补（缺失参数传空串，避免编译失败）
    if len(exprs) < len(placeholders):
        exprs += ['""'] * (len(placeholders) - len(exprs))
    return exprs[:len(placeholders)]


def _build_api_call(step: dict, api_index: dict) -> str:
    """分层布局：生成接口层调用表达式（不含 `Response resp =` 前缀）。"""
    api_id = step.get('_api_id') or ''
    step_method = (step.get('method') or 'GET').upper()
    step_path = step.get('path') or ''
    auth_ref = step.get('auth_ref', '') or ''

    ep = None
    if api_id:
        api_method, api_path = split_api_id(api_id)
        if api_method and api_path and api_method == step_method:
            ep = api_index.get((api_method, normalize_path(api_path)))

    if ep is not None:
        args = ['baseUrl', 'authHeaders', '__query', '__body']
        args += _path_arg_exprs(step_path, ep.get('placeholders') or [])
        return f"{ep['module_class']}.{ep['method_name']}({', '.join(args)})"

    # 未命中索引（N8 方法覆盖 / 无 _api_id）：走通用发送器
    return (
        f'Api.send(baseUrl, {java_string_literal(step_method)}, '
        f'resolveVars({java_string_literal(step_path)}), authHeaders, __query, __body)'
    )


def _build_request_prepare(step: dict, request: dict, api_index: dict) -> str:
    """分层布局的请求准备段：authHeaders / __query / __body 三个局部变量。"""
    auth_ref = step.get('auth_ref', '') or ''
    lines = [f'    Map<String, String> authHeaders = buildAuthHeaders({java_string_literal(auth_ref)});']
    query_setup = translate_query_setup(request, layout='layered')
    if query_setup:
        lines.append(query_setup)
    else:
        lines.append('    Map<String, Object> __query = null;')
    body_setup = translate_body_setup(request, layout='layered')
    if body_setup:
        lines.append(body_setup)
    else:
        lines.append('    Map<String, Object> __body = null;')
    header_setup = translate_header_setup(request, layout='layered')
    if header_setup:
        lines.append(header_setup)
    return "\n".join(lines)


def _prep_method_names(scenario: dict | None) -> list[str]:
    """按 _render_phase 的命名规则推导 prep 方法名，用于生成 reseed_data 重放钩子。"""
    prep_steps = ((scenario or {}).get('prep') or {}).get('steps') or []
    names: list[str] = []
    for i, step in enumerate(prep_steps, start=1):
        base = f"test_prep_{to_snake_case(step.get('name', str(i)))}"
        name = base
        while name in names:
            name += "_x"
        names.append(name)
    return names


def translate_self_heal(step: dict, scenario: dict = None) -> str:
    """阶段3: 把 step/scenario 的 self_heal 块翻译为 Java 配置字面量。

    scenario 级默认 + step 级覆盖，与 Python 执行器同口径。
    - upstream_url 为空时 Java 侧回退到 -Dapi.base.url 做真实探测；
    - reseed_data 生成 prep 重放 lambda（直接调用生成的 test_prep_* 方法），
      没有 prep 时传 null，Java 侧会明确报 unsupported 而不是假装成功。
    """
    scenario_sh = (scenario or {}).get('self_heal') or {}
    step_sh = step.get('self_heal') or {}
    sh = {**scenario_sh, **step_sh}
    if not sh:
        return "null"

    max_retries = int(sh.get('max_retries', 2))
    retry_interval_ms = int(sh.get('retry_interval_ms', 500))
    backoff_factor = float(sh.get('backoff_factor', 2.0))
    retry_codes = sh.get('retry_status_codes') or [408, 409, 429, 500, 502, 503, 504]
    retry_on_assertion = bool(sh.get('retry_on_assertion', False))
    actions = sh.get('on_failure_actions') or ['refresh_auth', 'wait_for_upstream']
    upstream_url = sh.get('upstream_url') or ''
    upstream_timeout_ms = int(sh.get('upstream_timeout_ms', 5000))
    upstream_interval_ms = int(sh.get('upstream_interval_ms', 200))

    codes_literal = "new LinkedHashSet<>(Arrays.asList(" + ", ".join(str(int(c)) for c in retry_codes) + "))"
    actions_literal = "Arrays.asList(" + ", ".join(java_string_literal(a) for a in actions) + ")"
    sid = (scenario or {}).get('scenario_id', '')
    auth_ref = step.get('auth_ref', '') or ''

    prep_names = _prep_method_names(scenario)
    if prep_names:
        calls = "; ".join(f"{n}()" for n in prep_names)
        reseed_literal = (
            "() -> { try { " + calls + "; } "
            "catch (Throwable __e) { throw new RuntimeException(__e); } }")
    else:
        reseed_literal = "null"

    return (
        f"new SelfHealHelper.SelfHealConfig({max_retries}, {retry_interval_ms}L, {backoff_factor}, "
        f"{codes_literal}, {str(retry_on_assertion).lower()}, {actions_literal}, "
        f"{java_string_literal(sid)}, {java_string_literal(auth_ref)}, "
        f"{java_string_literal(upstream_url)}, {upstream_timeout_ms}L, {upstream_interval_ms}L, "
        f"{reseed_literal})"
    )


def translate_step(step: dict, step_idx: int, priority: str,
                   depends_on_methods: str = "{}", method_prefix: str = "",
                   extra_attrs: str = "", scenario: dict = None,
                   method_suffix: str = None, api_index: dict = None,
                   layout: str = 'flat') -> dict:
    ctx = {}
    ctx['step_index'] = step_idx
    ctx['priority'] = priority
    ctx['depends_on_methods'] = depends_on_methods
    ctx['method_prefix'] = method_prefix
    ctx['test_extra_attrs'] = extra_attrs

    step_name = step.get('name', f'step_{step_idx}')
    ctx['step_name'] = step_name
    # 去重后的方法名后缀：调用方传入去重后的 snake_case，否则回退到默认
    ctx['step_name_snake_case'] = method_suffix if method_suffix is not None else to_snake_case(step_name)
    ctx['method'] = (step.get('method') or 'GET').upper()
    ctx['path'] = step.get('path', '')

    prev_group = f'"{priority}"'
    ctx['depends_on_java_groups'] = prev_group

    ctx['request_path_java'] = step.get('path', '')
    ctx['auth_ref_java'] = step.get('auth_ref', '') or ''

    request = step.get('request', {}) or {}
    if layout == 'layered':
        ctx['request_prepare_java'] = _build_request_prepare(step, request, api_index or {})
    else:
        ctx['request_prepare_java'] = "\n".join(filter(None, [
            f'    String url = resolveVars({java_string_literal(step.get("path", ""))});',
            f'    Map<String, String> authHeaders = buildAuthHeaders({java_string_literal(step.get("auth_ref", "") or "")});',
            '    RequestSpecification spec = given().baseUri(baseUrl).headers(authHeaders);',
            translate_body_setup(request),
            translate_query_setup(request),
            translate_header_setup(request),
        ]))

    method_str = ctx['method']
    has_retry = bool(step.get('retry'))
    retry_conf = step.get('retry') or {}
    max_attempts = int(retry_conf.get('max_attempts', 1)) if has_retry else 1
    interval_ms = int(retry_conf.get('interval_ms', 1000)) if has_retry else 0
    on_error_only = bool(retry_conf.get('on_error_only', True)) if has_retry else True

    if layout == 'layered':
        call_expr = _build_api_call(step, api_index or {})
        if has_retry:
            # P0-4 修复: 原实现 break 紧跟请求执行，请求无异常就退出循环，
            # 与 Python engine 语义不一致。现按 on_error_only/poll_until 区分：
            #   on_error_only=True: 仅状态码 < 500 或已到最大次数时 break
            #   on_error_only=False (poll_until): 仅 poll 断言通过或已到最大次数时 break
            _poll_until_cfg = retry_conf.get('poll_until') if has_retry else None
            if on_error_only:
                # on_error_only 模式: 5xx 时继续重试，非 5xx 才 break
                _after_call_check = (
                    f'        if (resp.getStatusCode() < 500 || __attempt == {max_attempts}) {{ break; }}\n'
                    f'        // 5xx: retryable, continue loop\n'
                )
            else:
                # poll_until 模式: 需要看 poll 断言配置
                if _poll_until_cfg:
                    _poll_assertion = _poll_until_cfg.get('assertion', {})
                    _pa_path = java_string_literal(_poll_assertion.get('path', ''))
                    _pa_op = _poll_assertion.get('operator', 'exists')
                    _pa_exp = _expected_java_expr(_poll_assertion.get('expected')) if _poll_assertion.get('expected') is not None else 'null'
                    if _pa_op == 'exists':
                        _poll_check = f'resp.path({_pa_path}) != null'
                    elif _pa_op == 'eq':
                        _poll_check = f'String.valueOf(resp.path({_pa_path})).equals({_pa_exp})'
                    elif _pa_op in ('gt', '>'):
                        _poll_check = f'((Number) resp.path({_pa_path})).doubleValue() > {float(_poll_assertion.get("expected", 0))}'
                    else:
                        _poll_check = f'resp.path({_pa_path}) != null'
                    _after_call_check = (
                        f'        // poll_until: 检查断言，通过则 break\n'
                        f'        boolean __pollOk = false;\n'
                        f'        try {{ __pollOk = {_poll_check}; }} catch (Exception __pEx) {{ __pollOk = false; }}\n'
                        f'        if (__pollOk || __attempt == {max_attempts}) {{ break; }}\n'
                    )
                else:
                    # poll_until 无 assertion 配置: 默认非异常即 break
                    _after_call_check = f'        if (__attempt == {max_attempts}) {{ break; }}\n'
            request_execute = (
                f'// retry: {"on_error_only" if on_error_only else "poll_until"}, '
                f'max {max_attempts} times, {interval_ms}ms interval\n'
                f'Response resp = null;\n'
                f'Exception lastError = null;\n'
                f'for (int __attempt = 1; __attempt <= {max_attempts}; __attempt++) {{\n'
                f'    try {{\n'
                f'        resp = {call_expr};\n'
                f'{_after_call_check}'
                f'    }} catch (Exception __ex) {{\n'
                f'        lastError = __ex;\n'
                f'        if (__attempt == {max_attempts}) {{\n'
                f'            throw new RuntimeException("retry exhausted after {max_attempts} attempts", __ex);\n'
                f'        }}\n'
                f'    }}\n'
                f'    if (__attempt < {max_attempts}) {{\n'
                f'        try {{ Thread.sleep({interval_ms}); }} catch (InterruptedException __ie) {{ Thread.currentThread().interrupt(); break; }}\n'
                f'    }}\n'
                f'}}\n'
                f'if (resp == null && lastError != null) throw new RuntimeException("retry loop failed", lastError);'
            )
        else:
            request_execute = f'Response resp = {call_expr};'
    elif has_retry:
        # flat layout 路径也需同样的修复
        _poll_until_cfg = retry_conf.get('poll_until') if has_retry else None
        if on_error_only:
            _retry_decision = (
                f'        // on_error_only: 5xx 时继续重试，<500 或耗尽次数时 break\n'
                f'        if (resp == null || resp.getStatusCode() < 500 || __attempt == {max_attempts}) {{ break; }}'
            )
        elif _poll_until_cfg:
            _pa_path = java_string_literal(_poll_until_cfg.get('assertion', {}).get('path', ''))
            _retry_decision = (
                f'        // poll_until: 检查断言通过则 break\n'
                f'        boolean __pollOk = false;\n'
                f'        try {{ __pollOk = resp.path({_pa_path}) != null; }} catch (Exception __pEx) {{}}\n'
                f'        if (__pollOk || resp == null || __attempt == {max_attempts}) {{ break; }}'
            )
        else:
            _retry_decision = f'        if (resp == null || __attempt == {max_attempts}) {{ break; }}'
        header_comment = (
            f'// retry: {"on_error_only" if on_error_only else "poll_until"}, '
            f'max {max_attempts} times, {interval_ms}ms interval'
        )
        loop_header = (
            f'Response resp = null;\n'
            f'Exception lastError = null;\n'
            f'for (int __attempt = 1; __attempt <= {max_attempts}; __attempt++) {{\n'
        )
        try_block = '    try {\n'
        switch_block = _build_switch(method_str, '        ')
        break_line = _retry_decision
        catch_block = (
            f'    }} catch (Exception __ex) {{\n'
            f'        lastError = __ex;\n'
            f'        if (__attempt == {max_attempts}) {{\n'
            f'            throw new RuntimeException("retry exhausted after {max_attempts} attempts", __ex);\n'
            f'        }}\n'
            f'    }}\n'
        )
        sleep_block = (
            f'    if (__attempt < {max_attempts}) {{\n'
            f'        try {{ Thread.sleep({interval_ms}); }} catch (InterruptedException __ie) {{ Thread.currentThread().interrupt(); break; }}\n'
            f'    }}\n'
        )
        tail = (
            f'}}\n'
            f'if (resp == null && lastError != null) throw new RuntimeException("retry loop failed", lastError);'
        )
        request_execute = (
            f'{header_comment}\n'
            f'{loop_header}'
            f'{try_block}'
            f'{switch_block}\n'
            f'{break_line}\n'
            f'{catch_block}'
            f'{sleep_block}'
            f'{tail}'
        )
    else:
        request_execute = (
            f'Response resp;\n'
            f'{_build_switch(method_str)}'
        )
    ctx['request_execute_java'] = request_execute

    # P1-8: producer step 缓存响应体，供后续 ${ctx:PRODUCER:FIELD} 解析
    api_id = step.get('_api_id') or ''
    if step.get('produces_context') and api_id:
        ctx['context_store_java'] = (
            f'try {{ ctxResponses.put({java_string_literal(api_id)}, resp.asString()); }} '
            f'catch (Exception __ctxEx) {{ /* context 存储失败不阻塞 */ }}'
        )
    else:
        ctx['context_store_java'] = ''

    assertions = step.get('assertions', {}) or {}
    negative_status = step.get('expected_status')
    status_code = negative_status if negative_status is not None else assertions.get('status_code')
    ctx['status_assertion_java'] = translate_status_assertion(status_code)
    ctx['jsonpath_assertions_java'] = translate_jsonpath_assertions(assertions.get('jsonpath'))
    # P0-4 修复: schema 和 Python engine 均用 "header"（单数），codegen 此前错误读取 "headers"（复数）
    ctx['header_assertions_java'] = translate_header_assertions(
        assertions.get('header') or assertions.get('headers'))
    ctx['schema_assertion_java'] = translate_schema_assertion(assertions.get('schema'))
    ctx['extract_vars_java'] = translate_extract_vars(step.get('extract'))
    ctx['db_asserts_java'] = translate_db_asserts(step.get('db_asserts'))
    # 阶段3: 自愈配置（step 级覆盖 scenario 级默认；未声明为 null）
    self_heal_cfg = translate_self_heal(step, scenario)
    ctx['self_heal_config_java'] = self_heal_cfg
    if self_heal_cfg != "null":
        # 包装开启：soft 声明移入 lambda 内，重试时每次全新 SoftAssert（避免失败累积）。
        # 断言失败转为可捕获异常，由 SelfHealHelper 决定是否重试。
        ctx['soft_assert_decl_java'] = ""  # 由 wrap_open 在 lambda 内声明
        ctx['self_heal_wrap_open_java'] = (
            "SelfHealHelper.runWithSelfHeal(() -> {\n"
            "    SoftAssert soft = new SoftAssert();\n"
            "    try {\n"
        )
        ctx['self_heal_wrap_close_java'] = (
            "    } catch (AssertionError __sh) {\n"
            "        throw new SelfHealHelper.SelfHealAssertionError(__sh.getMessage());\n"
            "    }\n"
            "}, " + self_heal_cfg + ");\n"
        )
        # 可恢复状态码 gate：命中 retry_status_codes 时以可捕获异常抛出，触发自愈重试
        sh = step.get('self_heal') or ((scenario or {}).get('self_heal') or {})
        retry_codes = sh.get('retry_status_codes') or [408, 409, 429, 500, 502, 503, 504]
        codes_lit = "new LinkedHashSet<>(Arrays.asList(" + ", ".join(str(int(c)) for c in retry_codes) + "))"
        ctx['self_heal_status_gate_java'] = (
            "if (SelfHealHelper.isRetryableStatus(resp.getStatusCode(), " + codes_lit + ")) {\n"
            "    throw new SelfHealHelper.HttpStatusCodeException(resp.getStatusCode(), "
            "\"retryable status \" + resp.getStatusCode());\n"
            "}\n"
        )
    else:
        ctx['soft_assert_decl_java'] = "    SoftAssert soft = new SoftAssert();"
        ctx['self_heal_wrap_open_java'] = ""
        ctx['self_heal_wrap_close_java'] = ""
        ctx['self_heal_status_gate_java'] = ""

    return ctx


def translate_auth_setup(scenario: dict) -> str:
    """P1-1/P1-2: 生成 @BeforeClass 自动登录代码（env 凭证优先于自动生成账号）。"""
    steps = scenario.get('steps') or []
    roles = scenario.get('roles') or []
    auth_refs = [s.get('auth_ref') for s in steps if s.get('auth_ref')]
    if not auth_refs or not roles:
        return ""
    auth = (roles[0].get('auth') or {})
    if auth.get('strategy') != 'auto_login':
        return ""
    token_var = auth_refs[0]
    credentials = auth.get('credentials') or {}
    username = credentials.get('username') or '${test_username}'
    password = credentials.get('password') or '${test_password}'
    login_path = auth.get('login_path') or '/api/auth/login'
    register_path = auth.get('register_path') or ''
    token_jsonpath = (auth.get('token_extract') or {}).get('jsonpath') or '$.data.token'
    token_header = auth.get('token_header') or 'Authorization'
    # B11：与 engine（AuthHandler 默认 "Bearer "）统一默认前缀，
    # 避免同一 YAML 在两个模式下生成不同的鉴权头。
    token_prefix = auth.get('token_prefix', 'Bearer ')
    return (
        'AuthHelper.HEADER_NAME = ' + java_string_literal(str(token_header)) + ';\n'
        '        AuthHelper.HEADER_PREFIX = ' + java_string_literal(str(token_prefix)) + ';\n'
        '        AuthHelper.loginEndpoint = ' + java_string_literal(str(login_path)) + ';\n'
        '        AuthHelper.registerEndpoint = ' + java_string_literal(str(register_path)) + ';\n'
        '        AuthHelper.tokenInResponse = ' + java_string_literal(str(token_jsonpath)) + ';\n'
        '        try {\n'
        '            String __authUser = System.getenv().getOrDefault('
        '"API_TEST_USERNAME", resolveVars(' + java_string_literal(str(username)) + '));\n'
        '            String __authPass = System.getenv().getOrDefault('
        '"API_TEST_PASSWORD", resolveVars(' + java_string_literal(str(password)) + '));\n'
        '            AuthHelper.autoLogin("default", vars, __authUser, null, __authPass, '
        + java_string_literal(str(token_var)) + ');\n'
        '        } catch (Exception __authEx) { /* 登录失败不阻塞，未授权请求由服务端拒绝 */ }'
    )


def build_plan_report(scenario: dict) -> dict:
    """生成与 Java 类同构的步骤级计划报告（codegen 侧的执行反馈对齐基础）。

    只记录"计划步骤"（status=PLANNED），真实执行结果由
    surefire_to_report.py 从 JUnit XML 回填 api_id。
    """
    sid = scenario.get('scenario_id', 'scenario')
    phases = [
        ("prep", (scenario.get('prep') or {}).get('steps') or [], "prep_"),
        ("main", scenario.get('steps') or [], ""),
        ("cleanup", (scenario.get('cleanup') or {}).get('steps') or [], "cleanup_"),
    ]
    steps: list[dict] = []
    for phase, phase_steps, prefix in phases:
        used: list[str] = []
        for idx, step in enumerate(phase_steps, start=1):
            name = step.get('name', str(idx))
            method = f"test_{prefix}{to_snake_case(name)}"
            while method in used:
                method += "_x"
            used.append(method)
            steps.append({
                "phase": phase,
                "index": idx,
                "name": name,
                "api_id": step.get('_api_id', '') or step.get('api_id', ''),
                "method": (step.get('method') or '').upper(),
                "path": step.get('path', ''),
                "test_method": method,
                "status": "PLANNED",
            })
    return {
        "scenario_id": sid,
        "scenario_class": to_class_name(sid),
        "scenario_source": scenario.get('_source_path', ''),
        "generated_at": datetime.now().isoformat(timespec='seconds'),
        "source": "codegen",
        "priority": scenario.get('priority', 'P1'),
        "steps": steps,
    }


def render_scenario_class(scenario: dict, backend: dict, common_ctx: dict,
                          api_index: dict = None, layout: str = 'flat') -> str:
    template_dir = backend['_template_dir']

    with open(template_dir / 'testng_scenario.java.tpl', 'r', encoding='utf-8') as f:
        scenario_tpl = f.read()
    with open(template_dir / 'testng_step.java.tpl', 'r', encoding='utf-8') as f:
        step_tpl = f.read()

    steps = scenario.get('steps', []) or []
    priority = scenario.get('priority', 'P1')

    def _dep_literal(methods: list) -> str:
        if not methods:
            return "{}"
        return "{" + ", ".join(f'"{m}"' for m in methods) + "}"

    def _render_phase(phase_steps: list, phase: str, depends_on: list,
                      extra_attrs: str = "") -> tuple[str, list]:
        """渲染 prep/cleanup 阶段：方法名带阶段前缀，并用 dependsOnMethods 串成顺序链。"""
        rendered = []
        names: list = []
        prev = list(depends_on)
        for i, step in enumerate(phase_steps, start=1):
            base = f"test_{phase}_{to_snake_case(step.get('name', str(i)))}"
            method_name = base
            while method_name in names:
                method_name += "_x"
            step_ctx = translate_step(step, i, priority,
                                      depends_on_methods=_dep_literal(prev),
                                      method_prefix=f"{phase}_",
                                      extra_attrs=extra_attrs,
                                      scenario=scenario,
                                      method_suffix=method_name[len(f"test_{phase}_"):],
                                      api_index=api_index, layout=layout)
            rendered.append(render_string(step_tpl, step_ctx))
            names.append(method_name)
            prev = [method_name]
        return "\n\n".join(rendered), names

    prep_steps = ((scenario.get('prep') or {}).get('steps') or [])
    cleanup_steps = ((scenario.get('cleanup') or {}).get('steps') or [])

    prep_rendered, prep_methods = _render_phase(prep_steps, "prep", [])

    rendered_steps = []
    prev_main: list = prep_methods[-1:]  # 主链路第一步依赖 prep 的最后一环
    main_methods: list = []
    for i, step in enumerate(steps, start=1):
        method_name = f"test_{to_snake_case(step.get('name', str(i)))}"
        while method_name in main_methods:
            method_name += "_x"
        step_ctx = translate_step(step, i, priority,
                                  depends_on_methods=_dep_literal(prev_main),
                                  scenario=scenario,
                                  method_suffix=method_name[len("test_"):],
                                  api_index=api_index, layout=layout)
        rendered_steps.append(render_string(step_tpl, step_ctx))
        main_methods.append(method_name)
        prev_main = [method_name]  # 主链路严格串行，保证 ${var} 提取顺序

    cleanup_rendered, _ = _render_phase(cleanup_steps, "cleanup",
                                        main_methods[-1:] or prep_methods[-1:],
                                        extra_attrs="alwaysRun = true, ")

    db_tables = set()
    for step in steps:
        for dba in step.get('db_asserts', []) or []:
            t = dba.get('table', '')
            if t:
                db_tables.add(t)
    for sql in (scenario.get('setup', {}) or {}).get('db_cleanup_before', []) or []:
        m = re.search(r'(?:FROM|INTO|UPDATE|TABLE)\s+([a-zA-Z_][a-zA-Z0-9_]*)', sql, re.I)
        if m:
            db_tables.add(m.group(1))
    for sql in (scenario.get('teardown', {}) or {}).get('db_cleanup_after', []) or []:
        m = re.search(r'(?:FROM|INTO|UPDATE|TABLE)\s+([a-zA-Z_][a-zA-Z0-9_]*)', sql, re.I)
        if m:
            db_tables.add(m.group(1))

    apis = []
    for a in (scenario.get('coverage_expectation', {}) or {}).get('expected_apis', []) or []:
        apis.append(str(a).split(' ', 1)[-1] if ' ' in str(a) else str(a))

    sid = scenario.get('scenario_id', 'unknown')
    ctx = dict(common_ctx)
    ctx.update({
        'scenario_id': sid,
        'scenario_description': (scenario.get('description') or '').strip().replace('\n', ' '),
        'priority': priority,
        'generated_at': datetime.now().strftime('%Y-%m-%dT%H:%M:%S'),
        'scenario_class_name': to_class_name(sid),
        'db_tables_covered': ', '.join(sorted(db_tables)) or '-',
        'odg_nodes_covered': ', '.join(apis) or '-',
        'variables_init_java': translate_variables_init(scenario.get('variables', []) or []),
        'db_cleanup_before_java': translate_db_cleanup((scenario.get('setup', {}) or {}).get('db_cleanup_before', []) or []),
        'db_cleanup_after_java': translate_db_cleanup((scenario.get('teardown', {}) or {}).get('db_cleanup_after', []) or []),
        'steps_test_methods': "\n\n".join(rendered_steps),
        'prep_test_methods': prep_rendered,
        'cleanup_test_methods': cleanup_rendered,
        'auth_setup_java': translate_auth_setup(scenario),
        # 分层布局：场景类位于 {package}，接口层位于 {package}.api，需通配 import
        'api_layer_import_java': (f'import {common_ctx["api_package"]}.*;\n'
                                  if layout == 'layered' else ''),
    })

    return render_string(scenario_tpl, ctx)


def render_scaffold(backend: dict, common_ctx: dict, output_dir: Path,
                    layout: str = 'flat') -> list:
    template_dir = backend['_template_dir']
    entry = backend.get('entry_templates', {})

    mapping = [
        ('pom',               'pom.xml'),
        ('suite_xml',         'src/test/resources/testng.xml'),
        ('base_test',         'src/test/java/{pkg}/BaseTest.java'),
        ('auth_helper',       'src/test/java/{pkg}/AuthHelper.java'),
        ('db_helper',         'src/test/java/{pkg}/DbHelper.java'),
        ('self_heal_helper',  'src/test/java/{pkg}/SelfHealHelper.java'),
    ]
    if layout == 'layered':
        # 接口层通用发送器（各 <Module>Api 共享）
        mapping.append(('api_helper', 'src/test/java/{pkg}/api/Api.java'))

    pkg_path = common_ctx['java_package'].replace('.', '/')
    generated = []
    for entry_key, out_rel in mapping:
        tpl_name = entry.get(entry_key)
        if not tpl_name:
            continue
        tpl_path = template_dir / tpl_name
        if not tpl_path.exists():
            print(f"  [SKIP] scaffold template missing: {tpl_path}", file=sys.stderr)
            continue
        with open(tpl_path, 'r', encoding='utf-8') as f:
            tpl = f.read()
        rendered = render_string(tpl, common_ctx)
        out_rel = out_rel.format(pkg=pkg_path)
        out_path = output_dir / out_rel
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, 'w', encoding='utf-8') as f:
            f.write(rendered)
        generated.append(str(out_path))
    return generated


def main():
    ap = argparse.ArgumentParser(description='api-scenario-runner — codegen mode (scenario YAML → Java + TestNG)')
    ap.add_argument('--scenario', required=True, help='单个 scenario yaml 或目录')
    ap.add_argument('--framework', default='restassured_testng', help='Java codegen 后端 id')
    ap.add_argument('--output', required=True, help='代码输出根目录')
    ap.add_argument('--package', default='com.example.api', help='Java 包名')
    ap.add_argument('--group-id', default='com.example', help='Maven groupId')
    ap.add_argument('--artifact-id', default='api-scenario-tests', help='Maven artifactId')
    ap.add_argument('--report-dir', default=None,
                    help='步骤级 plan 报告输出目录（默认 <output>/reports）')
    ap.add_argument('--layout', default='layered', choices=['layered', 'flat'],
                    help='代码布局：layered=接口层+场景层（默认）；flat=每场景内联请求（旧行为）')
    args = ap.parse_args()

    backends = discover_backends()
    if not backends:
        print("[ERROR] no codegen backends found", file=sys.stderr)
        sys.exit(1)
    if args.framework not in backends:
        print(f"[ERROR] framework '{args.framework}' not found", file=sys.stderr)
        print(f"  available: {list(backends.keys())}", file=sys.stderr)
        sys.exit(1)

    backend = backends[args.framework]
    print(f"[INFO] backend      : {backend.get('display_name', args.framework)}")
    print(f"[INFO] template_dir : {backend['_template_dir']}")

    scenarios = load_scenarios(args.scenario)
    if not scenarios:
        print(f"[ERROR] no scenario yaml loaded from {args.scenario}", file=sys.stderr)
        sys.exit(1)
    print(f"[INFO] scenarios    : {len(scenarios)} file(s)")

    common_ctx = {
        'java_package': args.package,
        'api_package': args.package + '.api',
        'maven_group_id': args.group_id,
        'maven_artifactId': args.artifact_id,
    }

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"[INFO] output_dir   : {output_dir}")

    # 接口层：先抽取索引并渲染，失败则整体回退 flat（保证产物可编译）
    layout = args.layout
    api_index: dict = {}
    if layout == 'layered':
        try:
            api_index = collect_api_index(scenarios)
            print(f"[INFO] layout       : layered ({len(api_index)} api(s))")
        except Exception as e:
            print(f"[WARN] 接口索引抽取失败，回退 flat 布局: {e}", file=sys.stderr)
            layout, api_index = 'flat', {}

    print("\n── scaffold ──")
    for f in render_scaffold(backend, common_ctx, output_dir, layout=layout):
        print(f"  + {f}")

    # Api.java 是接口层的唯一发送器；缺失说明后端未提供 api_helper 模板，必须回退 flat
    if layout == 'layered':
        api_sender = output_dir / 'src' / 'test' / 'java' / args.package.replace('.', '/') / 'api' / 'Api.java'
        if not api_sender.exists():
            print(f"[WARN] 接口层发送器缺失（{api_sender}），回退 flat 布局", file=sys.stderr)
            layout, api_index = 'flat', {}

    if layout == 'layered':
        print("\n── api layer ──")
        try:
            for f in render_api_layer(api_index, backend, args.package, output_dir, render_string):
                print(f"  + {f}")
        except Exception as e:
            print(f"[WARN] 接口层渲染失败，回退 flat 布局: {e}", file=sys.stderr)
            layout, api_index = 'flat', {}

    print("\n── scenarios ──")
    pkg_path = args.package.replace('.', '/')
    pkg_dir = output_dir / 'src' / 'test' / 'java' / pkg_path
    pkg_dir.mkdir(parents=True, exist_ok=True)
    report_dir = Path(args.report_dir) if args.report_dir else output_dir / 'reports'
    report_dir.mkdir(parents=True, exist_ok=True)
    scenario_failures = 0
    for scenario in scenarios:
        sid = scenario.get('scenario_id', 'scenario')
        cls = to_class_name(sid)
        out_file = pkg_dir / f"{cls}.java"
        try:
            rendered = render_scenario_class(scenario, backend, common_ctx,
                                             api_index=api_index, layout=layout)
            with open(out_file, 'w', encoding='utf-8') as f:
                f.write(rendered)
            print(f"  + {out_file}  ({len(rendered)} chars)")
        except Exception as e:
            print(f"  [FAIL] {sid}: {e}", file=sys.stderr)
            scenario_failures += 1
            continue
        # 步骤级 plan 报告：与 engine 的 execution_report 对齐 api_id
        try:
            plan = build_plan_report(scenario)
            plan_file = report_dir / f"{sid}_plan.json"
            with open(plan_file, 'w', encoding='utf-8') as f:
                _json.dump(plan, f, ensure_ascii=False, indent=2)
            print(f"  + {plan_file}  ({len(plan['steps'])} steps)")
        except Exception as e:
            print(f"  [WARN] plan report failed for {sid}: {e}", file=sys.stderr)

    print(f"\n[DONE] codegen complete.")
    print(f"  cd {output_dir}")
    print(f"  mvn test -Dapi.base.url=http://your-host:8080")
    if scenario_failures:
        # 单个场景生成失败不得静默跳过（否则 CI 会误判全部生成成功）
        print(f"[FAIL] {scenario_failures} 个场景生成失败，退出码置 1", file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
