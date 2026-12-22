"""ASTBridge — tree-sitter AST 路径替代 detector.py 的正则扫描。

输出格式与 detector.py 的正则版本完全一致，调用方无感知。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from tree_sitter_loader import load_parser, parse_java_file, is_available

log = logging.getLogger("ast_scanner")

HTTP_METHOD_MAP = {
    "GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT",
    "DeleteMapping": "DELETE", "PatchMapping": "PATCH", "RequestMapping": None,
}

# Spring MediaType 常量 → MIME 字符串（@PostMapping(consumes = MediaType.APPLICATION_XML_VALUE)）
_MEDIA_TYPE_CONSTANTS = {
    "APPLICATION_JSON_VALUE": "application/json",
    "APPLICATION_XML_VALUE": "application/xml",
    "APPLICATION_FORM_URLENCODED_VALUE": "application/x-www-form-urlencoded",
    "MULTIPART_FORM_DATA_VALUE": "multipart/form-data",
    "TEXT_PLAIN_VALUE": "text/plain",
    "TEXT_XML_VALUE": "text/xml",
    "APPLICATION_OCTET_STREAM_VALUE": "application/octet-stream",
}


def _extract_consumes(ann_node: Any) -> list[str]:
    """提取 Mapping 注解的 consumes = ...（字符串字面量或 MediaType 常量，支持数组）。"""
    arg_list = _get_child(ann_node, "annotation_argument_list")
    if arg_list is None:
        return []
    text_all = _node_text(arg_list)
    m = re.search(r"consumes\s*=\s*(\{[^}]*\}|\"[^\"]*\"|[A-Za-z_][\w.]*)", text_all)
    if not m:
        return []
    raw = m.group(1)
    values: list[str] = []
    for lit in re.findall(r'"([^"]*)"', raw):
        if lit and lit not in values:
            values.append(lit)
    for const in re.findall(r"(?:MediaType\.)?([A-Z][A-Z0-9_]+_VALUE)", raw):
        mime = _MEDIA_TYPE_CONSTANTS.get(const)
        if mime and mime not in values:
            values.append(mime)
    return values

# 通用修复 R1: 免鉴权注解全局集合
# 初始化时是空集，detector.main() 预扫描后会调用 PERMIT_ANNOTATIONS.update(...) 同步项目自定义注解
# 同时包含 Spring 标准免鉴权注解名（@PermitAll 的目标注解）
PERMIT_ANNOTATIONS: set[str] = set()
# Spring 标准 Security 注解 → 免鉴权
PERMIT_ANNOTATIONS.add("PermitAll")
# 命名暗示免鉴权的通用后缀（用于 ASTBridge 自身判断，detector 预扫描也会填充）
_PERMIT_NAME_HINTS = (
    "Anonymous", "PermitAll", "Public", "NoAuth", "NoLogin",
    "SkipAuth", "SkipLogin", "Free", "Guest", "Unauth",
    "UnLogged", "Inner", "Internal", "Open", "Expose",
)
DB_OP_MAP = {
    "save": "INSERT", "saveAll": "INSERT", "insert": "INSERT",
    "create": "INSERT", "add": "INSERT", "persist": "INSERT",
    "findById": "READ", "findByIdWith": "READ", "getById": "READ",
    "getOne": "READ", "get": "READ", "findAll": "READ", "list": "READ",
    "find": "READ", "query": "READ", "select": "READ", "search": "READ",
    "count": "READ", "exists": "READ", "findBy": "READ", "getBy": "READ",
    "update": "UPDATE", "saveAndFlush": "UPDATE", "set": "UPDATE",
    "delete": "DELETE", "remove": "DELETE", "drop": "DELETE",
    "truncate": "DELETE",
}

JAVA_TYPE_MAP = {
    "String": "string", "Integer": "integer", "int": "integer", "Long": "integer",
    "long": "integer", "Double": "number", "double": "number", "Float": "number",
    "float": "number", "Boolean": "boolean", "boolean": "boolean",
    "BigDecimal": "number", "LocalDate": "string", "LocalDateTime": "string",
    "Date": "string", "Object": "object", "Map": "object", "HashMap": "object",
    "LinkedHashMap": "object", "List": "array", "ArrayList": "array",
    "Set": "array", "HashSet": "array", "Collection": "array",
    "Optional": "object", "UUID": "string", "byte": "integer", "byte[]": "string",
}


@dataclass
class FieldInfo:
    name: str
    type: str
    required: bool = False
    source: str = "body"
    default_value: Any = None


@dataclass
class ControllerMethod:
    controller: str
    controller_path: str
    method_name: str
    http_method: str
    path: str
    full_path: str
    line: int
    description: str = ""
    body_type: str = ""
    body_is_dto: bool = False
    path_params: list[FieldInfo] = field(default_factory=list)
    query_params: list[FieldInfo] = field(default_factory=list)
    file_params: list[FieldInfo] = field(default_factory=list)
    auth_required: bool = True
    returns_async: bool = False
    returns_entity: str = ""
    consumes: list[str] = field(default_factory=list)
    # @RequestBody Map<String, Object> 无 DTO 字段时，从方法体提取的 body 键名
    map_body_keys: list[str] = field(default_factory=list)
    location: str = ""
    source_file: str = ""
    profiles: list[str] = field(default_factory=lambda: ["*"])
    conditional: bool = False
    condition_expression: str = ""


def resolve_java_type(java_type: str) -> str:
    short = java_type.strip().split("<")[0].split(".")[-1]
    return JAVA_TYPE_MAP.get(short, "string")


def _node_text(node: Any) -> str:
    if node is None:
        return ""
    return node.text.decode("utf-8", errors="replace")


def _iter_all(node: Any, node_type: str) -> list[Any]:
    """BFS 遍历 AST，收集所有指定类型的节点。"""
    result = []
    queue = [node]
    while queue:
        current = queue.pop(0)
        if current.type == node_type:
            result.append(current)
        queue.extend(current.children)
    return result


def _get_child(node: Any, node_type: str) -> Any | None:
    """返回第一个指定类型的直接子节点。"""
    for c in node.children:
        if c.type == node_type:
            return c
    return None


def _get_all_children(node: Any, node_type: str) -> list[Any]:
    return [c for c in node.children if c.type == node_type]


def _annotation_name(ann_node: Any) -> str:
    """从 annotation/marker_annotation 节点提取注解名。"""
    identifier = _get_child(ann_node, "identifier")
    return _node_text(identifier)


def _annotation_arg(ann_node: Any) -> str:
    """从 annotation 节点提取字符串参数。

    支持:
      @RequestMapping("/path")           → "/path"
      @AnonymousPostMapping(value = "/login")  → "/login"
      @AnonymousGetMapping(path = "/code")     → "/code"
    """
    arg_list = _get_child(ann_node, "annotation_argument_list")
    if arg_list is None:
        return ""
    text_all = _node_text(arg_list)

    # 通用修复: 先尝试正则提取任何形如 value="/xxx", path="/xxx", 或直接 "/xxx" 的字符串
    import re as _re
    # named argument 优先（value = "/xxx" 或 path = "/xxx"）
    named_m = _re.search(r'(?:value|path|name)\s*=\s*["\']([^"\']+)["\']', text_all)
    if named_m:
        return named_m.group(1)
    # 位置参数 fallback: 找第一个 string_literal
    strings = _get_all_children(arg_list, "string_literal")
    if strings:
        return _node_text(strings[0]).strip('"').strip("'")
    # 最后兜底: 正则提取任何引号字符串
    any_str = _re.search(r'["\']([^"\']+)["\']', text_all)
    if any_str:
        return any_str.group(1)
    return ""


def _annotation_args(ann_node: Any) -> list[str]:
    """提取注解中的全部路径值（支持数组写法 @GetMapping({"/", "/{id}"})）。"""
    arg_list = _get_child(ann_node, "annotation_argument_list")
    if arg_list is None:
        return []
    text_all = _node_text(arg_list)
    values: list[str] = []
    for node in _get_all_children(arg_list, "string_literal"):
        val = _node_text(node).strip('"').strip("'")
        if val not in values:
            values.append(val)
    if not values:
        import re as _re
        for val in _re.findall(r'["\']([^"\']+)["\']', text_all):
            if val not in values:
                values.append(val)
    return values


def _extract_class_modifiers(class_decl: Any) -> list[Any]:
    mods = _get_child(class_decl, "modifiers")
    if mods is None:
        return []
    return mods.children


def _has_annotation(node: Any, ann_name: str) -> bool:
    """检查 class_decl/method_decl 的 modifiers 中是否有指定注解。"""
    mods = _get_child(node, "modifiers")
    if mods is None:
        return False
    for ann in mods.children:
        if ann.type in ("annotation", "marker_annotation"):
            if _annotation_name(ann) == ann_name:
                return True
    return False


def _get_annotations(node: Any) -> list[Any]:
    """返回 class_decl/method_decl 的 modifiers 中所有注解节点。"""
    mods = _get_child(node, "modifiers")
    if mods is None:
        return []
    return [c for c in mods.children if c.type in ("annotation", "marker_annotation")]


class ASTBridge:
    """基于 tree-sitter 的完整 Java 源码扫描。"""

    def __init__(self, java_files: list[str], xml_entity_map: dict[str, str] | None = None):
        self.java_files = java_files
        self._cache: dict[str, tuple[Any, str]] = {}
        self._controller_cache: list[Any] = []
        self._repo_cache: dict[str, Any] = {}
        self._service_cache: dict[str, Any] = {}
        self._feign_cache: dict[str, Any] = {}  # FeignClient 接口
        self._class_to_file: dict[str, str] = {}
        self._entity_table_map: dict[str, str] = {}
        # Mapper XML resultMap type → table 的反向映射
        self._xml_entity_map: dict[str, str] = dict(xml_entity_map or {})

        for fp in java_files:
            tree, text = parse_java_file(fp)
            if tree is None:
                continue
            self._cache[fp] = (tree, text)
            self._index_classes(tree.root_node, fp)

        self._build_entity_table_map()

        log.info("ASTBridge 初始化: %d 文件, %d 类索引, %d Entity→table 映射 (xml=%d), %d FeignClient 接口",
                 len(self._cache), len(self._class_to_file), len(self._entity_table_map),
                 len(self._xml_entity_map), len(self._feign_cache))

    def _build_entity_table_map(self) -> None:
        for fp, (tree, text) in self._cache.items():
            for class_decl in _iter_all(tree.root_node, "class_declaration"):
                if not self._is_entity_class(class_decl):
                    continue
                ident = _get_child(class_decl, "identifier")
                if ident is None:
                    continue
                ename = _node_text(ident)
                tname = self._derive_table_name(class_decl, ename, file_text=text)
                if tname:
                    self._entity_table_map[ename] = tname

    def _index_classes(self, root: Any, fp: str) -> None:
        for class_decl in _iter_all(root, "class_declaration"):
            ident = _get_child(class_decl, "identifier")
            if ident:
                self._class_to_file[_node_text(ident)] = fp
                if _has_annotation(class_decl, "RestController") or _has_annotation(class_decl, "Controller"):
                    self._controller_cache.append(class_decl)
                elif _has_annotation(class_decl, "Service"):
                    self._service_cache[_node_text(ident)] = class_decl

        for iface in _iter_all(root, "interface_declaration"):
            ident = _get_child(iface, "identifier")
            if ident:
                self._class_to_file[_node_text(ident)] = fp
                iname = _node_text(ident)
                is_repo = (
                    _has_annotation(iface, "Repository")
                    or _has_annotation(iface, "Mapper")
                    or _has_annotation(iface, "Dao")
                    or iname.endswith("Repository")
                    or iname.endswith("Repo")
                    or iname.endswith("Mapper")
                    or iname.endswith("Dao")
                )
                if is_repo:
                    self._repo_cache[iname] = iface
                elif _has_annotation(iface, "FeignClient"):
                    self._feign_cache[iname] = iface

    @classmethod
    def available(cls) -> bool:
        return is_available()

    # ── Step 2: Controller 扫描 ─────────────────────────────

    def scan_controllers(self) -> tuple[list[ControllerMethod], dict[str, str]]:
        methods: list[ControllerMethod] = []
        controller_file_map: dict[str, str] = {}

        for class_decl in self._controller_cache:
            class_name = _node_text(_get_child(class_decl, "identifier"))
            fp = self._class_to_file.get(class_name, "")
            controller_file_map[class_name] = fp

            controller_path = self._extract_class_request_mapping(class_decl)
            if not controller_path:
                controller_path = "/"
            controller_path = "/" + controller_path.strip("/")

            class_body = _get_child(class_decl, "class_body")
            if class_body is None:
                continue

            for method_decl in _get_all_children(class_body, "method_declaration"):
                for cm in self._build_controller_method(
                    method_decl, class_name, controller_path, fp
                ):
                    methods.append(cm)

        return methods, controller_file_map

    def _extract_class_request_mapping(self, class_decl: Any) -> str:
        annotations = _get_annotations(class_decl)
        for ann in annotations:
            name = _annotation_name(ann)
            if name == "RequestMapping":
                return _annotation_arg(ann)
        return ""

    def _build_controller_method(
        self, method_decl: Any, class_name: str, controller_path: str, fp: str
    ) -> list[ControllerMethod]:
        annotations = _get_annotations(method_decl)

        http_method = None
        method_paths: list[str] = [""]
        consumes: list[str] = []
        for ann in annotations:
            name = _annotation_name(ann)
            if name in HTTP_METHOD_MAP:
                method_paths = _annotation_args(ann) or [""]
                http_method = HTTP_METHOD_MAP[name]
                consumes = _extract_consumes(ann)
                if http_method is None:
                    req_meth_text = _node_text(ann)
                    m = re.search(r'RequestMethod\.(\w+)', req_meth_text)
                    if m:
                        http_method = m.group(1)
                break

        if http_method is None:
            return []

        method_name = _node_text(_get_child(method_decl, "identifier"))
        line = method_decl.start_point[0] + 1

        return_type_node = _get_child(method_decl, "type_identifier")
        return_type = _node_text(return_type_node) if return_type_node else ""
        if not return_type:
            generic = _get_child(method_decl, "generic_type")
            return_type = _node_text(generic) if generic else ""

        returns_async = any(kw in return_type for kw in (
            "CompletableFuture", "DeferredResult", "Callable", "Flux", "Mono",
        ))

        formal_params = _get_child(method_decl, "formal_parameters")
        path_params, query_params, file_params, body_type, body_is_dto = self._parse_formal_params(formal_params)
        map_body_keys = self._extract_map_body_keys(method_decl, formal_params)
        loc_rel = Path(fp).parent.name + "/" + Path(fp).name

        auth_required = True
        for ann in annotations:
            name = _annotation_name(ann)
            if name in ("PreAuthorize", "Secured", "RolesAllowed", "PermitAll"):
                auth_required = name != "PermitAll"
            # 通用修复 R1: 识别免鉴权注解（detector 预扫描同步 or 本地暗示性关键词判断）
            if name in PERMIT_ANNOTATIONS:
                auth_required = False
            elif any(h.lower() in name.lower() for h in _PERMIT_NAME_HINTS):
                # 兜底：注解名含暗示性关键词（如 @PublicPostMapping, @SkipAuthPostMapping）
                auth_required = False

        # 通用修复: 提取 Swagger/OpenAPI 注解作为接口描述
        description = ""
        for ann in annotations:
            name = _annotation_name(ann)
            if name in ("ApiOperation", "Operation", "Api"):
                description = _annotation_arg(ann)
                if description:
                    break

        method_variants: list[ControllerMethod] = []
        for method_path in method_paths:
            combined_path = controller_path.rstrip("/") + "/" + method_path.strip("/")
            combined_path = re.sub(r"/{2,}", "/", combined_path)
            if len(combined_path) > 1:
                combined_path = combined_path.rstrip("/")
            method_variants.append(ControllerMethod(
                controller=class_name,
                controller_path=controller_path,
                method_name=method_name,
                http_method=http_method,
                path="/" + method_path.strip("/"),
                full_path=combined_path,
                line=line,
                description=description,
                returns_async=returns_async,
                returns_entity=return_type,
                body_type=body_type,
                body_is_dto=body_is_dto,
                consumes=consumes,
                map_body_keys=map_body_keys,
                path_params=list(path_params),
                query_params=list(query_params),
                file_params=list(file_params),
                auth_required=auth_required,
                location=loc_rel,
                source_file=fp,
            ))
        return method_variants

    def _extract_map_body_keys(self, method_decl: Any, formal_params: Any) -> list[str]:
        """@RequestBody Map 参数：从方法体提取 `body.get("key")` 等引用的顶层键名。

        这类接口没有 DTO 字段声明，场景生成器无从知道请求体应包含什么键；
        缺键会让服务端读 null 触发 NPE → 兜底 500。提取键名后作为 body_fields 占位，
        让请求体至少满足结构，服务端能走到业务校验分支（40001/40401）而不是抛异常。
        """
        if formal_params is None:
            return []
        param_names: list[str] = []
        for fp_node in _get_all_children(formal_params, "formal_parameter"):
            ann_names = [_annotation_name(a) for a in _get_annotations(fp_node)]
            if "RequestBody" not in ann_names:
                continue
            type_node = None
            for _kind in ("type_identifier", "generic_type", "scoped_type_identifier",
                          "integral_type", "floating_point_type", "boolean_type", "array_type"):
                type_node = _get_child(fp_node, _kind)
                if type_node is not None:
                    break
            jt = _node_text(type_node).strip() if type_node is not None else ""
            short = jt.split("<")[0].split(".")[-1].strip()
            if short not in ("Map", "HashMap", "LinkedHashMap", "Object", "JSONObject"):
                continue
            pname = ""
            for child in fp_node.children:
                if child.type in ("identifier", "variable_declarator"):
                    pname = (_node_text(_get_child(child, "identifier"))
                             if child.type == "variable_declarator" else _node_text(child))
                    break
            if pname:
                param_names.append(pname)
        if not param_names:
            return []
        body_text = _node_text(method_decl)
        # 常见写法 `Map<String, Object> b = body == null ? new LinkedHashMap<>() : body;`
        # 后续用局部别名 b.get("key") 读字段；把别名一并纳入提取。
        scan_names = list(param_names)
        for pname in param_names:
            alias_re = re.compile(
                r"(?:Map\s*<[^>]*>|var)\s+(\w+)\s*=\s*[^;]*\b" + re.escape(pname) + r"\b")
            for m in alias_re.finditer(body_text):
                alias = m.group(1)
                if alias not in scan_names:
                    scan_names.append(alias)
        keys: list[str] = []
        for pname in scan_names:
            pat = re.compile(
                r"\b" + re.escape(pname)
                + r"\.(?:get|getOrDefault|containsKey|remove)\s*\(\s*\"([^\"]{1,64})\"")
            for m in pat.finditer(body_text):
                k = m.group(1)
                if k not in keys:
                    keys.append(k)
        return keys

    def _parse_formal_params(
        self, formal_params: Any
    ) -> tuple[list[FieldInfo], list[FieldInfo], list[FieldInfo], str, bool]:
        """解析 Controller 方法参数，区分 path/query/body。

        处理 Spring MVC 全部参数绑定模式:
          1. @PathVariable → path_params
          2. @RequestParam  → query_params
          3. @RequestBody   → body (JSON)
          4. @ModelAttribute → body (form/query 绑定到 POJO)
          5. 无注解 + 简单类型(String/Long/Integer/boolean等) → query_params
          6. 无注解 + 复杂类型(Entity/DTO 大写开头) → 隐式 @ModelAttribute → body
             （RuoYi/dataCompare 等框架用此模式: public TableDataInfo list(User user)）
          7. @Validated/@Valid 注解本身不决定绑定方式，但如果没有其他注解，
             配合复杂类型 → 隐式 ModelAttribute → body
          8. MultipartFile / MultipartFile[] → file_params（multipart/form-data 文件上传）
        """
        path_params, query_params = [], []
        file_params: list[FieldInfo] = []
        body_type = ""
        body_is_dto = False

        if formal_params is None:
            return path_params, query_params, file_params, body_type, body_is_dto

        # 验证注解（不决定绑定方式，但可能隐式表明 ModelAttribute）
        _VALIDATION_ANNS = {"Valid", "Validated"}
        # 不影响参数绑定的注解（Shiro/Security/Swagger 等）
        _NON_BINDING_ANNS = {
            "RequiresPermissions", "RequiresRoles", "RequiresAuthentication",
            "PreAuthorize", "Secured", "RolesAllowed", "PermitAll",
            "AnonymousGetMapping", "AnonymousPostMapping", "AnonymousPutMapping",
            "AnonymousDeleteMapping", "AnonymousPatchMapping",
            "ApiOperation", "Operation", "Log", "BusinessType",
            "RequestHeader", "CookieValue",
        }

        idx = 0
        for fp_node in _get_all_children(formal_params, "formal_parameter"):
            annotations = _get_annotations(fp_node)
            ann_names = [_annotation_name(a) for a in annotations]

            # 类型节点：除 type_identifier/generic_type 外，原始类型（int/long/boolean/...）
            # 在 tree-sitter-java 中分别是 integral_type/floating_point_type/boolean_type，
            # 数组是 array_type；漏掉它们会让 `@RequestParam int value` 被当成 Object → object。
            type_node = None
            for _kind in ("type_identifier", "generic_type", "integral_type",
                          "floating_point_type", "boolean_type", "void_type",
                          "array_type", "scoped_type_identifier"):
                type_node = _get_child(fp_node, _kind)
                if type_node is not None:
                    break
            java_type = _node_text(type_node).strip() if type_node else "Object"
            short_type = java_type.split("<")[0].split(".")[-1].strip()
            pname = ""
            for child in fp_node.children:
                if child.type in ("identifier", "variable_declarator"):
                    if child.type == "variable_declarator":
                        pname = _node_text(_get_child(child, "identifier"))
                    else:
                        pname = _node_text(child)
                    break
            if not pname:
                pname = f"param{idx}"

            is_path = "PathVariable" in ann_names
            is_query = "RequestParam" in ann_names
            is_body = "RequestBody" in ann_names
            is_model_attr = "ModelAttribute" in ann_names

            # 判断是否"复杂类型"(潜在 Entity/DTO) — 大写开头且非 JAVA_TYPE_MAP 基础类型
            is_complex_type = (
                bool(re.match(r"^[A-Z]\w+", short_type))
                and short_type not in JAVA_TYPE_MAP
            )
            # 判断是否文件上传字段（MultipartFile / MultipartFile[] / Part）
            # P1-3: @RequestParam MultipartFile 不是 query 参数，是 multipart/form-data
            # 文件输入。若被误分类为 query_params，后续 N1_003/N4_001 会发"正确
            # multipart 请求"却断言 query 非法，产生必然落空的假失败。
            is_file_param = short_type in ("MultipartFile", "Part") or \
                any(t in short_type for t in ("MultipartFile", "Part"))
            # Spring MVC 内置特殊类型 — 跳过（不作为 body 也不作为 query）
            _SPRING_SPECIAL = {
                "Model", "ModelMap", "RedirectAttributes", "HttpServletRequest",
                "HttpServletResponse", "MultipartHttpServletRequest",
                "BindingResult", "Errors", "SessionStatus", "UriComponentsBuilder",
                "Principal", "Locale", "TimeZone", "InputStream", "OutputStream",
                "Reader", "Writer",
            }
            is_spring_special = short_type in _SPRING_SPECIAL

            if is_file_param:
                # 文件上传字段：单独归类，不进入 query/body
                file_params.append(FieldInfo(
                    name=pname, type="file", required=True, source="file",
                ))
            elif is_path:
                path_params.append(FieldInfo(
                    name=pname, type=resolve_java_type(java_type),
                    required=True, source="path",
                ))
            elif is_query:
                required = True
                for a in annotations:
                    if _annotation_name(a) == "RequestParam":
                        arg_text = _node_text(a)
                        # P4-x: @RequestParam 必填判定需同时考虑 defaultValue —— Spring
                        # 对带 defaultValue 的参数自动填充默认值，缺失时不会拒绝，不是"必填"。
                        if "required" in arg_text and "false" in arg_text:
                            required = False
                        if "defaultValue" in arg_text:
                            required = False
                query_params.append(FieldInfo(
                    name=pname, type=resolve_java_type(java_type),
                    required=required, source="query",
                ))
            elif is_body:
                body_type = java_type
                body_is_dto = is_complex_type
            elif is_model_attr:
                # 显式 @ModelAttribute — 归入 body（form 绑定 POJO）
                body_type = java_type
                body_is_dto = is_complex_type
            elif is_spring_special:
                # Spring MVC 特殊类型 — 跳过（不作为 request 参数）
                pass
            elif is_complex_type:
                # ★ 隐式 ModelAttribute — RuoYi/dataCompare/若依框架核心模式
                # public TableDataInfo list(User user)  ← User 无注解，Spring 隐式 ModelAttribute
                # public AjaxResult addSave(@Validated Dept dept) ← @Validated + 无其他注解
                body_type = java_type
                body_is_dto = True
            else:
                # 无注解 + 简单类型（String/Long/boolean 等）→ Spring 默认作为 query param
                query_params.append(FieldInfo(
                    name=pname, type=resolve_java_type(java_type),
                    required=False, source="query",
                ))

            idx += 1

        return path_params, query_params, file_params, body_type, body_is_dto

    # ── Step 3: DB 操作推断 ──────────────────────────────

    def infer_db_ops(
        self, controllers: list[ControllerMethod],
        xml_mapper_data: dict[str, list[dict]] | None = None,
    ) -> dict[str, list[dict]]:
        repo_methods = self._scan_repo_methods_ast()
        if xml_mapper_data:
            xml_count = 0
            xml_override = 0
            for mapper_name, methods in xml_mapper_data.items():
                existing = repo_methods.setdefault(mapper_name, [])
                existing_ids = {m.get("method") or m.get("name") for m in existing}
                for m in methods:
                    mname = m.get("method") or m.get("name") or ""
                    xml_table = m.get("table", "")
                    if mname in existing_ids:
                        if xml_table:
                            for em in existing:
                                if (em.get("method") or em.get("name")) == mname:
                                    if em.get("table_hint") != xml_table:
                                        em["table_hint"] = xml_table
                                        xml_override += 1
                                    break
                    else:
                        existing.append({
                            "method": mname,
                            "return_type": "",
                            "table_hint": xml_table,
                            "op_hint": m.get("operation", ""),
                            "extends": [],
                        })
                        xml_count += 1
            if xml_count or xml_override:
                log.info("  AST 分支合并 Mapper XML: +%d 新方法, %d 表名覆盖", xml_count, xml_override)

        # ── 增强 3: AOP 切面扫描 ── 把切面里 @Around/@Before/@Pointcut 声明的
        #    目标 Service 补进 service_injects，让 trace 引擎能识别 Controller 间接调到
        #    AOP 包裹的 Service 的场景。
        aspect_targets = self.scan_aop_aspects()
        if aspect_targets:
            all_aspect_services: set[str] = set()
            for clist in aspect_targets.values():
                all_aspect_services.update(clist)
            for svc_name in all_aspect_services:
                if svc_name in service_methods and service_methods[svc_name]:
                    log.debug("  AOP 补全: %s 有 %d 个 Repo 方法", svc_name, len(service_methods[svc_name]))

        service_methods, service_injects = self._scan_service_ast(repo_methods)

        total_trace, total_fallback = 0, 0
        result: dict[str, list[dict]] = {}

        for cm in controllers:
            ops = self._trace_single_controller(cm, repo_methods, service_methods, service_injects)
            if ops:
                key = f"{cm.method_name}::{cm.full_path}"
                result[key] = ops
                for op in ops:
                    if op.get("via") == "controller_service_trace":
                        total_trace += 1
                    else:
                        total_fallback += 1

        log.info("  AST 追踪成功 via trace: %d, fallback via path_inference: %d", total_trace, total_fallback)
        return result

    def _scan_repo_methods_ast(self) -> dict[str, list[dict]]:
        repo_methods: dict[str, list[dict]] = {}

        crud_method_ops = {
            "selectById": "READ", "selectBatchIds": "READ", "selectOne": "READ",
            "selectCount": "READ", "selectList": "READ", "selectPage": "READ",
            "selectMaps": "READ", "selectObjs": "READ",
            "insert": "INSERT", "save": "INSERT", "saveBatch": "INSERT",
            "updateById": "UPDATE", "update": "UPDATE", "updateBatchById": "UPDATE",
            "deleteById": "DELETE", "deleteBatchIds": "DELETE",
            "delete": "DELETE", "deleteMap": "DELETE",
        }

        for repo_name, iface_decl in self._repo_cache.items():
            extends_info = self._get_repo_extends(iface_decl)
            table_hint = self._derive_table_from_repo(repo_name, extends_info)
            repo_methods[repo_name] = []

            is_base_mapper = any("Mapper" in e or "Repository" in e or "Dao" in e for e in extends_info)

            iface_body = _get_child(iface_decl, "interface_body")
            if iface_body is not None:
                for method_decl in _get_all_children(iface_body, "method_declaration"):
                    method_name = _node_text(_get_child(method_decl, "identifier"))
                    return_type_node = _get_child(method_decl, "type_identifier") or _get_child(method_decl, "generic_type")
                    return_type = _node_text(return_type_node) if return_type_node else ""

                    op_hint = self._derive_op_from_method(method_name)
                    repo_methods[repo_name].append({
                        "method": method_name,
                        "return_type": return_type,
                        "table_hint": table_hint,
                        "op_hint": op_hint,
                        "extends": extends_info,
                    })

            if is_base_mapper and not repo_methods[repo_name]:
                for mname, op in crud_method_ops.items():
                    repo_methods[repo_name].append({
                        "method": mname,
                        "return_type": "",
                        "table_hint": table_hint,
                        "op_hint": op,
                        "extends": extends_info,
                    })

        log.info("  AST 发现 %d 个 Repository", len(repo_methods))
        return repo_methods

    def _get_repo_extends(self, iface_decl: Any) -> list[str]:
        extends_node = _get_child(iface_decl, "extends_interfaces")
        if extends_node is None:
            return []
        result = []
        for node in _iter_all(extends_node, "type_identifier"):
            result.append(_node_text(node))
        for node in _iter_all(extends_node, "generic_type"):
            text = _node_text(node)
            m = re.match(r"(\w+)", text)
            if m:
                result.append(m.group(1))
            gm = re.search(r"<\s*(\w+)\s*>", text)
            if gm:
                result.append(gm.group(1))
        return result

    def _derive_table_from_repo(self, repo_name: str, extends_info: list[str] | None = None) -> str:
        if extends_info:
            for ext in extends_info:
                if ext in self._entity_table_map:
                    return self._entity_table_map[ext]
            for ext in extends_info:
                m = re.match(r"(\w+)<(\w+)>", ext)
                if m and m.group(2) in self._entity_table_map:
                    return self._entity_table_map[m.group(2)]
        for suffix in ("Repository", "Repo", "Mapper", "Dao"):
            if repo_name.endswith(suffix):
                base = repo_name[: -len(suffix)]
                break
        else:
            base = repo_name
        if base.endswith("y"):
            return base[:-1] + "ies"
        if not base.endswith("s"):
            base += "s"
        return base.lower()

    @staticmethod
    def _derive_op_from_method(method_name: str) -> str:
        lower = method_name.lower()
        for prefix, op in DB_OP_MAP.items():
            if lower.startswith(prefix.lower()):
                return op
        return "READ"

    def _extract_field_var_name(self, decl_node: Any) -> str:
        """从 field_declaration / formal_parameter 节点提取变量名。

        field_declaration: 有 variable_declarator → identifier
        formal_parameter: 直接 identifier（没有 variable_declarator 包装）
        """
        var_decl = _get_child(decl_node, "variable_declarator")
        if var_decl:
            var_id = _get_child(var_decl, "identifier")
            if var_id:
                return _node_text(var_id)
        for child in decl_node.children:
            if child.type == "identifier":
                return _node_text(child)
        return ""

    def _parse_impl_generic_mapper(
        self, class_decl: Any, repo_methods: dict[str, list[dict]], entity_table_map: dict[str, str] | None = None
    ) -> str | None:
        """P0-2: 从 class_decl 的 superclass 泛型参数里提取 MyBatis-Plus ServiceImpl<M,E> 里的 Mapper 类名。

        返回 Mapper 类名（short name），没找到返回 None。
        同时，如果 repo_methods 里没有这个 Mapper 但 Entity 反推出来了，补一个最小条目。
        """
        superclass = _get_child(class_decl, "superclass")
        if superclass is None:
            return None
        super_text = _node_text(superclass)
        # 匹配 ServiceImpl<FooMapper, Bar> 或 ServiceImpl<FooMapper>
        m = re.search(r"(?:ServiceImpl|BaseServiceImpl|IServiceImpl|ServiceImplBase)\s*<\s*(\w+)(?:\s*,\s*(\w+))?", super_text)
        if not m:
            return None
        mapper_name = m.group(1)
        entity_name = m.group(2) or ""

        # 尝试把 Mapper 补进 repo_methods（如果还没）
        if mapper_name and mapper_name not in repo_methods:
            table_hint = ""
            if entity_name and entity_table_map and entity_name in entity_table_map:
                table_hint = entity_table_map[entity_name]
            if not table_hint:
                table_hint = self._derive_table_from_repo(mapper_name)
            repo_methods[mapper_name] = [{
                "method": "selectById",
                "table_hint": table_hint,
                "op_hint": "read",
            }]
            log.debug("  P0-2 补全 repo_methods[%s] via ServiceImpl 泛型 (entity=%s, table=%s)",
                      mapper_name, entity_name, table_hint)
        return mapper_name

    def _scan_service_ast(
        self, repo_methods: dict[str, list[dict]]
    ) -> tuple[dict[str, dict[str, list[dict]]], dict[str, list[dict]]]:
        """扫描 Service 类：内部方法体里的 repo 调用 → 表+操作。"""
        service_methods: dict[str, dict[str, list[dict]]] = {}
        controller_service_injects: dict[str, list[dict]] = {}
        impl_to_interface: dict[str, str] = {}

        for svc_name, class_decl in self._service_cache.items():
            service_methods[svc_name] = {}
            body = _get_child(class_decl, "class_body")
            if body is None:
                continue

            super_ifaces = _get_child(class_decl, "super_interfaces")
            if super_ifaces is not None:
                for ti in _iter_all(super_ifaces, "type_identifier"):
                    iface_name = _node_text(ti)
                    if iface_name and iface_name != svc_name:
                        impl_to_interface[svc_name] = iface_name
                        break

            repo_var_map: dict[str, str] = {}
            for field in _get_all_children(body, "field_declaration"):
                type_node = _get_child(field, "type_identifier")
                type_name = _node_text(type_node) if type_node else ""
                var_name = self._extract_field_var_name(field)
                if type_name in repo_methods and var_name:
                    repo_var_map[var_name] = type_name

            # ── P0-2a: MyBatis-Plus ServiceImpl 泛型补全 baseMapper 字段 ──
            # 如果当前类 extends ServiceImpl<Mapper, Entity>，即使它自己没声明 Repo 字段，
            # ServiceImpl 父类里有 protected baseMapper 字段 → 补进 repo_var_map
            generic_mapper = self._parse_impl_generic_mapper(class_decl, repo_methods)
            if generic_mapper and "baseMapper" not in repo_var_map:
                repo_var_map["baseMapper"] = generic_mapper
                log.debug("  P0-2a %s: 补 baseMapper → %s (ServiceImpl 泛型)", svc_name, generic_mapper)

            # ── P0-2b: MyBatis-Plus ServiceImpl 继承的 CRUD 方法补全 ──
            # ServiceImpl 父类 jar 包里的 CRUD 方法（save/removeById/getById/list/update 等）
            # 调用 baseMapper 对应的 SQL，直接按标准方法名补全
            if generic_mapper and generic_mapper in repo_methods:
                std_crud_ops = [
                    ("save", "write"), ("saveBatch", "write"),
                    ("removeById", "delete"), ("removeByIds", "delete"),
                    ("updateById", "update"), ("updateBatchById", "update"),
                    ("getById", "read"), ("listByIds", "read"),
                    ("list", "read"), ("count", "read"),
                    ("page", "read"), ("selectById", "read"),  # Direct mapper method too
                ]
                crud_calls = []
                for method_hint, op_hint in std_crud_ops:
                    crud_calls.append({
                        "table": repo_methods[generic_mapper][0].get("table_hint", ""),
                        "operation": op_hint,
                        "repo": generic_mapper,
                        "method": method_hint,
                    })
                if crud_calls:
                    # 只给没有自己方法体扫描结果的 Service 赋值（避免覆盖）
                    if not service_methods[svc_name]:
                        for mname, _ in std_crud_ops[:6]:  # 去重占位，只放6个典型方法
                            service_methods[svc_name][mname] = crud_calls
                        log.debug("  P0-2b %s: 补 %d 个 CRUD 方法 via ServiceImpl 继承",
                                  svc_name, len(std_crud_ops))

            for method_decl in _get_all_children(body, "method_declaration"):
                method_name_node = _get_child(method_decl, "identifier")
                method_name = _node_text(method_name_node) if method_name_node else ""
                block = _get_child(method_decl, "block")
                if block is None:
                    continue

                calls = self._extract_repo_calls_from_block(block, repo_var_map, repo_methods)
                # P0-2b: super.*() 调用 → 视为调 ServiceImpl 继承方法，也关联 baseMapper
                if generic_mapper:
                    super_calls = self._extract_super_repo_calls(block, repo_methods, generic_mapper)
                    if super_calls:
                        calls = (calls or []) + super_calls
                if calls:
                    service_methods[svc_name][method_name] = calls

        for impl_name, iface_name in impl_to_interface.items():
            if iface_name not in service_methods and impl_name in service_methods:
                service_methods[iface_name] = service_methods[impl_name]

        all_service_types = set(service_methods.keys())

        for class_decl in self._controller_cache:
            class_name = _node_text(_get_child(class_decl, "identifier"))
            body = _get_child(class_decl, "class_body")
            if body is None:
                continue

            injects = []
            for field in _get_all_children(body, "field_declaration"):
                type_node = _get_child(field, "type_identifier")
                type_name = _node_text(type_node) if type_node else ""
                var_name = self._extract_field_var_name(field)
                if type_name in all_service_types and var_name:
                    injects.append({"type": type_name, "var": var_name})

            for ctor in _get_all_children(body, "constructor_declaration"):
                params = _get_child(ctor, "formal_parameters")
                if params is None:
                    continue
                for fp in _get_all_children(params, "formal_parameter"):
                    type_node = _get_child(fp, "type_identifier")
                    type_name = _node_text(type_node) if type_node else ""
                    var_name = self._extract_field_var_name(fp)
                    if type_name in all_service_types and var_name:
                        injects.append({"type": type_name, "var": var_name})

            controller_service_injects[class_name] = injects

        log.info("  AST 发现 %d 个 Service (via impl+iface), %d 个 Controller 有注入",
                 len(service_methods), sum(1 for v in controller_service_injects.values() if v))
        return service_methods, controller_service_injects

    def _extract_repo_calls_from_block(
        self, block: Any, repo_var_map: dict[str, str], repo_methods: dict[str, list[dict]]
    ) -> list[dict]:
        """从 block 里提取所有 repoVar.method() 调用。"""
        calls: list[dict] = []
        method_invocations = _iter_all(block, "method_invocation")

        for mi in method_invocations:
            obj_node = mi.children[0] if mi.children else None
            if obj_node is None:
                continue

            repo_var = ""
            if obj_node.type == "identifier":
                repo_var = _node_text(obj_node)
            elif obj_node.type == "this":
                after_dot = False
                for c in mi.children:
                    if c.type == ".":
                        after_dot = True
                        continue
                    if after_dot and c.type == "identifier":
                        repo_var = _node_text(c)
                        break

            if not repo_var or repo_var not in repo_var_map:
                continue

            repo_class = repo_var_map[repo_var]
            method_name = ""
            after_dot = False
            for c in mi.children:
                if c.type == ".":
                    after_dot = True
                    continue
                if after_dot and c.type == "identifier":
                    method_name = _node_text(c)
                    break

            if repo_class in repo_methods:
                matched = False
                for rm in repo_methods[repo_class]:
                    if rm["method"] == method_name:
                        calls.append({
                            "table": rm["table_hint"],
                            "operation": rm["op_hint"],
                            "repo": repo_class,
                            "method": method_name,
                        })
                        matched = True
                        break
                if not matched:
                    fallback_table = repo_methods[repo_class][0].get("table_hint", "") if repo_methods[repo_class] else ""
                    if not fallback_table:
                        fallback_table = self._derive_table_from_repo(repo_class)
                    op_hint = self._derive_op_from_method(method_name)
                    calls.append({
                        "table": fallback_table,
                        "operation": op_hint,
                        "repo": repo_class,
                        "method": method_name,
                    })

        return calls

    def _extract_super_repo_calls(
        self, block: Any, repo_methods: dict[str, list[dict]], generic_mapper: str
    ) -> list[dict]:
        """P0-2b: 从 block 里提取 super.save()/super.list() 等父类方法调用 → 关联 baseMapper 的 Repo 操作。"""
        calls: list[dict] = []
        for mi in _iter_all(block, "method_invocation"):
            obj_node = mi.children[0] if mi.children else None
            if obj_node is None or obj_node.type != "super":
                continue
            method_name = ""
            after_dot = False
            for c in mi.children:
                if c.type == ".":
                    after_dot = True
                    continue
                if after_dot and c.type == "identifier":
                    method_name = _node_text(c)
                    break
            if not method_name:
                continue
            # 匹配 MyBatis-Plus ServiceImpl 继承的 CRUD 方法
            crud_names = {
                "save", "saveBatch", "removeById", "removeByIds", "updateById",
                "updateBatchById", "getById", "listByIds", "list", "count", "page",
                "lambdaQuery", "lambdaUpdate", "query",
            }
            if method_name not in crud_names:
                continue
            table_hint = repo_methods[generic_mapper][0].get("table_hint", "") if repo_methods.get(generic_mapper) else ""
            op_hint = self._derive_op_from_method(method_name)
            calls.append({
                "table": table_hint,
                "operation": op_hint,
                "repo": generic_mapper,
                "method": method_name,
            })
        return calls

    def _trace_single_controller(
        self,
        cm: ControllerMethod,
        repo_methods: dict[str, list[dict]],
        service_methods: dict[str, dict[str, list[dict]]],
        controller_service_injects: dict[str, list[dict]],
    ) -> list[dict]:
        """Controller → Service → Repository → 表+操作 追踪。"""
        fp = cm.source_file
        if fp not in self._cache:
            return self._fallback_path_inference(cm)

        tree, text = self._cache[fp]
        root = tree.root_node

        class_decl = None
        for cd in _iter_all(root, "class_declaration"):
            ident = _node_text(_get_child(cd, "identifier"))
            if ident == cm.controller:
                class_decl = cd
                break
        if class_decl is None:
            return self._fallback_path_inference(cm)

        body = _get_child(class_decl, "class_body")
        if body is None:
            return self._fallback_path_inference(cm)

        method_decl = None
        for md in _get_all_children(body, "method_declaration"):
            ident = _get_child(md, "identifier")
            if ident and _node_text(ident) == cm.method_name:
                method_decl = md
                break
        if method_decl is None:
            return self._fallback_path_inference(cm)

        block = _get_child(method_decl, "block")
        if block is None:
            return self._fallback_path_inference(cm)

        injects = controller_service_injects.get(cm.controller, [])
        svc_var_to_class = {inj["var"]: inj["type"] for inj in injects}

        svc_calls: list[tuple[str, str]] = []
        for mi in _iter_all(block, "method_invocation"):
            obj_node = mi.children[0] if mi.children else None
            if obj_node is None:
                continue
            if obj_node.type == "identifier":
                var_name = _node_text(obj_node)
                if var_name in svc_var_to_class:
                    svc_method = ""
                    after_dot = False
                    for c in mi.children:
                        if c.type == ".":
                            after_dot = True
                            continue
                        if after_dot and c.type == "identifier":
                            svc_method = _node_text(c)
                            break
                    if svc_method:
                        svc_class = svc_var_to_class[var_name]
                        svc_calls.append((svc_class, svc_method))

        result_ops: list[dict] = []
        seen = set()

        # ── 增强 1: Controller 参数解析（@RequestBody Entity → Entity 表） ──
        # 当 Controller 直连静态工具类或参数里直接带 Entity 时，从 formal_parameter 里
        # 识别出 Entity 类型，映射到 entity_table_map 的真实表名。
        if not svc_calls:
            ops_via_param = self._trace_via_controller_params(method_decl, cm)
            for op in ops_via_param:
                key = (op["table"], op["operation"])
                if key not in seen:
                    seen.add(key)
                    result_ops.append(op)
                    svc_calls.append(("__param__", "__param__"))  # 标记已命中
        # ── 增强 1 结束 ──

        if not svc_calls:
            return self._fallback_path_inference(cm)

        for svc_class, svc_method in svc_calls:
            if svc_class == "__param__":
                continue  # 参数解析已在上面写入 result_ops
            methods_map = service_methods.get(svc_class, {})
            repo_ops = methods_map.get(svc_method, [])
            if repo_ops:
                for op in repo_ops:
                    key = (op["table"], op["operation"])
                    if key not in seen:
                        seen.add(key)
                        result_ops.append({
                            "table": op["table"],
                            "operation": op["operation"],
                            "via": "controller_service_trace",
                            "evidence": f"{cm.controller}.{cm.method_name} → {svc_class}.{svc_method} → {op['repo']}.{op['method']} → {op['table']}[{op['operation']}]",
                        })
            else:
                for fallback_op in self._fallback_path_inference(cm):
                    key = (fallback_op["table"], fallback_op["operation"])
                    if key not in seen:
                        seen.add(key)
                        result_ops.append(fallback_op)

        if result_ops:
            return result_ops
        return self._fallback_path_inference(cm)

    # ── 增强 1: Controller 参数解析 ──

    def _trace_via_controller_params(
        self, method_decl: Any, cm: ControllerMethod
    ) -> list[dict]:
        """从 Controller 方法参数里提取 Entity 类型，映射到真实表名。

        典型场景：Controller 直连 DAO / 静态工具类 / ServiceImpl 继承的父类 CRUD，
        方法体里没有显式 Service 调用，但入参就是 @RequestBody SomeEntity。
        识别出 Entity → entity_table_map[EntityName] → 真实表名 → HTTP 方法推断操作类型。
        """
        result: list[dict] = []
        formal_params = _get_child(method_decl, "formal_parameters")
        if formal_params is None:
            return result

        has_request_body = False
        entity_types: list[str] = []
        for fp_node in _get_all_children(formal_params, "formal_parameter"):
            # 检查参数注解里有没有 @RequestBody / @Valid / @Validated
            mods = _get_child(fp_node, "modifiers")
            if mods:
                for ann in _iter_all(mods, "annotation"):
                    name = _annotation_name(ann)
                    if name in ("RequestBody", "Valid", "Validated", "ModelAttribute"):
                        has_request_body = True
                    elif name == "PathVariable":
                        pass  # path 变量通常不是完整 Entity
                    elif name == "RequestParam":
                        pass  # 请求参数通常是简单类型

            # 提取参数类型（去掉泛型参数）
            type_node = _get_child(fp_node, "type_identifier")
            if type_node is None:
                type_node = _get_child(fp_node, "generic_type")
                if type_node:
                    type_node = _get_child(type_node, "type_identifier")
            if type_node is None:
                continue
            type_name = _node_text(type_node)
            if type_name in self._entity_table_map:
                entity_types.append(type_name)

        if not entity_types:
            return result

        # op 推断：带 @RequestBody 的 POST/PUT 通常是 INSERT/UPDATE，DELETE 是 DELETE
        op_map = {"GET": "READ", "POST": "INSERT", "PUT": "UPDATE",
                  "PATCH": "UPDATE", "DELETE": "DELETE"}
        op = op_map.get(cm.http_method, "READ")

        for etype in entity_types:
            table = self._entity_table_map[etype]
            result.append({
                "table": table,
                "operation": op,
                "via": "controller_param_trace",
                "evidence": f"{cm.controller}.{cm.method_name} param {etype}→{table} ({op})",
            })

        if result:
            log.debug("    参数解析命中: %s.%s param types=%s tables=%s",
                      cm.controller, cm.method_name, entity_types,
                      [r["table"] for r in result])
        return result

    @staticmethod
    def _fallback_path_inference(cm: ControllerMethod) -> list[dict]:
        """断链时的 path 推断 fallback（与正则版本逻辑一致）。"""
        path = cm.full_path.rstrip("/")
        segments = [s for s in path.split("/") if s and not s.startswith("{")]
        if not segments:
            return []
        resource = segments[-1].lower()
        if resource.endswith("s"):
            table = resource
        else:
            table = resource + "s"

        op_map = {"GET": "READ", "POST": "INSERT", "PUT": "UPDATE",
                  "PATCH": "UPDATE", "DELETE": "DELETE"}
        op = op_map.get(cm.http_method, "READ")

        return [{
            "table": table,
            "operation": op,
            "via": "path_inference",
            "evidence": f"断链 fallback: {cm.http_method} {cm.full_path} → {table}[{op}]",
        }]

    # ── 增强 3: Spring AOP 切面扫描 ──────────────────────────

    def scan_aop_aspects(self) -> dict[str, list[str]]:
        """扫描 @Aspect 类，返回 {aspect_class: [目标Service类名列表]}。

        轻量实现：只匹配最常见的 execution(pointcut) 格式。
        复杂场景（bean()/target()/多个pointcut组合）暂不处理。
        """
        aspect_targets: dict[str, list[str]] = {}
        for fp, (tree, text) in self._cache.items():
            for cd in _iter_all(tree.root_node, "class_declaration"):
                if not _has_annotation(cd, "Aspect"):
                    continue
                cls_name = _node_text(_get_child(cd, "identifier"))
                targets: set[str] = set()

                # 1) 扫描 @Pointcut / @Around / @Before / @After / @AfterReturning / @AfterThrowing
                for md in _get_all_children(_get_child(cd, "class_body"), "method_declaration") or []:
                    for ann in _get_annotations(md):
                        ann_name = _annotation_name(ann)
                        if ann_name not in ("Pointcut", "Around", "Before", "After",
                                            "AfterReturning", "AfterThrowing"):
                            continue
                        # 提取注解参数里的 pointcut 字符串
                        arg = _annotation_arg(ann)
                        if not arg:
                            continue
                        found = self._parse_pointcut(arg)
                        targets.update(found)

                if targets:
                    aspect_targets[cls_name] = list(targets)
                    log.debug("  AOP 切面 %s → %d 个目标 Service: %s",
                              cls_name, len(targets), list(targets)[:5])

        if aspect_targets:
            log.info("  AOP 切面扫描: %d 个切面 → %d 个目标 Service",
                     len(aspect_targets),
                     sum(len(v) for v in aspect_targets.values()))
        return aspect_targets

    def _parse_pointcut(self, pointcut_expr: str) -> list[str]:
        """解析一个 Spring AOP pointcut 字符串，返回涉及的 Service 类短名列表。

        支持: execution(* com.xxx.service.FooService.*(..))
              execution(* *..FooService.*(..))
              within(com.xxx.service.*)
              bean(*Service*)
        """
        targets: list[str] = []
        expr = pointcut_expr.strip().strip("\"'")

        # execution(* pkg..ServiceName.*(..))  —— 提取 ServiceName
        m = re.search(r'execution\s*\(\s*[^(]*\*\s+([\w.$*]+)\.(\w+)\s*\(', expr)
        if m:
            class_part = m.group(1)
            # 取最后一个 . 或 $ 之后的短名
            short = class_part.split(".")[-1].split("$")[-1].strip("*")
            if short and short != "*":
                targets.append(short)

        # within(pkg..ServiceName)
        m = re.search(r'within\s*\(\s*([\w.$*]+)\s*\)', expr)
        if m:
            class_part = m.group(1)
            short = class_part.split(".")[-1].split("$")[-1].strip("*")
            if short and short != "*":
                targets.append(short)

        # bean(*Service*)
        m = re.search(r'bean\s*\(\s*[\'"]?(\*?\w+\*?)[\'"]?\s*\)', expr)
        if m:
            bean_name = m.group(1).strip("*")
            if bean_name and bean_name != "":
                targets.append(bean_name)

        return targets

    # ── 增强 4: FeignClient 扫描 + 远程调用追踪 ─────────────

    def _scan_feign_clients_ast(self) -> dict[str, dict]:
        """扫描 @FeignClient 接口，提取每个方法的 HTTP 映射。

        返回: {
            feign_interface_name: {
                "target_service": "oauth-service",      # @FeignClient.value
                "base_path": "/user",                    # 类上 @RequestMapping
                "methods": {
                    "methodName": {
                        "http_method": "GET",
                        "remote_path": "/user/info"          # 完整路径 = base + method
                    }
                }
            }
        }
        """
        feign_map: dict[str, dict] = {}
        for feign_name, iface_decl in self._feign_cache.items():
            target_service = ""
            base_path = ""

            # 1) 类上 @FeignClient → 拿到 value / contextId
            for ann in _get_annotations(iface_decl):
                aname = _annotation_name(ann)
                if aname == "FeignClient":
                    # 尝试提取 value = "xxx-service" 或 value = ServiceConstants.XXX_SERVICE
                    ann_text = _node_text(ann)
                    # 匹配字符串字面量: value = "xxx"
                    m = re.search(r'value\s*=\s*["\']([^"\']+)["\']', ann_text)
                    if m:
                        target_service = m.group(1)
                    else:
                        # 匹配 ServiceConstants.XXX_SERVICE 这种常量引用
                        m2 = re.search(r'value\s*=\s*(\w+(?:Constants)?\.\w+)', ann_text)
                        if m2:
                            target_service = m2.group(1)
                    # contextId 也可以作为备选
                    if not target_service:
                        m3 = re.search(r'contextId\s*=\s*["\']([^"\']+)["\']', ann_text)
                        if m3:
                            target_service = m3.group(1)
                elif aname == "RequestMapping":
                    base_path = _annotation_arg(ann) or ""

            # 2) 接口方法上的 HTTP 注解
            body = _get_child(iface_decl, "interface_body")
            feign_map[feign_name] = {
                "target_service": target_service or feign_name,
                "base_path": base_path,
                "methods": {},
            }

            if body is None:
                continue

            for method_decl in _get_all_children(body, "method_declaration"):
                mname_node = _get_child(method_decl, "identifier")
                mname = _node_text(mname_node) if mname_node else ""
                if not mname:
                    continue

                http_method = ""
                method_path = ""
                for ann in _get_annotations(method_decl):
                    aname = _annotation_name(ann)
                    if aname in HTTP_METHOD_MAP:
                        http_method = HTTP_METHOD_MAP[aname]
                        method_path = _annotation_arg(ann) or ""
                        break

                if http_method:
                    full = base_path.rstrip("/") + "/" + method_path.strip("/")
                    full = re.sub(r"/{2,}", "/", full)
                    feign_map[feign_name]["methods"][mname] = {
                        "http_method": http_method,
                        "remote_path": full,
                    }

        if feign_map:
            total_methods = sum(len(v["methods"]) for v in feign_map.values())
            log.info("  FeignClient 扫描: %d 个接口 → %d 个远程方法",
                     len(feign_map), total_methods)
        return feign_map

    def scan_remote_calls(
        self, controllers: list[ControllerMethod]
    ) -> dict[str, list[dict]]:
        """追踪每个 Controller 调用了哪些 Feign 客户端方法（跨服务 HTTP 调用）。

        返回: {
            "method_name::full_path": [
                {
                    "feign_client": "RemoteUserService",
                    "feign_method": "getUserById",
                    "http_method": "GET",
                    "remote_path": "/user/{id}",
                    "target_service": "oauth-service",
                    "via": "feign_trace",
                    "evidence": "Controller.method → RemoteUserService.getUserById → GET /user/{id}"
                }
            ]
        }
        """
        feign_map = self._scan_feign_clients_ast()
        if not feign_map:
            return {}

        # 1) 扫描所有类（Controller + Service）里注入的 FeignClient 字段
        feign_injects: dict[str, list[dict]] = {}  # class_name → [{"var": "...", "feign_type": "..."}]

        def _collect_injects_from_class(class_decl: Any) -> list[dict]:
            body = _get_child(class_decl, "class_body")
            if body is None:
                return []
            result = []
            for field in _get_all_children(body, "field_declaration"):
                type_node = _get_child(field, "type_identifier")
                type_name = _node_text(type_node) if type_node else ""
                var_name = self._extract_field_var_name(field)
                if type_name in feign_map and var_name:
                    result.append({"var": var_name, "feign_type": type_name})
            # 构造器注入
            for ctor in _get_all_children(body, "constructor_declaration"):
                params = _get_child(ctor, "formal_parameters")
                if params is None:
                    continue
                for fp in _get_all_children(params, "formal_parameter"):
                    type_node = _get_child(fp, "type_identifier")
                    type_name = _node_text(type_node) if type_node else ""
                    var_name = self._extract_field_var_name(fp)
                    if type_name in feign_map and var_name:
                        result.append({"var": var_name, "feign_type": type_name})
            return result

        for class_decl in self._controller_cache:
            cls_name = _node_text(_get_child(class_decl, "identifier"))
            injects = _collect_injects_from_class(class_decl)
            if injects:
                feign_injects[cls_name] = injects

        for svc_name, class_decl in self._service_cache.items():
            injects = _collect_injects_from_class(class_decl)
            if injects:
                feign_injects[svc_name] = injects

        # 2) 从每个 Controller 方法体里找 feign 调用
        result: dict[str, list[dict]] = {}

        for cm in controllers:
            fp = cm.source_file
            if fp not in self._cache:
                continue
            tree, text = self._cache[fp]
            root = tree.root_node

            class_decl = None
            for cd in _iter_all(root, "class_declaration"):
                ident = _node_text(_get_child(cd, "identifier"))
                if ident == cm.controller:
                    class_decl = cd
                    break
            if class_decl is None:
                continue

            body = _get_child(class_decl, "class_body")
            if body is None:
                continue

            method_decl = None
            for md in _get_all_children(body, "method_declaration"):
                ident = _get_child(md, "identifier")
                if ident and _node_text(ident) == cm.method_name:
                    method_decl = md
                    break
            if method_decl is None:
                continue

            block = _get_child(method_decl, "block")
            if block is None:
                continue

            injects = feign_injects.get(cm.controller, [])
            feign_var_to_type = {inj["var"]: inj["feign_type"] for inj in injects}

            # 额外：从 Service 层追踪 feign 调用（Controller → Service → FeignClient）
            # 先查当前 Controller 调了哪些 Service
            svc_injects = self._scan_controller_svc_injects_for_feign(cm.controller)
            # 把 Service 层注入的 Feign 也合并进来
            for svc_class, svc_feign_injects in svc_injects.items():
                for inj in svc_feign_injects:
                    feign_var_to_type[f"__svc__{svc_class}__{inj['var']}"] = inj["feign_type"]

            calls = self._extract_feign_calls_from_block(block, feign_var_to_type, feign_map)
            if calls:
                key = f"{cm.method_name}::{cm.full_path}"
                result[key] = calls

        if result:
            total = sum(len(v) for v in result.values())
            log.info("  远程调用追踪: %d 个 Controller → %d 个 Feign HTTP 调用",
                     len(result), total)
        return result

    def _scan_controller_svc_injects_for_feign(
        self, controller_class: str
    ) -> dict[str, list[dict]]:
        """辅助方法：找到 Controller 注入的 Service，然后看这些 Service 是否注入了 FeignClient。

        返回: {service_class_name: [{"var": "...", "feign_type": "..."}]}
        """
        # 从 _scan_service_ast 的结果里找 —— 但为了不耦合太紧，这里独立扫
        result: dict[str, list[dict]] = {}
        for svc_name, class_decl in self._service_cache.items():
            body = _get_child(class_decl, "class_body")
            if body is None:
                continue
            for field in _get_all_children(body, "field_declaration"):
                type_node = _get_child(field, "type_identifier")
                type_name = _node_text(type_node) if type_node else ""
                var_name = self._extract_field_var_name(field)
                if type_name in self._feign_cache and var_name:
                    result.setdefault(svc_name, []).append({
                        "var": var_name, "feign_type": type_name,
                    })
        return result

    def _extract_feign_calls_from_block(
        self,
        block: Any,
        feign_var_to_type: dict[str, str],
        feign_map: dict[str, dict],
    ) -> list[dict]:
        """从方法体 block 里提取 FeignClient 方法调用。"""
        calls: list[dict] = []
        seen: set[tuple] = set()

        for mi in _iter_all(block, "method_invocation"):
            obj_node = mi.children[0] if mi.children else None
            if obj_node is None or obj_node.type != "identifier":
                continue
            var_name = _node_text(obj_node)

            # 直接 feign 变量调用
            if var_name not in feign_var_to_type:
                continue

            after_dot = False
            feign_method = ""
            for c in mi.children:
                if c.type == ".":
                    after_dot = True
                    continue
                if after_dot and c.type == "identifier":
                    feign_method = _node_text(c)
                    break

            if not feign_method:
                continue

            feign_type = feign_var_to_type[var_name]
            feign_info = feign_map.get(feign_type, {})
            method_map = feign_info.get("methods", {})
            method_info = method_map.get(feign_method)

            if method_info is None:
                # 这个 feign 方法没映射 HTTP 注解（不是 REST 方法），跳过
                continue

            dedup_key = (feign_type, feign_method, method_info["remote_path"])
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            calls.append({
                "feign_client": feign_type,
                "feign_method": feign_method,
                "http_method": method_info["http_method"],
                "remote_path": method_info["remote_path"],
                "target_service": feign_info.get("target_service", feign_type),
                "via": "feign_trace",
                "evidence": f"{feign_type}.{feign_method} → {method_info['http_method']} {method_info['remote_path']}",
            })

        return calls

    # ── Step 4: Entity 表结构 ──────────────────────────────

    def scan_entities(self) -> list[dict]:
        tables: list[dict] = []

        for fp, (tree, text) in self._cache.items():
            root = tree.root_node
            for class_decl in _iter_all(root, "class_declaration"):
                if not self._is_entity_class(class_decl):
                    continue

                class_name = _node_text(_get_child(class_decl, "identifier"))
                table_name = self._derive_table_name(class_decl, class_name)
                columns, pk_name = self._extract_entity_fields(class_decl)

                tables.append({
                    "name": table_name,
                    "java_class": class_name,
                    "columns": columns,
                    "primary_key": pk_name,
                    "foreign_keys": [],
                    "referenced_by": [],
                    "source": fp,
                })

        log.info("  AST 发现 %d 张表", len(tables))
        return tables

    # ── Entity 识别策略 ──
    _ENTITY_PATH_HINTS = ("domain", "entity", "model", "po")
    _ENTITY_PATH_EXCLUDE_STRONG = (
        "dto", "vo", "query", "form", "request", "response",
        "aspect", "filter", "interceptor",
        "exception", "constant", "enums", "annotation",
        # 通用修复: 安全/框架/配置类路径不可能有数据库 Entity
        "security", "auth", "oauth2", "shiro",
        "config", "configuration", "properties",
        "common", "base", "shared", "support",
        "api", "resource", "openapi", "swagger",
        "event", "events", "domainevent",
    )
    _ENTITY_PATH_EXCLUDE_WEAK = (
        "util", "utils", "generat", "task", "quartz", "core", "framework",
        "manager", "scheduler", "cache", "redis", "mq", "message",
    )
    _ENTITY_CLASS_BLACKLIST = {
        # 框架返回/工具类
        "AjaxResult", "R", "RespVO", "ApiResult", "Result", "Response",
        "PageDomain", "TableDataInfo", "TableSupport", "BaseController",
        "BaseEntity", "TreeEntity", "TreeSelect", "CxSelect", "Ztree",
        "Server", "MetaVo", "RouterVo", "LoginUser", "ExcelResult",
        "SysUserOnline", "Tree",
        # MyBatis Generator 查询条件类（非数据库 Entity）
        "Criteria", "Criterion", "GeneratedCriteria",
    }
    _ENTITY_SUFFIX_BLACKLIST = (
        # 这些后缀结尾的类不是数据库 Entity
        "Example", "Param", "Query", "Request", "Response",
        "Controller", "Service", "ServiceImpl", "Config", "Helper",
        "Util", "Utils", "Aspect", "Filter", "Mapper",
        "Repository", "Dao", "Exception", "Handler",
        "Listener", "Task", "Job", "Adapter",
        "VO", "Vo", "Dto", "DTO", "FORM", "Form",
        # 通用修复: 更多框架/基础设施类后缀
        "EntryPoint", "TokenGranter", "Resource",
        "Provider", "Consumer", "Producer",
        "Interceptor", "Advice", "Advisor",
        "Initializer", "Runner", "Bootstrap",
        "Wrapper", "Builder", "Factory", "Template",
        "Properties", "Constant", "Constants",
    )

    def _is_entity_class(self, class_decl: Any) -> bool:
        """多策略融合判断 Entity 类（按可信度从高到低）。"""
        class_name = _node_text(_get_child(class_decl, "identifier"))
        fp = self._class_to_file.get(class_name, "")

        # ── 策略 0a: 黑名单（类名/后缀级）—— 硬编码排除，不需要路径上下文 ──
        if class_name in self._ENTITY_CLASS_BLACKLIST:
            return False
        if any(class_name.endswith(s) for s in self._ENTITY_SUFFIX_BLACKLIST):
            return False

        # ── 策略 1: JPA / MyBatis-Plus 注解（最高可信度，即使路径命中排除也覆盖）──
        if (_has_annotation(class_decl, "Entity")
                or _has_annotation(class_decl, "Table")
                or _has_annotation(class_decl, "TableName")):
            return True

        # ── 策略 2: Mapper XML resultMap type / Repository 泛型已知（同策略 1，覆盖路径排除）──
        if class_name in self._xml_entity_map:
            return True

        # ── 通用修复: 路径排除只在"无注解、无 XML 证据"时才使用 ──
        fp_lower = fp.replace("\\", "/").lower()
        path_segments = [s for s in fp_lower.split("/") if s]
        # 去掉文件扩展名用于匹配
        path_segments_no_ext = [s.rsplit(".", 1)[0] if "." in s else s for s in path_segments]

        path_has_entity_hint = any(h in path_segments_no_ext for h in self._ENTITY_PATH_HINTS)

        if any(h in path_segments_no_ext for h in self._ENTITY_PATH_EXCLUDE_STRONG):
            return False
        if not path_has_entity_hint and any(h in path_segments_no_ext for h in self._ENTITY_PATH_EXCLUDE_WEAK):
            return False

        # ── 策略 3: 目录路径启发式（仅当 XML 没覆盖时才使用）──
        if path_has_entity_hint and class_name not in self._xml_entity_map:
            return True

        # ── 策略 4: Serializable + 业务前缀 ──
        body_text = _node_text(class_decl)
        if "implements" in body_text and "Serializable" in body_text:
            business_prefixes = ("Sys", "Pms", "Oms", "Cms", "Ums", "Sms", "Tms", "Ems", "Fms",
                                 "Ims", "Jms", "Kms", "Lms", "Mms", "Nms", "Dms", "Cq", "Hrm",
                                 "Wms", "Bms", "Gms")
            if any(class_name.startswith(p) for p in business_prefixes):
                return True

        return False

    def _derive_table_name(self, class_decl: Any, class_name: str, file_text: str = "") -> str:
        """多策略融合推断表名。"""
        # 策略 1: JPA / MyBatis-Plus 注解
        for ann in _get_annotations(class_decl):
            name = _annotation_name(ann)
            if name in ("Table", "TableName"):
                arg = _annotation_arg(ann)
                if arg:
                    return arg

        # 策略 2: Mapper XML resultMap 已知映射
        if class_name in self._xml_entity_map:
            return self._xml_entity_map[class_name]

        # 策略 3: Javadoc 注释提取（RuoYi 风格: * 用户对象 sys_user）
        table_from_doc = self._extract_table_from_javadoc(class_decl)
        if table_from_doc:
            return table_from_doc

        # 策略 4: 类名 → 蛇形复数（驼峰转下划线 + s）
        return self._guess_table_from_entity(class_name)

    @staticmethod
    def _extract_table_from_javadoc(class_decl: Any) -> str:
        """从类上方的 comment 节点提取表名。"""
        # tree-sitter 里 comment 节点在 class_decl 之前或作为 leading comment
        node = class_decl
        # 向前找 comment（tree-sitter 的 comment 在节点列表里不直接挂在 class_decl 下，
        # 但 class_decl.children 里可能有 comment 类型的 child）
        comments = []
        for c in getattr(node, "children", []):
            if c.type in ("line_comment", "block_comment"):
                comments.append(c)
        if not comments:
            # 还有一种情况：comment 作为 node 的 leading trivia
            comments = list(getattr(node, "leading_comments", []))
        for c in comments:
            text = c.text.decode("utf-8", errors="replace") if hasattr(c, "text") else str(c)
            # * 用户对象 sys_user → sys_user
            m = re.search(r'[：:\s]+([a-z][a-z0-9_]+)\s*$', text.strip().lstrip("/*").strip())
            if m:
                candidate = m.group(1)
                # 过滤常见误匹配
                if candidate not in ("author", "since", "version", "date"):
                    return candidate
            # 匹配多行 Javadoc 里的表名
            for tm in re.findall(r'\b([a-z][a-z0-9_]{2,})\b', text):
                if tm not in ("author", "since", "version", "date", "return", "param", "throws"):
                    if "_" in tm or len(tm) > 6:   # 蛇形或较长的大概率是表名
                        return tm
        return ""

    @staticmethod
    def _guess_table_from_entity(entity_name: str) -> str:
        """驼峰实体名 → 蛇形表名。SysUser → sys_user, PmsBrand → pms_brand。"""
        snake = re.sub(r'([A-Z])', r'_\1', entity_name).lower().lstrip("_")
        return snake

    def _extract_entity_fields(
        self, class_decl: Any
    ) -> tuple[list[dict], str]:
        columns: list[dict] = []
        pk_name = "id"

        body = _get_child(class_decl, "class_body")
        if body is None:
            return columns, pk_name

        for field in _get_all_children(body, "field_declaration"):
            field_annotations = _get_annotations(field)
            ann_names = [_annotation_name(a) for a in field_annotations]

            type_node = _get_child(field, "type_identifier") or _get_child(field, "generic_type")
            java_type = _node_text(type_node) if type_node else "Object"

            var_decl = _get_child(field, "variable_declarator")
            if var_decl:
                id_node = _get_child(var_decl, "identifier")
                field_name = _node_text(id_node) if id_node else ""
            else:
                field_name = ""

            if not field_name or field_name in ("serialVersionUID",):
                continue

            is_pk = "Id" in ann_names or "TableId" in ann_names
            is_fk = "ManyToOne" in ann_names or "OneToMany" in ann_names or "ManyToMany" in ann_names
            nullable = True
            for ann in field_annotations:
                aname = _annotation_name(ann)
                if aname == "Column":
                    arg_text = _node_text(ann)
                    if "nullable" in arg_text and "false" in arg_text:
                        nullable = False
                    arg = _annotation_arg(ann)
                    if arg:
                        field_name = arg
                elif aname == "TableField":
                    arg_text = _node_text(ann)
                    if "nullable" in arg_text and "false" in arg_text:
                        nullable = False
                    arg = _annotation_arg(ann)
                    if arg:
                        field_name = arg
                elif aname == "TableId":
                    arg = _annotation_arg(ann)
                    if arg:
                        field_name = arg

            short = java_type.split("<")[0].split(".")[-1]
            sql_type = self._java_to_sql(short)

            if is_pk:
                pk_name = field_name

            columns.append({
                "name": field_name,
                "type": sql_type,
                "java_type": java_type,
                "pk": is_pk,
                "fk": is_fk,
                "nullable": nullable,
                "annotations": ann_names,
            })

        return columns, pk_name

    @staticmethod
    def _java_to_sql(java_type: str) -> str:
        mapping = {
            "String": "VARCHAR(255)", "Integer": "INT", "Long": "BIGINT",
            "int": "INT", "long": "BIGINT", "Double": "DOUBLE",
            "Float": "FLOAT", "BigDecimal": "DECIMAL(10,2)",
            "Boolean": "BOOLEAN", "boolean": "BOOLEAN",
            "LocalDate": "DATE", "LocalDateTime": "DATETIME",
            "Date": "DATETIME", "UUID": "CHAR(36)",
            "byte": "TINYINT",
        }
        return mapping.get(java_type, "VARCHAR(255)")
