#!/usr/bin/env python3
"""api-interface-detector v5 — Spring Boot 源码 → api_registry.json 知识库。

用法:
    python detector.py --backend <project_root> --output <out_dir> [--focus <glob>]

核心步骤:
    Step 0: Evidence Contract 审计
    Step 1: DB 配置识别
    Step 2: Controller 接口扫描（全量 or 定向）
    Step 3: DB 操作推断（Controller→Service→Repository）
    Step 4: Entity 表结构 + FK 链
    Step 5: 鉴权 + Auto-login 发现
    Step 6: OpenAPI 3.0 Spec 生成
    Step 7: 完整性自检
"""
from __future__ import annotations

import argparse
import glob as glob_mod
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("detector")

# 环境依赖校验：bootstrap 位于 api-test-pipeline/（编排层），子项目单独运行也引用之。
try:
    _root = Path(__file__).resolve().parent.parent.parent  # API 根
    sys.path.insert(0, str(_root / "api-test-pipeline"))
    from bootstrap import ensure_deps
    if not ensure_deps(optional=["tree_sitter", "tree_sitter_java"]):
        log.error("核心依赖缺失且自动安装失败，请手动安装：pip install PyYAML")
        sys.exit(3)
except ImportError:
    log.error("bootstrap 缺失，无法校验依赖；请确认 api-test-pipeline 包含 bootstrap.py")

# 与 api-impact-analyzer 共享的链路规则（单一事实来源）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from flow_rules import (  # noqa: E402
    collect_body_fields,
    collect_interface_params,
    entity_from_path,
    fields_match,
    is_resource_identity,
    is_same_entity,
    normalize_field,
    singularize,
    plural_of,
    types_compatible,
    wilson_lower_bound,
)


HTTP_METHOD_MAP = {
    "GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT",
    "DeleteMapping": "DELETE", "PatchMapping": "PATCH", "RequestMapping": None,
}

# Spring MediaType 常量 → MIME 字符串（解析 @PostMapping(consumes = ...) 用）
_MEDIA_TYPE_CONSTANTS = {
    "APPLICATION_JSON_VALUE": "application/json",
    "APPLICATION_XML_VALUE": "application/xml",
    "APPLICATION_FORM_URLENCODED_VALUE": "application/x-www-form-urlencoded",
    "MULTIPART_FORM_DATA_VALUE": "multipart/form-data",
    "TEXT_PLAIN_VALUE": "text/plain",
    "TEXT_XML_VALUE": "text/xml",
    "APPLICATION_OCTET_STREAM_VALUE": "application/octet-stream",
}

# Spring 标准 Mapping 的元注解继承链（用于识别项目自定义注解如 @AnonymousPostMapping）
_SPRING_MAPPING_HIERARCHY: dict[str, str] = {
    "GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT",
    "DeleteMapping": "DELETE", "PatchMapping": "PATCH",
    # 只要注解继承 RequestMapping 但没有明确的 method 限制 → None（需读 RequestMethod）
}


def discover_custom_mapping_annotations(
    java_files: list[str],
) -> tuple[dict[str, str], set[str]]:
    """通用函数：扫描项目中的 Java 源文件，发现所有自定义的 Mapping 注解。

    一个"自定义 Mapping 注解"满足：
      1. 注解名以 Mapping 结尾但不在 HTTP_METHOD_MAP 标准集合中（如 @AnonymousPostMapping）
      2. 它的 @interface 定义上有元注解继承自 Spring 的 @RequestMapping / @GetMapping 等
         （通过 @AliasFor(annotation = RequestMapping.class) 或直接 @GetMapping 元注解）

    同时识别哪些自定义 Mapping 注解带有"免鉴权"语义（注解自身带 @PermitAll、
    或命名暗示匿名访问如 Anonymous/Public/PermitAll/NoAuth/Inner 等）。

    返回: ({ "AnonymousPostMapping": "POST", ... }, {"AnonymousPostMapping", ... })
         第一元素: 注解名 → HTTP method 映射
         第二元素: 免鉴权注解名集合
    """
    custom_map: dict[str, str] = {}
    permit_annos: set[str] = set()
    standard = set(HTTP_METHOD_MAP.keys()) | {"RequestMapping"}

    # 命名暗示"免鉴权"的关键词（通用中英文缩写）
    PERMIT_KEYWORDS = (
        "Anonymous", "PermitAll", "Public", "NoAuth", "NoLogin",
        "SkipAuth", "SkipLogin", "Free", "Guest", "Unauth",
        "UnLogged", "Inner", "Internal",  # 内部微服务间免鉴权调用
        "Open", "Expose", "WithoutAuth",
    )

    for fp in java_files:
        text = read_file(fp)
        # 匹配 public @interface XxxMapping { ... } 定义
        for ann_def in re.finditer(
            r'@interface\s+(\w+Mapping)\b\s*\{', text
        ):
            ann_name = ann_def.group(1)
            if ann_name in standard or ann_name in custom_map:
                continue

            # 向上找到注解定义上方的元注解区域（扩大范围到 2000 字符，
            # 确保能覆盖注释块 + @Target + @Retention + @Documented + 组合元注解链）
            start = max(0, ann_def.start() - 2000)
            meta_region = text[start:ann_def.start()]

            # 检查元注解链中是否有 Spring 标准 Mapping
            resolved_method: str | None = None

            # 模式 1: 直接元注解 @GetMapping / @PostMapping 等（Spring 组合注解风格）
            for std_name, std_method in _SPRING_MAPPING_HIERARCHY.items():
                if re.search(r'@' + std_name + r'\b', meta_region):
                    resolved_method = std_method
                    break

            # 模式 2: @RequestMapping(method = RequestMethod.POST)
            if resolved_method is None:
                rm = re.search(
                    r'@RequestMapping\s*\(\s*(?:value\s*=\s*)?method\s*=\s*(?:RequestMethod\.)?(\w+)',
                    meta_region
                )
                if rm:
                    method_val = rm.group(1).upper()
                    if method_val in ("GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"):
                        resolved_method = method_val

            # 模式 3: 没有显式 method 参数但有 @AliasFor 指向 RequestMapping 的 method 属性
            if resolved_method is None and "@AliasFor" in meta_region and "RequestMapping" in meta_region:
                resolved_method = None  # RequestMapping 子类，运行时解析

            if resolved_method is not None or "@RequestMapping" in meta_region or any(
                f"@{std}" in meta_region for std in _SPRING_MAPPING_HIERARCHY
            ):
                custom_map[ann_name] = resolved_method

                # ── 判断该注解是否暗示免鉴权 ──
                # 1. 元注解链里是否有 @PermitAll / @AnonymousAccess
                if re.search(r'@\w*(?:PermitAll|AnonymousAccess)\b', meta_region):
                    permit_annos.add(ann_name)
                # 2. 注解名本身含暗示性关键词
                elif any(kw.lower() in ann_name.lower() for kw in PERMIT_KEYWORDS):
                    permit_annos.add(ann_name)

    return custom_map, permit_annos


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


EXCEPTION_STATUS_MAP: dict[str, int] = {
    "org.springframework.dao.EntityNotFoundException": 404,
    "org.springframework.dao.DataIntegrityViolationException": 409,
    "org.springframework.dao.OptimisticLockingFailureException": 409,
    "org.springframework.web.bind.MethodArgumentNotValidException": 400,
    "org.springframework.web.bind.MissingServletRequestParameterException": 400,
    "org.springframework.web.bind.MissingPathVariableException": 400,
    "org.springframework.web.bind.ServletRequestBindingException": 400,
    "org.springframework.web.method.annotation.MethodArgumentTypeMismatchException": 400,
    "org.springframework.web.HttpRequestMethodNotSupportedException": 405,
    "org.springframework.web.HttpMediaTypeNotSupportedException": 415,
    "org.springframework.web.HttpMediaTypeNotAcceptableException": 406,
    "org.springframework.web.servlet.NoHandlerFoundException": 404,
    "org.springframework.validation.BindException": 400,
    "org.springframework.web.bind.MissingRequestHeaderException": 400,
    "org.springframework.security.access.AccessDeniedException": 403,
    "org.springframework.security.core.AuthenticationException": 401,
    "javax.validation.ConstraintViolationException": 400,
    "javax.validation.ValidationException": 400,
    "org.hibernate.exception.ConstraintViolationException": 409,
    "org.apache.shiro.authz.AuthorizationException": 403,
    "org.apache.shiro.authc.AuthenticationException": 401,
    "org.apache.shiro.authc.IncorrectCredentialsException": 401,
    "java.net.SocketTimeoutException": 504,
    "java.sql.SQLIntegrityConstraintViolationException": 409,
}

HTTP_STATUS_CODE_MAP: dict[str, int] = {
    "OK": 200, "CREATED": 201, "ACCEPTED": 202, "NO_CONTENT": 204,
    "MOVED_PERMANENTLY": 301, "FOUND": 302,
    "BAD_REQUEST": 400, "UNAUTHORIZED": 401, "FORBIDDEN": 403, "NOT_FOUND": 404,
    "METHOD_NOT_ALLOWED": 405, "NOT_ACCEPTABLE": 406, "UNSUPPORTED_MEDIA_TYPE": 415,
    "INTERNAL_SERVER_ERROR": 500, "NOT_IMPLEMENTED": 501, "BAD_GATEWAY": 502,
    "SERVICE_UNAVAILABLE": 503, "GATEWAY_TIMEOUT": 504,
}


# ── 数据类 ──────────────────────────────────────────────────────────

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
    location: str = ""
    source_file: str = ""
    profiles: list[str] = field(default_factory=lambda: ["*"])
    conditional: bool = False
    condition_expression: str = ""
    permissions: list[str] = field(default_factory=list)
    roles: list[str] = field(default_factory=list)
    annotation_sources: list[str] = field(default_factory=list)  # 注解来源: ["Controller.method", "Service.method"]


# ── 工具函数 ──────────────────────────────────────────────────────────

def read_file(fp: str) -> str:
    try:
        with open(fp, encoding="utf-8-sig", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


def _find_project_root(start: str) -> str | None:
    """从 start 向上逐级查找最顶层的 Maven/Gradle 项目根目录。"""
    marker_files = ("pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")
    cur = os.path.abspath(start)
    deepest_root = None
    seen = set()
    while cur and cur not in seen:
        seen.add(cur)
        if any(os.path.exists(os.path.join(cur, m)) for m in marker_files):
            deepest_root = cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return deepest_root


# 构建产物/依赖目录名：逐层过滤（不可能是 Java 包名）
_ALWAYS_SKIP_DIRS = {"target", "build", ".git", ".idea", "__pycache__", ".mvn", ".gradle", "node_modules"}


def _detect_all_java_roots(root: str) -> list[str]:
    """检测 Maven/Gradle 多模块项目，返回所有包含 src/main/java 的根目录列表。"""
    roots: list[str] = []
    seen = set()

    def _add(p: str):
        p_norm = os.path.normpath(p)
        if p_norm not in seen and os.path.isdir(p_norm):
            seen.add(p_norm)
            roots.append(p_norm)

    _add(root)
    project_root = _find_project_root(root)
    if project_root:
        # 拆成两类：
        #   ALWAYS_SKIP: 每一层都过滤（构建产物目录名，不可能是 Java 包名）
        #   TOPLEVEL_SKIP: 只过滤项目根目录下的模块名（不能在深层过滤，否则会误杀
        #                  正常 Java 包路径如 cn.com.mfish.demo）
        ALWAYS_SKIP = _ALWAYS_SKIP_DIRS
        TOPLEVEL_SKIP = {"demo", "example", "sample", "starter", "sandbox"}
        for dirpath, dirnames, _ in os.walk(project_root):
            depth = os.path.relpath(dirpath, project_root).count(os.sep)
            dirnames[:] = [d for d in dirnames if d not in ALWAYS_SKIP]
            if depth == 0:
                dirnames[:] = [d for d in dirnames if d not in TOPLEVEL_SKIP]
            src_main_java = os.path.join(dirpath, "src", "main", "java")
            if os.path.isdir(src_main_java):
                _add(src_main_java)
    return roots


def _glob_mapper_xmls(root: str) -> list[str]:
    """扫描 src/main/resources/mapper 下的 MyBatis XML（排除 target/build/.git 等）。"""
    xmls: list[str] = []
    roots = _detect_all_java_roots(root)
    seen = set()
    for r in roots:
        rsrc = r.replace("src" + os.sep + "main" + os.sep + "java", "src" + os.sep + "main" + os.sep + "resources")
        for dirpath, dirnames, filenames in os.walk(rsrc):
            # 资源目录同样只过滤构建产物；demo/example 等包路径在 resources 里不常见
            # 但保持安全起见，只用 ALWAYS_SKIP 类
            dirnames[:] = [d for d in dirnames if d not in ("target", "build", ".git", ".idea", "node_modules")]
            for fn in filenames:
                if fn.endswith(".xml") and ("Mapper" in fn or "Repository" in fn or "mapper" in dirpath.lower()):
                    fp = os.path.join(dirpath, fn)
                    if fp not in seen:
                        seen.add(fp)
                        xmls.append(fp)
    return xmls


def glob_java_files(root: str, focus_files: list[str] | None = None) -> list[str]:
    if focus_files:
        files = []
        for pat in focus_files:
            full_pat = os.path.join(root, pat) if not os.path.isabs(pat) else pat
            matched = glob_mod.glob(full_pat, recursive=True)
            for m in matched:
                if m.endswith(".java") and m not in files:
                    files.append(m)
        return files
    out: list[str] = []
    seen = set()
    scan_roots = _detect_all_java_roots(root)
    for scan_root in scan_roots:
        if not os.path.isdir(scan_root):
            continue
        for dirpath, dirnames, filenames in os.walk(scan_root):
            dirnames[:] = [d for d in dirnames if d not in ("target", "build", ".git", ".idea", "__pycache__")]
            for fn in filenames:
                if fn.endswith(".java"):
                    fp = os.path.join(dirpath, fn)
                    if fp not in seen:
                        seen.add(fp)
                        out.append(fp)
    return out


def extract_annotation_value(text: str, annotation: str) -> str:
    """从 `@Xxx("val")` 或 `@Xxx(value="val")` 或 `@Xxx(path="val")` 提取第一个字符串值。"""
    pat = rf"@{annotation}\s*\(\s*(?:value\s*=\s*)?\"([^\"]*)\""
    m = re.search(pat, text)
    if m:
        return m.group(1).strip()
    pat2 = rf"@{annotation}\s*\("
    if re.search(pat2, text):
        return ""
    return ""


def extract_annotation_values(text: str, annotation: str) -> list[str]:
    """提取注解中所有字符串值，包括数组形式。"""
    pat = rf"@{annotation}\s*\(([^)]*)\)"
    m = re.search(pat, text, re.DOTALL)
    if not m:
        return []
    args = m.group(1)
    return re.findall(r'"([^"]*)"', args)


def extract_param_name(signature: str, idx: int) -> str | None:
    """从方法签名提取第 idx 个参数名（Java 字节码可能丢失参数名，但源码可读）。"""
    params_match = re.search(r"\(([^)]+)\)", signature)
    if not params_match:
        return None
    params = params_match.group(1).split(",")
    if idx >= len(params):
        return None
    tokens = params[idx].strip().split()
    return tokens[-1] if tokens else None


def resolve_java_type(java_type: str) -> str:
    """简化 Java 类型 → schema 类型。"""
    base = java_type.replace("<", "[").replace(">", "]").split("[")[0].strip()
    if base in JAVA_TYPE_MAP:
        return JAVA_TYPE_MAP[base]
    return base.lower() if base else "object"


def guess_table_from_entity(entity_name: str) -> str:
    """简单 Entity 名 → 表名（驼峰转下划线复数）。"""
    snake = re.sub(r"([A-Z])", r"_\1", entity_name).lower().lstrip("_")
    return snake


# ── Step 1: DB 配置 ──────────────────────────────────────────────────

def scan_db_config(backend_path: str) -> dict:
    result = {
        "db_type": "MySQL", "db_name": "", "port": 3306,
        "spring_boot_version": "", "permit_all_patterns": [],
        "server_port": 8080, "context_path": "", "active_profile": "default",
        "config_profiles": {},
    }

    pattern = re.compile(r"application(?:-(\w+))?\.(yml|yaml|properties)$", re.IGNORECASE)
    all_configs: dict[str, str] = {}
    for dirpath, _, filenames in os.walk(backend_path):
        for fn in filenames:
            m = pattern.match(fn)
            if m:
                profile = m.group(1) or "default"
                fp = os.path.join(dirpath, fn)
                all_configs[profile] = fp

    if "default" not in all_configs and all_configs:
        first = sorted(all_configs.keys())[0]
        result["active_profile"] = first

    for profile, fp in all_configs.items():
        text = read_file(fp)
        cfg = {"db_type": "MySQL", "db_name": "", "port": 3306}
        is_props = fp.endswith(".properties")
        if is_props:
            db_cfg = _parse_properties(text)
        else:
            db_cfg = _parse_yml_db(text)
        cfg.update(db_cfg)

        for line in text.splitlines():
            line = line.strip()
            port_m = re.match(r"(?:server\.port|port)\s*[:=]\s*['\"]?(\d+)", line)
            if port_m:
                cfg["server_port"] = int(port_m.group(1))
            ctx_m = re.match(r"server\.servlet\.context-path\s*[:=]\s*['\"]?([^'\"]+)", line)
            if not ctx_m:
                ctx_m = re.match(r"context-path\s*[:=]\s*['\"]?([^'\"]+)", line)
            if ctx_m:
                cfg["context_path"] = ctx_m.group(1).rstrip("/")
            # 请求体/上传大小上限（multipart 配置），用于判定 N7_001（请求体过大）
            # 是否可被服务端确定性拒绝。若未配置，则"过大"不被服务端拒绝，规则不适用。
            max_size_m = re.match(
                r"spring\.servlet\.multipart\.(max-request-size|max-file-size)\s*[:=]\s*['\"]?([^'\"\s]+)",
                line)
            if max_size_m:
                cfg["multipart_max_size"] = max_size_m.group(2)
            # spring.profiles.active 可以出现在任何 profile 文件里（虽然规范上只在 default）
            active_m = re.match(r"spring\.profiles\.active\s*[:=]\s*['\"]?(\w+)", line)
            if active_m:
                result["active_profile"] = active_m.group(1)

        # 第二轮：识别 YAML 嵌套缩进格式
        #   profiles:
        #     active: druid
        lines = text.splitlines()
        for i in range(len(lines) - 1):
            cur = lines[i].rstrip()
            nxt = lines[i + 1].strip()
            # 前一行是 "profiles:"（可能带缩进）
            if re.match(r"^\s*profiles\s*:\s*$", cur):
                am = re.match(r"active\s*[:=]\s*['\"]?(\w+)", nxt)
                if am:
                    result["active_profile"] = am.group(1)
                    break

        result["config_profiles"][profile] = cfg

    # --- 用 active_profile 或第一个有 DB 信息的 profile 填充主字段 ---
    active = result["active_profile"]
    active_cfg = result["config_profiles"].get(active, {})

    # 定义"有有效 DB 信息"：必须有 db_name 或 db_type 不是默认 MySQL
    _has_valid_db = lambda c: bool(c.get("db_name")) or (bool(c.get("db_type")) and c.get("db_type") != "MySQL")

    if _has_valid_db(active_cfg):
        # active_profile 本身有有效 DB 信息 → 直接用
        result.update(active_cfg)
    else:
        # active_profile 没有有效 DB 信息 → fallback 找其他 profile
        fallback_order = list(dict.fromkeys(["default", active] + list(result["config_profiles"].keys())))
        used = False
        for fb in fallback_order:
            fb_cfg = result["config_profiles"].get(fb, {})
            if _has_valid_db(fb_cfg):
                result.update(fb_cfg)
                used = True
                break
        if not used:
            # 最后兜底：随便取一个有 server_port 的（保证 server_port 不会丢）
            for fb_cfg in result["config_profiles"].values():
                if fb_cfg.get("server_port"):
                    result.update(fb_cfg)
                    break

        # server_port / context_path 兜底：如果当前 result 里没有，从任何 profile 里抄一个过来
        if not result.get("server_port"):
            for fb_cfg in result["config_profiles"].values():
                if fb_cfg.get("server_port"):
                    result["server_port"] = fb_cfg["server_port"]
                    break
        if not result.get("context_path"):
            for fb_cfg in result["config_profiles"].values():
                if fb_cfg.get("context_path"):
                    result["context_path"] = fb_cfg["context_path"]
                    break

    pom = os.path.join(backend_path, "pom.xml")
    if os.path.isfile(pom):
        pom_text = read_file(pom)
        # 通用修复: 多种 Spring Boot 版本解析模式
        # 模式 1: parent section 里的 spring-boot-starter-parent
        m1 = re.search(
            r'<parent>\s*<groupId>[\w.]+</groupId>\s*'
            r'<artifactId>spring-boot-starter-parent</artifactId>\s*'
            r'<version>([^<]+)</version>', pom_text, re.DOTALL
        )
        # 模式 2: <properties><spring-boot.version>x.y.z</spring-boot.version>
        m2 = re.search(
            r'<properties>.*?<spring-boot\.version[^>]*>([^<]+)', pom_text, re.DOTALL
        )
        # 模式 3: 原有的 <spring-boot...version> 模式
        m3 = re.search(r"<spring-boot[^>]*version[^>]*>([^<]+)", pom_text)
        # 模式 4: dependencyManagement 里的 spring-boot-starter-parent 版本
        m4 = re.search(
            r'spring-boot-starter-parent[^<]*<artifactId>.*?</artifactId>\s*<version>([^<]+)</version>',
            pom_text, re.DOTALL
        )
        for m in (m1, m2, m3, m4):
            if m:
                result["spring_boot_version"] = m.group(1).strip()
                break

    log.info("  发现 %d 个 profile 配置，默认 active=%s", len(result["config_profiles"]), result["active_profile"])
    return result


def _parse_properties(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip(); v = v.strip()
        if "spring.datasource.url" in k:
            url = v
            if "mysql" in url.lower(): out["db_type"] = "MySQL"
            elif "postgres" in url.lower(): out["db_type"] = "PostgreSQL"
            elif "sqlite" in url.lower(): out["db_type"] = "SQLite"
            elif "oracle" in url.lower(): out["db_type"] = "Oracle"
            m = re.search(r"/([^/?]+)\?", url)
            if m: out["db_name"] = m.group(1)
            m = re.search(r":(\d+)", url)
            if m: out["port"] = int(m.group(1))
    return out


def _parse_yml_db(text: str) -> dict:
    """递归匹配 YAML 中所有层级的 url: 字段（支持 druid / nacos / spring.datasource 等嵌套路径）。"""
    out = {}
    # 1) 先匹配所有可能的 URL 字段：key 包含 url / jdbcUrl / datasourceUrl，值含 jdbc:
    all_urls = re.findall(
        r"(?:jdbc[_.])?url\s*[:=]\s*['\"]?(jdbc:[^'\"\s]+)",
        text, re.IGNORECASE
    )
    if not all_urls:
        # 退而求其次：匹配所有 url: 后面跟着 jdbc: 的行（处理嵌套缩进 YAML）
        all_urls = re.findall(r"url\s*:\s*(jdbc:[^\s'\"]+)", text, re.IGNORECASE)
    # 如果还没有，匹配 druid / mysql 等特定前缀
    if not all_urls:
        for line in text.splitlines():
            m = re.search(r"url\s*[:=]\s*['\"]?(jdbc:[^'\"\s]+)", line, re.IGNORECASE)
            if m:
                all_urls.append(m.group(1))

    # 从多个 URL 里选一个（优先 JDBC）
    url = all_urls[0] if all_urls else ""
    if url:
        url_lower = url.lower()
        if "mysql" in url_lower: out["db_type"] = "MySQL"
        elif "postgres" in url_lower or "postgresql" in url_lower: out["db_type"] = "PostgreSQL"
        elif "sqlite" in url_lower: out["db_type"] = "SQLite"
        elif "oracle" in url_lower: out["db_type"] = "Oracle"
        elif "mariadb" in url_lower: out["db_type"] = "MariaDB"
        # 从 jdbc:mysql://host:port/dbname?params 解析
        m = re.search(r"jdbc:[a-z]+://[^/]+/([^?&/]+)", url, re.IGNORECASE)
        if m and m.group(1) not in ("", "null"):
            db_name = m.group(1)
            # 处理 Spring 属性占位符 ${VAR:default} → 提取 default
            ph_match = re.match(r"\$\{[^}]*:([^}]+)\}", db_name)
            if ph_match:
                db_name = ph_match.group(1)
            out["db_name"] = db_name
        else:
            # 退而求其次：找最后一段路径
            m2 = re.search(r"/([^/?&\s]+)\?", url)
            if m2: out["db_name"] = m2.group(1)
        m = re.search(r":(\d+)/", url)
        if m: out["port"] = int(m.group(1))

    # 2) 补充：从 spring.datasource.username 之类补充
    if not out.get("db_name"):
        m = re.search(r"username\s*[:=]\s*['\"]?(\w+)", text)
        if m:
            # 有些项目用 username 暗示 db 名（不可靠，仅作 fallback）
            pass

    return out


# ── Step 2: Controller 扫描 ──────────────────────────────────────────

_PROFILE_RE = re.compile(r"@Profile\s*\(\s*value\s*=\s*\{?\s*['\"]([^'\"]+)['\"]\s*\}?\s*\)")
_PROFILE_RE_MULTI = re.compile(r"@Profile\s*\(\s*(?:value\s*=\s*)?\{([^}]+)\}\s*\)")
_COND_PROP_RE = re.compile(r"@ConditionalOnProperty\s*\(\s*name\s*=\s*['\"]([^'\"]+)['\"]")


def _extract_profiles(text: str) -> list[str]:
    """从类或方法源码块提取 @Profile 值。"""
    m = _PROFILE_RE_MULTI.search(text)
    if m:
        parts = [p.strip().strip("'\"") for p in m.group(1).split(",")]
        return [p for p in parts if p]
    m = _PROFILE_RE.search(text)
    if m:
        return [m.group(1)]
    return ["*"]


def _extract_conditional(text: str) -> tuple[bool, str]:
    m = _COND_PROP_RE.search(text)
    if m:
        return True, m.group(1)
    return False, ""


def scan_controllers(java_files: list[str]) -> tuple[list[ControllerMethod], dict[str, str]]:
    methods: list[ControllerMethod] = []
    controller_file_map: dict[str, str] = {}

    # ── 通用修复：动态发现项目自定义 Mapping 注解（如 @AnonymousPostMapping） ──
    custom_map, permit_annos = discover_custom_mapping_annotations(java_files)
    if custom_map:
        log.info("    发现 %d 个自定义 Mapping 注解: %s", len(custom_map), ", ".join(custom_map.keys()))
        if permit_annos:
            log.info("    其中 %d 个暗示免鉴权: %s", len(permit_annos), ", ".join(permit_annos))
    merged_map = {**HTTP_METHOD_MAP, **custom_map} if custom_map else HTTP_METHOD_MAP

    for fp in java_files:
        text = read_file(fp)
        if "@RestController" not in text and "@Controller" not in text:
            continue
        controller_path = extract_annotation_value(text, "RequestMapping")
        if not controller_path:
            controller_path = "/"
        else:
            controller_path = "/" + controller_path.strip("/")
        class_name = re.search(r"class\s+(\w+)", text)
        if not class_name:
            continue
        controller = class_name.group(1)
        controller_file_map[controller] = fp
        class_profiles = _extract_profiles(text)
        class_conditional, class_cond_expr = _extract_conditional(text)
        for meth in _extract_mapping_methods(text, mapping_map=merged_map):
            combined_path = controller_path.rstrip("/") + "/" + meth["path"].lstrip("/")
            combined_path = re.sub(r"/{2,}", "/", combined_path)
            if len(combined_path) > 1:
                combined_path = combined_path.rstrip("/")
            loc_rel = os.path.basename(os.path.dirname(fp)) + "/" + os.path.basename(fp)
            meth_profiles = meth.get("_profiles") or class_profiles
            meth_cond = meth.get("_conditional", class_conditional)
            meth_cond_expr = meth.get("_condition_expression", class_cond_expr)
            cm = ControllerMethod(
                controller=controller,
                controller_path=controller_path,
                method_name=meth["method_name"],
                http_method=meth["http_method"],
                path=meth["path"],
                full_path=combined_path,
                line=meth["line"],
                description=meth.get("description", ""),
                body_type=meth.get("body_type", ""),
                body_is_dto=meth.get("body_is_dto", False),
                consumes=meth.get("consumes", []) or [],
                path_params=meth.get("path_params", []),
                query_params=meth.get("query_params", []),
                file_params=meth.get("file_params", []) or [],
                auth_required=meth.get("auth_required", True),
                returns_async=meth.get("returns_async", False),
                returns_entity=meth.get("returns_entity", ""),
                location=loc_rel,
                source_file=fp,
                profiles=meth_profiles,
                conditional=meth_cond,
                condition_expression=meth_cond_expr,
            )
            methods.append(cm)
    return methods, controller_file_map


def _extract_consumes_regex(ann_text: str) -> list[str]:
    """正则提取 Mapping 注解的 consumes（字符串字面量或 MediaType 常量）。"""
    m = re.search(r"consumes\s*=\s*(\{[^}]*\}|\"[^\"]*\"|[A-Za-z_][\w.]*)", ann_text or "")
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


def _extract_mapping_methods(text: str, mapping_map: dict[str, str] | None = None) -> list[dict]:
    results = []
    lines = text.splitlines()
    i = 0
    pending_mapping = None
    pending_auth = None
    mmap = mapping_map or HTTP_METHOD_MAP
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        for ann, hmethod in mmap.items():
            if stripped.startswith(f"@{ann}"):
                path_val = extract_annotation_value(stripped, ann)
                lines_val = extract_annotation_values(stripped, ann)
                all_vals = re.findall(r'"([^"]*)"', stripped)
                # 数组路径（@GetMapping({"/", "/{userId}"})）展开为多个接口，而不是只取第一个
                raw_paths = lines_val or ([path_val] if path_val else (all_vals[:1] or [""]))
                deduped_paths: list[str] = []
                for rp in raw_paths:
                    normalized = "/" + rp.strip("/")
                    if normalized not in deduped_paths:
                        deduped_paths.append(normalized)
                real_method = hmethod
                if hmethod is None:
                    method_vals = re.findall(r"RequestMethod\.(\w+)", stripped)
                    if method_vals:
                        real_method = method_vals[0]
                pending_mapping = {
                    "http_method": real_method,
                    "paths": deduped_paths or ["/"],
                    "path": (deduped_paths or ["/"])[0],
                    "method_name": "",
                    "line": i + 1,
                    "consumes": _extract_consumes_regex(stripped),
                }
                break
        if pending_mapping:
            j = i + 1
            while j < len(lines) and (lines[j].strip().startswith("@") or not lines[j].strip()):
                if lines[j].strip().startswith("@PreAuthorize") or lines[j].strip().startswith("@Secured") or lines[j].strip().startswith("@RolesAllowed"):
                    pending_mapping["auth_required"] = True
                j += 1
            context_line = stripped
            method_line_idx = i
            m = re.search(r"(?:public|private|protected)\s+(?:\w+<)?([\w\[\],\s<>?]+?)(?:>\s+|\s+)(\w+)\s*\(([^)]*)\)", context_line)
            if not m and j < len(lines):
                context_line = lines[j]
                method_line_idx = j
                m = re.search(r"(?:public|private|protected)\s+(?:\w+<)?([\w\[\],\s<>?]+?)(?:>\s+|\s+)(\w+)\s*\(([^)]*)\)", lines[j])
            if m:
                return_type = m.group(1).strip()
                method_name = m.group(2)
                signature = m.group(3)
                pending_mapping["method_name"] = method_name
                pending_mapping["line"] = i + 1
                pending_mapping["returns_entity"] = return_type
                pending_mapping["returns_async"] = any(kw in return_type for kw in ("CompletableFuture", "DeferredResult", "Callable", "Flux", "Mono"))
                path_params, query_params, file_params, body_type, body_is_dto = _parse_signature(signature, lines[method_line_idx:method_line_idx+3])
                pending_mapping["path_params"] = path_params
                pending_mapping["query_params"] = query_params
                pending_mapping["file_params"] = file_params
                pending_mapping["body_type"] = body_type
                pending_mapping["body_is_dto"] = body_is_dto
                # 一个方法映射多个路径时逐个产出，避免接口被静默丢弃
                for mapped_path in pending_mapping.get("paths", [pending_mapping["path"]]):
                    item = dict(pending_mapping)
                    item["path"] = mapped_path
                    results.append(item)
            pending_mapping = None
        i += 1
    return results


def _parse_signature(signature: str, context_lines: list[str]) -> tuple[list[FieldInfo], list[FieldInfo], str, bool]:
    """正则 fallback 版参数解析（tree-sitter 不可用时使用）。

    逻辑与 ast_scanner._parse_formal_params 保持一致:
      - @PathVariable → path_params
      - @RequestParam → query_params  ⚠️ 原 bug: 错误 append 到 path_params（已修复）
      - @RequestBody  → body
      - @ModelAttribute → body（显式表单绑定 POJO）
      - 无注解 + 复杂类型 → 隐式 ModelAttribute → body
      - 无注解 + 简单类型 → query_params
    """
    path_params, query_params = [], []
    file_params: list[FieldInfo] = []
    body_type = ""
    body_is_dto = False
    params = [p.strip() for p in signature.split(",") if p.strip()]
    idx = 0

    _SPRING_SPECIAL = {
        "Model", "ModelMap", "RedirectAttributes", "HttpServletRequest",
        "HttpServletResponse", "MultipartHttpServletRequest",
        "BindingResult", "Errors", "SessionStatus", "UriComponentsBuilder",
        "Principal", "Locale", "TimeZone", "InputStream", "OutputStream",
        "Reader", "Writer",
    }

    for p in params:
        annotations = re.findall(r"@(\w+)(?:\s*\([^)]*\))?", p)
        type_match = re.search(r"@\w+(?:\([^)]*\))?\s+([\w<>,\[\]\s]+?)(?:\s+\w+$)", p)
        if not type_match:
            type_match = re.search(r"([\w<>,\[\]\s]+?)\s+(\w+)$", p)
        if not type_match:
            idx += 1
            continue
        java_type = type_match.group(1).strip()
        short_type = java_type.split("<")[0].split(".")[-1].strip()
        pname_match = re.search(r"(\w+)$", p)
        pname = pname_match.group(1) if pname_match else f"param{idx}"

        is_path = "PathVariable" in annotations
        is_query = "RequestParam" in annotations
        is_body = "RequestBody" in annotations
        is_model_attr = "ModelAttribute" in annotations

        is_complex_type = (
            bool(re.match(r"^[A-Z]\w+", short_type))
            and short_type not in JAVA_TYPE_MAP
        )
        is_spring_special = short_type in _SPRING_SPECIAL
        is_file_param = short_type in ("MultipartFile", "Part") or \
            any(t in short_type for t in ("MultipartFile", "Part"))

        if is_file_param:
            file_params.append(FieldInfo(name=pname, type="file", required=True, source="file"))
        elif is_path:
            path_params.append(FieldInfo(name=pname, type=resolve_java_type(java_type), required=True, source="path"))
        elif is_query:
            # P4-x: @RequestParam 必填判定需同时考虑 defaultValue —— Spring 对带
            # defaultValue 的参数自动填充默认值，缺失时不会拒绝，因此不是"必填"。
            # 仅当显式 required=false 或声明了 defaultValue 时标记为非必填。
            has_default = bool(re.search(r"defaultValue\s*=", p))
            required = (
                "@RequestParam(required=false)" not in p
                and "@RequestParam\\(required = false\\)" not in p
                and not has_default
            )
            # ★ BUG FIX: 原代码错误地 append 到 path_params，应改为 query_params
            query_params.append(FieldInfo(name=pname, type=resolve_java_type(java_type), required=required, source="query"))
        elif is_body:
            body_type = java_type
            body_is_dto = is_complex_type
        elif is_model_attr:
            body_type = java_type
            body_is_dto = is_complex_type
        elif is_spring_special:
            pass  # Spring MVC 特殊类型跳过
        elif is_complex_type:
            # 隐式 ModelAttribute — RuoYi 框架模式
            body_type = java_type
            body_is_dto = True
        else:
            # 无注解 + 简单类型 → query param
            query_params.append(FieldInfo(name=pname, type=resolve_java_type(java_type), required=False, source="query"))
        idx += 1
    return path_params, query_params, file_params, body_type, body_is_dto


# ── P3-1: 递归 DTO 继承链解析 ──────────────────────────────────────

# 响应包装类型（不含实际业务数据的容器）
_RESPONSE_WRAPPERS = frozenset({
    "ResponseEntity", "Response", "Result", "R", "AjaxResult", "ApiResult",
    "PageResult", "PageData", "TableDataInfo", "CommonResult",
    "HttpEntity", "Resource", "ResponseDto", "RespVO", "Resp",
})

# 容器/集合类型（需要提取其元素类型）
_CONTAINER_TYPES = frozenset({
    "List", "Set", "Collection", "Iterable", "Stream",
    "Page", "IPage", "Slice", "Chunk",  # 分页
    "Future", "CompletableFuture",  # 异步
    "Mono", "Flux",  # Reactor
    "DeferredResult", "Callable",  # Spring MVC 异步
})


def _extract_inner_generic(type_str: str) -> str:
    """从泛型包装中提取内部 DTO 类型。

    例子:
      ResponseEntity<SysUser>     → SysUser
      Page<JwtUserDto>            → JwtUserDto
      List<ColumnInfo>            → ColumnInfo
      Mono<ResponseEntity<R>>     → R
      JwtUserDto                  → None (无泛型包装)
    """
    if not type_str:
        return ""
    # 去掉 fully-qualified prefix: java.util.List<X> → List<X>
    short = re.sub(r"^[\w.]+\.", "", type_str.strip())

    # 循环剥离外层泛型壳
    current = short
    for _ in range(5):  # 最多 5 层
        m = re.match(r"(\w+)\s*<(.+)>\s*$", current)
        if not m:
            break
        outer = m.group(1)
        inner = m.group(2)
        if outer in _RESPONSE_WRAPPERS or outer in _CONTAINER_TYPES:
            current = inner
        else:
            break

    # 处理嵌套泛型中的第一个参数：Map<K,V> 取 V
    m2 = re.match(r"\w+\s*<([^,<>]+)(?:,.+)?>\s*$", current)
    if m2:
        current = m2.group(1).strip()

    # 如果是基础类型或 java.lang 包类型，返回空
    if current in JAVA_TYPE_MAP:
        return ""
    if current.startswith("java.") or current.startswith("javax."):
        return ""

    return current


def _parse_nested_class_fields(nested_body: str) -> list[dict]:
    """P0-3: 解析嵌套静态类的字段（用于数组元素结构，如 OrderItemRequest）。"""
    _ann = r"@\w+(?:\s*\((?:[^()]*|\([^()]*\))*\))?"
    field_re = re.compile(
        rf"(?:{_ann}\s+)*"
        r"(?:(?:public|private|protected)\s+|@\w+\s+)*"
        r"(?:static\s+|final\s+)*"
        r"([\w<>,\[\]\.? ]+?)\s+(\w+)\s*(?:=\s*[^;]+)?\s*;"
    )
    fields: list[dict] = []
    for m in field_re.finditer(nested_body):
        annotations_str = ""
        for am in re.finditer(
            r"@(\w+(?:\s*\((?:[^()]*|\([^()]*\))*\))?)",
            nested_body[max(0, m.start() - 200):m.start()],
        ):
            annotations_str += " @" + am.group(1)
        jtype = m.group(1).strip()
        fname = m.group(2).strip()
        if fname in ("class", "interface", "enum") or jtype in ("return", "new"):
            continue
        jtype_clean = re.sub(r"<.*>", "", jtype).strip()
        nested_field = {
            "name": fname,
            "json_name": fname,
            "type": resolve_java_type(jtype_clean),
            "required": bool(re.search(r"@NotNull|@NotBlank|@NotEmpty", annotations_str)),
            "ignored": bool(re.search(r"@JsonIgnore\b", annotations_str)),
            "inherited_from": None,
            "source": "dto_field",
        }
        # Z3：仅 @NotBlank/@NotEmpty 的字段才存在"空串被拒"分支（@NotNull 允许空串）
        if re.search(r"@NotBlank\b", annotations_str):
            nested_field["blank_constraint"] = "not_blank"
        elif re.search(r"@NotEmpty\b", annotations_str):
            nested_field["blank_constraint"] = "not_empty"
        fields.append(nested_field)
    return fields


def _extract_enum_constants(type_name: str, java_files: list[str]) -> list[str]:
    """P4-y: 提取自定义枚举类的常量值（如 enum ProductStatus { ON_SALE, OFF_SALE }）。"""
    tname = type_name.split(".")[-1]
    for fp in java_files:
        try:
            with open(fp, encoding="utf-8", errors="ignore") as f:
                text = f.read()
        except OSError:
            continue
        m = re.search(rf"enum\s+{re.escape(tname)}\b[^{{]*\{{(.*?)\}}", text, re.DOTALL)
        if not m:
            continue
        body = m.group(1)
        # 枚举常量：大写标识符（可带构造参数，如 SUCCESS(200,"x")）
        consts = re.findall(r'\b([A-Z][A-Z0-9_]*)\s*(?:\(|,|\})', body)
        # 也捕获无括号形式
        consts += re.findall(r'\b([A-Z][A-Z0-9_]*)\b(?=\s*(?:,|;|\}))', body)
        # 去重保序，过滤掉类内非常量大写标识符（如 enum 方法名）
        seen: list[str] = []
        for c in consts:
            if c not in seen:
                seen.append(c)
        return seen
    return []


def _resolve_dto_fields(dto_class: str, java_files: list[str],
                        _cache: dict[str, list[dict]] | None = None,
                        _seen: set[str] | None = None,
                        _depth: int = 0) -> list[dict]:
    """递归查找 DTO 类的所有字段（含父类继承链 + Jackson 注解处理）。

    返回 list[dict] 每个字段: {name, type, required, source, inherited_from, json_name, ignored}
    """
    if _cache is None:
        _cache = {}
    if _seen is None:
        _seen = set()
    if dto_class in _cache:
        return _cache[dto_class]
    if _depth > 5 or dto_class in _seen:
        return []
    _seen.add(dto_class)

    result: list[dict] = []
    class_text = ""
    class_path = None

    for fp in java_files:
        try:
            with open(fp, encoding="utf-8", errors="ignore") as f:
                text = f.read()
        except OSError:
            continue
        pat = rf"class\s+{re.escape(dto_class)}\b"
        if re.search(pat, text):
            class_text = text
            class_path = fp
            break

    if not class_text:
        _cache[dto_class] = []
        return []

    extends_match = re.search(
        rf"class\s+{re.escape(dto_class)}\s*(?:<[^>]*>)?\s*extends\s+(\w[\w<>,\s]*?)[\{{\s]",
        class_text
    )
    parent_class = None
    if extends_match:
        parent_raw = extends_match.group(1).strip()
        parent_class = re.sub(r"<.*>", "", parent_raw).strip()
        parent_class = parent_class.split(".")[-1]
        if parent_class and parent_class not in JAVA_TYPE_MAP:
            parent_fields = _resolve_dto_fields(
                parent_class, java_files, _cache, _seen, _depth + 1
            )
            for pf in parent_fields:
                pf.setdefault("inherited_from", parent_class)
                result.append(pf)

    class_body_match = re.search(
        rf"class\s+{re.escape(dto_class)}\s*(?:<[^>]*>)?(?:\s+extends\s+[\w<>,\s]+)?(?:\s+implements\s+[\w<>,\s]+)?\s*\{{(.+?)\n\}}",
        class_text, re.DOTALL
    )
    if class_body_match:
        body = class_body_match.group(1)
        # P0-3: 嵌套静态类（如 OrderCreateRequest.OrderItemRequest）的字段属于数组元素，
        # 不能平铺到外层 body，否则会生成 {addressId, productId, quantity, items:[...]} 的错误结构。
        # 这里先剥离嵌套类定义，再单独解析并挂到对应数组字段的 item_fields 上。
        nested_bodies: dict[str, str] = {}
        for nm in re.finditer(
            r"(?:public|private|protected)?\s*static\s+(?:final\s+)?class\s+(\w+)[^{]*\{",
            body,
        ):
            nname = nm.group(1)
            start = nm.end()
            depth = 1
            i = start
            while i < len(body) and depth > 0:
                if body[i] == "{":
                    depth += 1
                elif body[i] == "}":
                    depth -= 1
                i += 1
            nested_bodies[nname] = body[start:i - 1]
        for nname, nbody in nested_bodies.items():
            body = body.replace(nbody, "")
        body = re.sub(
            r"(?:public|private|protected)?\s*static\s+(?:final\s+)?class\s+\w+[^{]*\{\s*\}",
            "", body,
        )
        # P0-1: 注解值可能含嵌套括号（如 @Pattern(regexp="^(?=.*[A-Za-z])...")），
        # 用 (?:[^()]*|\([^()]*\))* 支持一层嵌套，避免 password 等字段被漏解析。
        _ann = r"@\w+(?:\s*\((?:[^()]*|\([^()]*\))*\))?"
        field_re = re.compile(
            rf"(?:{_ann}\s+)*"
            r"(?:(?:public|private|protected)\s+|@\w+\s+)*"
            r"(?:static\s+|final\s+)*"
            r"([\w<>,\[\]\.? ]+?)\s+(\w+)\s*(?:=\s*[^;]+)?\s*;"
        )
        for m in field_re.finditer(body):
            annotations_str = ""
            for am in re.finditer(r"@(\w+(?:\s*\((?:[^()]*|\([^()]*\))*\))?)", body[max(0, m.start() - 200):m.start()]):
                annotations_str += " @" + am.group(1)
            jtype = m.group(1).strip()
            fname = m.group(2).strip()

            if fname in ("class", "interface", "enum"):
                continue
            if jtype in ("return", "new"):
                continue

            is_ignored = bool(re.search(r"@JsonIgnore\b", annotations_str))
            json_prop = re.search(r'@JsonProperty\s*\(\s*"([^"]+)"', annotations_str)
            json_name = json_prop.group(1) if json_prop else fname

            jtype_clean = re.sub(r"<.*>", "", jtype).strip()
            resolved = resolve_java_type(jtype_clean)
            required = False
            if re.search(r"@NotNull|@NotBlank|@NotEmpty|@Column\s*\([^)]*nullable\s*=\s*false", annotations_str):
                required = True

            field = {
                "name": fname,
                "json_name": json_name,
                "type": resolved,
                "required": required,
                "ignored": is_ignored,
                "inherited_from": None,
                "source": "dto_field",
            }
            # Z3：区分「必填且不接受空串」（@NotBlank/@NotEmpty）与仅 @NotNull（允许空串），
            # 供 neg_modeler 生成 N1_004「字段存在但值为空串/空白串」变体。
            # 仅在确有该注解时输出，其余字段产物字节不变。
            if re.search(r"@NotBlank\b", annotations_str):
                field["blank_constraint"] = "not_blank"
            elif re.search(r"@NotEmpty\b", annotations_str):
                field["blank_constraint"] = "not_empty"
            # P4-y: 若字段类型是自定义枚举类（非 Java 内建类型），提取其常量值，
            # 供 modeler 生成合法枚举值（如 ProductStatus 的 ON_SALE/OFF_SALE）。
            if resolved not in JAVA_TYPE_MAP.values() and resolved not in (
                    "string", "integer", "int", "long", "number", "boolean", "bool",
                    "float", "double", "array", "list", "object", "map", "date", "datetime"):
                enum_consts = _extract_enum_constants(jtype_clean, java_files)
                if enum_consts:
                    field["enum_values"] = enum_consts
            result.append(field)

        # P0-3: 数组字段若元素类型是嵌套静态类，把嵌套类字段挂到 item_fields
        for fld in result:
            if fld.get("type") != "array":
                continue
            elem_type = ""
            # 从原始字段声明中取泛型元素类型
            decl = re.search(
                rf"([\w<>,\[\]\. ]+?)\s+{re.escape(fld['name'])}\s*(?:=[^;]+)?;",
                body,
            )
            if decl:
                gm = re.search(r"<\s*([\w\.]+)\s*>", decl.group(1))
                if gm:
                    elem_type = gm.group(1).split(".")[-1]
            if elem_type and elem_type in nested_bodies:
                item_fields = _parse_nested_class_fields(nested_bodies[elem_type])
                if item_fields:
                    fld["item_fields"] = item_fields

    _cache[dto_class] = result
    return result


# ── 阶段4（4.3）：RBCTest OC（Observation-Confirmation）响应体约束挖掘 ──
# Observation 阶段：从 DTO 字段的 Bean Validation 注解提取候选约束。
# Confirmation 阶段：用规则引擎二次确认（仅保留可判定成立的约束），
# 可选 LLM（--llm-confirm）做语义级确认，未接入时纯规则确认。
# 产出注入 api_registry.json 的 response.constraints，供 assertion_engine 生成更准断言。

_BEAN_VALIDATION_CONSTRAINTS = {
    "@NotNull": "not_null",
    "@NotBlank": "not_blank",
    "@NotEmpty": "not_empty",
    "@Email": "email",
    "@Positive": "positive",
    "@PositiveOrZero": "positive_or_zero",
    "@Negative": "negative",
    "@NegativeOrZero": "negative_or_zero",
    "@Size": "size",
    "@Length": "length",
    "@Min": "min",
    "@Max": "max",
    "@DecimalMin": "decimal_min",
    "@DecimalMax": "decimal_max",
    "@Pattern": "pattern",
    "@Past": "past",
    "@Future": "future",
    "@PastOrPresent": "past_or_present",
    "@FutureOrPresent": "future_or_present",
}


def _field_constraint_annotations(field_block: str) -> list[tuple[str, str]]:
    """从单个字段声明块提取 Bean Validation 注解 -> (kind, raw_annotation)。

    raw_annotation 保留参数（如 size/min/max/regexp），供 Confirmation 阶段判定。
    """
    found: list[tuple[str, str]] = []
    for ann in re.finditer(
        r"@(\w+)\s*(\((?:[^()]*|\([^()]*\))*\))?", field_block
    ):
        ann_name = ann.group(1)
        kind = _BEAN_VALIDATION_CONSTRAINTS.get("@" + ann_name)
        if kind:
            found.append((kind, ann.group(0)))
    return found


def _extract_response_constraints(
    dto_class: str, java_files: list[str],
    _seen: set[str] | None = None, _depth: int = 0,
) -> list[dict]:
    """4.3 Observation 阶段：从响应 DTO 提取字段约束候选。

    返回 list[{"field": json_name, "constraints": [{"kind", "raw", "params", "source"}], "confirmed": bool}]
    """
    if _seen is None:
        _seen = set()
    if _depth > 5 or dto_class in _seen:
        return []
    _seen.add(dto_class)
    for fp in java_files:
        try:
            text = open(fp, encoding="utf-8", errors="ignore").read()
        except OSError:
            continue
        if not re.search(rf"class\s+{re.escape(dto_class)}\b", text):
            continue
        # 提取类体（含字段声明 + 注解）
        m = re.search(
            rf"class\s+{re.escape(dto_class)}\s*(?:<[^>]*>)?[^{{]*\{{(.+?)\n\}}",
            text, re.DOTALL,
        )
        if not m:
            return []
        body = m.group(1)
        result: list[dict] = []
        # 每个字段：以分号结束的声明块（含前置注解）
        for fm in re.finditer(
            r"((?:@\w+\s*(?:\([^)]*\))?\s*)+)?"      # 前置注解（可能多个）
            r"((?:public|private|protected)\s+)?"
            r"((?:static\s+|final\s+)*)"
            r"([\w<>,\[\]\.? ]+?)\s+(\w+)\s*(?:=\s*[^;]+)?\s*;",
            body,
        ):
            ann_block = fm.group(1) or ""
            jtype = fm.group(4).strip()
            fname = fm.group(5).strip()
            if fname in ("class", "interface", "enum") or jtype in ("return", "new"):
                continue
            constraints = _field_constraint_annotations(ann_block)
            if not constraints:
                continue
            json_name = fname
            jp = re.search(r'@JsonProperty\s*\(\s*"([^"]+)"', ann_block)
            if jp:
                json_name = jp.group(1)
            result.append({
                "field": json_name,
                "constraints": [
                    {
                        "kind": kind,
                        "raw": raw,
                        "params": _parse_annotation_params(raw),
                        "source": "bean_validation",
                    }
                    for kind, raw in constraints
                ],
                "confirmed": False,
            })
        return result
    return []


def _parse_annotation_params(raw: str) -> dict:
    """解析注解参数（@Size(min=1,max=20) / @Pattern(regexp="...")）为 dict。"""
    params: dict = {}
    m = re.search(r"\((.*)\)", raw, re.DOTALL)
    if not m:
        return params
    for pm in re.finditer(r"(\w+)\s*=\s*([\"']?)(.*?)\2(?:\s*,\s*|$)", m.group(1)):
        key, val = pm.group(1), pm.group(3).strip()
        params[key] = val.strip('"').strip("'")
    return params


def _confirm_response_constraints(
    candidates: list[dict], api_desc: str = "",
    use_llm: bool = False, llm_confirm_fn=None,
) -> list[dict]:
    """4.3 Confirmation 阶段：二次确认候选约束。

    规则引擎确认：字段存在且约束可判定（非空参数或非纯默认值）。
    可选 LLM（use_llm）用 llm_confirm_fn(candidates, api_desc) 做语义确认；
    LLM 失败/未接入时回退规则确认（不阻断流水线）。
    """
    confirmed: list[dict] = []
    for cand in candidates:
        field = cand.get("field", "")
        constrs = []
        for c in cand.get("constraints", []):
            kind = c.get("kind", "")
            params = c.get("params", {}) or {}
            # Confirmation 规则：要求参数可判定（有 min/max/regexp/email 等具体值）
            if kind in ("not_null", "not_blank", "not_empty"):
                constrs.append({**c, "confirmed": True, "confidence": "high"})
            elif kind in ("size", "length") and (params.get("min") is not None or params.get("max") is not None):
                constrs.append({**c, "confirmed": True, "confidence": "high"})
            elif kind in ("min", "max", "decimal_min", "decimal_max") and params:
                constrs.append({**c, "confirmed": True, "confidence": "high"})
            elif kind == "pattern" and params.get("regexp"):
                constrs.append({**c, "confirmed": True, "confidence": "high"})
            elif kind in ("email", "positive", "positive_or_zero", "negative", "negative_or_zero",
                          "past", "future", "past_or_present", "future_or_present"):
                constrs.append({**c, "confirmed": True, "confidence": "medium"})
            # 其余无参数约束 → 规则判定不可信，不确认（过滤虚假约束）
        if constrs:
            confirmed.append({**cand, "constraints": constrs, "confirmed": True})
    # 可选 LLM 语义确认（叠加，不替代规则确认）
    if use_llm and llm_confirm_fn:
        try:
            llm_extra = llm_confirm_fn(confirmed, api_desc)
            if isinstance(llm_extra, list):
                for extra in llm_extra:
                    if extra.get("field") and extra.get("confirmed"):
                        confirmed.append(extra)
        except Exception as exc:
            # LLM 不可用 → 回退规则确认（不阻断），但留下原因便于排查
            log.debug("LLM 语义确认失败，回退规则确认: %s", exc)
    return confirmed


_SQL_TABLE_RE = re.compile(
    r"""\b(?:from|join|into|update)\s+([a-zA-Z_][a-zA-Z0-9_]*)""",
    re.IGNORECASE,
)
_XML_SQL_TAG_RE = re.compile(
    r"""<(select|insert|update|delete)\b([^>]*)>(.*?)</\1>""",
    re.DOTALL | re.IGNORECASE,
)
_XML_ID_RE = re.compile(r"""\bid\s*=\s*["'](\w+)["']""", re.IGNORECASE)
_XML_NAMESPACE_RE = re.compile(r"""namespace\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def scan_mapper_xmls(xml_files: list[str]) -> dict[str, list[dict]]:
    """解析 MyBatis Mapper XML，返回 {mapper_interface_name: [{name, operation, table, via}]}。"""
    result: dict[str, list[dict]] = {}
    total_sql = 0
    for fp in xml_files:
        text = read_file(fp)
        if not text or "</mapper>" not in text:
            continue
        ns_m = _XML_NAMESPACE_RE.search(text)
        full_ns = ns_m.group(1) if ns_m else ""
        mapper_name = full_ns.rsplit(".", 1)[-1] if full_ns else os.path.basename(fp).replace(".xml", "")

        methods: list[dict] = []
        for tag, attrs, body in _XML_SQL_TAG_RE.findall(text):
            method_id_m = _XML_ID_RE.search(attrs)
            if not method_id_m:
                continue
            method_id = method_id_m.group(1)
            op_tag = tag.lower()
            operation_map = {"select": "READ", "insert": "INSERT", "update": "UPDATE", "delete": "DELETE"}
            operation = operation_map.get(op_tag, "READ")

            tables = _SQL_TABLE_RE.findall(body)
            table = ""
            for t in tables:
                tl = t.lower()
                if tl not in ("select", "where", "on", "and", "or", "set", "values", "from", "join"):
                    table = t
                    break
            if not table and tables:
                table = tables[0]

            methods.append({
                "name": method_id,
                "operation": operation,
                "table": table,
                "via": "mapper_xml",
            })
            total_sql += 1

        if methods:
            result[mapper_name] = methods

    log.info("    Mapper XML: %d 文件 → %d 条 SQL 语句 (%d 个 mapper)", len(xml_files), total_sql, len(result))
    return result


def parse_resultmaps_from_xmls(xml_files: list[str]) -> dict[str, dict]:
    """
    从 MyBatis Mapper XML 的 <resultMap> 里解析列结构。
    返回 {table_name: {"columns": [...], "primary_keys": [...], "foreign_keys": [...]}}。

    resultMap 里不直接包含表名，需要从同文件的 <select/insert/update/delete> SQL 里
    的 FROM/INTO/UPDATE 推断对应的表名；或者通过实体类名 → 表名推断。
    """
    resultmap_tables: dict[str, dict] = {}

    for fp in xml_files:
        text = read_file(fp)
        if not text or "<resultMap" not in text:
            continue

        # 先从同文件的 SQL 语句里收集表名
        tables_in_file = set()
        for tag, attrs, body in _XML_SQL_TAG_RE.findall(text):
            for t in _SQL_TABLE_RE.findall(body):
                tl = t.lower()
                if tl and tl not in ("select", "where", "on", "and", "or", "set", "values",
                                     "from", "join", "insert", "into", "update", "delete",
                                     "a", "b", "c", "d", "e", "u", "t", "r"):
                    tables_in_file.add(tl)

        # 逐个 resultMap 解析
        # <resultMap ...> ... </resultMap>（支持跨行）
        import re as _re
        resultmap_re = _re.compile(r"<resultMap\b([^>]*)>(.*?)</resultMap>", _re.DOTALL | _re.IGNORECASE)
        for rm_match in resultmap_re.finditer(text):
            rm_attrs = rm_match.group(1)
            rm_body = rm_match.group(2)

            # 提取 type 属性（实体类）
            type_m = _re.search(r'type\s*=\s*["\']?([\w$.]+)', rm_attrs, _re.IGNORECASE)
            entity_name = type_m.group(1) if type_m else ""
            entity_short = entity_name.rsplit(".", 1)[-1] if entity_name else ""

            # 推断表名：优先从同文件 SQL 里取（第一个非关联表），否则用实体类转蛇形
            table_name = ""
            for t in tables_in_file:
                # 简单启发式：resultMap 里的主键 column 包含表名前缀的那个
                # 或者同文件里只有一个主表
                table_name = t
                break
            if not table_name and entity_short:
                table_name = guess_table_from_entity(entity_short)
            if not table_name:
                continue

            # 解析列：<id> 和 <result>
            columns: list[dict] = []
            primary_keys: list[str] = []
            foreign_keys: list[str] = []

            # <id ... column="xxx" property="yyy" />
            for id_m in _re.finditer(r"<id\b([^/]*?)/>", rm_body, _re.IGNORECASE):
                id_attrs = id_m.group(1)
                col_m = _re.search(r'column\s*=\s*["\']([^"\']+)["\']', id_attrs, _re.IGNORECASE)
                prop_m = _re.search(r'property\s*=\s*["\']([^"\']+)["\']', id_attrs, _re.IGNORECASE)
                col_name = col_m.group(1) if col_m else ""
                prop_name = prop_m.group(1) if prop_m else col_name
                if col_name:
                    columns.append({"name": col_name, "property": prop_name, "pk": True, "fk": False})
                    primary_keys.append(col_name)

            # <result ... column="xxx" property="yyy" />
            for res_m in _re.finditer(r"<result\b([^/]*?)/>", rm_body, _re.IGNORECASE):
                res_attrs = res_m.group(1)
                col_m = _re.search(r'column\s*=\s*["\']([^"\']+)["\']', res_attrs, _re.IGNORECASE)
                prop_m = _re.search(r'property\s*=\s*["\']([^"\']+)["\']', res_attrs, _re.IGNORECASE)
                col_name = col_m.group(1) if col_m else ""
                prop_name = prop_m.group(1) if prop_m else col_name
                if col_name:
                    # 外键启发式：property 以 Id 结尾且 column 以 _id 结尾
                    is_fk = (prop_name.endswith("Id") or prop_name.endswith("_id")) and col_name.endswith("_id")
                    columns.append({"name": col_name, "property": prop_name, "pk": False, "fk": is_fk})
                    if is_fk:
                        foreign_keys.append(col_name)

            # <association ... column="xxx" /> — 外键候选
            for assoc_m in _re.finditer(r"<association\b([^>]*?)/>", rm_body, _re.IGNORECASE):
                assoc_attrs = assoc_m.group(1)
                col_m = _re.search(r'column\s*=\s*["\']([^"\']+)["\']', assoc_attrs, _re.IGNORECASE)
                if col_m:
                    fk_col = col_m.group(1)
                    if fk_col not in foreign_keys:
                        foreign_keys.append(fk_col)
                    # 加列（如果 result 里没覆盖）
                    if not any(c["name"] == fk_col for c in columns):
                        columns.append({"name": fk_col, "property": fk_col, "pk": False, "fk": True})

            if columns and table_name:
                existing = resultmap_tables.get(table_name)
                if existing:
                    # 合并去重
                    existing_cols = {c["name"]: c for c in existing.get("columns", [])}
                    for c in columns:
                        if c["name"] not in existing_cols:
                            existing_cols[c["name"]] = c
                    existing["columns"] = list(existing_cols.values())
                    existing["primary_keys"] = list(set(existing.get("primary_keys", []) + primary_keys))
                    existing["foreign_keys"] = list(set(existing.get("foreign_keys", []) + foreign_keys))
                else:
                    resultmap_tables[table_name] = {
                        "columns": columns,
                        "primary_keys": primary_keys,
                        "foreign_keys": foreign_keys,
                    }

    return resultmap_tables


def infer_db_ops(controllers: list[ControllerMethod], java_files: list[str],
                 controller_file_map: dict[str, str],
                 xml_mapper_data: dict[str, list[dict]] | None = None) -> dict[str, list[dict]]:
    """遍历源码推断 Controller→Service→Repository→表+操作。返回 {method_name: [{table, operation, via}]}。"""
    log.info("    3.1 扫描 Repository 方法 → 表映射")
    repo_methods = _scan_repo_methods(java_files)

    if xml_mapper_data:
        xml_method_count = 0
        xml_override = 0
        for mapper_name, methods in xml_mapper_data.items():
            existing = repo_methods.get(mapper_name, [])
            existing_ids = {m["name"] for m in existing}
            for m in methods:
                if m["name"] in existing_ids:
                    if m.get("table"):
                        for em in existing:
                            if em["name"] == m["name"]:
                                if em.get("table") != m["table"]:
                                    em["table"] = m["table"]
                                    xml_override += 1
                                break
                else:
                    existing.append(m)
                    xml_method_count += 1
            repo_methods[mapper_name] = existing
            repo_methods["__tables__"] = repo_methods.get("__tables__", []) + [
                m["table"] for m in methods if m["table"]
            ]
        log.info("    3.1b Mapper XML 合并: +%d 新方法, %d 表名覆盖", xml_method_count, xml_override)

    log.info("    3.2 扫 Service: 方法体 → repo 调用")
    services, service_file_map = _scan_service_methods(java_files, repo_methods)

    log.info("    3.3 扫 Controller 注入的 Service 变量")
    controller_service_injects = _scan_controller_service_injects(java_files)

    repo_var_to_class = _build_repo_var_class_map(services)

    total_trace, total_fallback = 0, 0
    result: dict[str, list[dict]] = {}
    for cm in controllers:
        ops = _trace_controller_db_ops(
            cm, repo_methods, services,
            controller_service_injects, repo_var_to_class,
        )
        if ops:
            key = f"{cm.method_name}::{cm.full_path}"
            result[key] = ops
            for op in ops:
                if op.get("via") == "controller_service_trace":
                    total_trace += 1
                else:
                    total_fallback += 1
    log.info("      追踪成功 via trace: %d, fallback via path_inference: %d", total_trace, total_fallback)
    return result


def _build_entity_table_map(java_files: list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for fp in java_files:
        text = read_file(fp)
        entity_match = re.search(r"class\s+(\w+)", text)
        if not entity_match:
            continue
        ename = entity_match.group(1)
        tname = extract_annotation_value(text, "TableName")
        if not tname:
            tm = re.search(r"@Table\s*\(\s*name\s*=\s*\"(\w+)\"", text)
            if tm:
                tname = tm.group(1)
        if tname:
            mapping[ename] = tname
    return mapping


def _scan_repo_methods(java_files: list[str]) -> dict[str, list[dict]]:
    repos: dict[str, list[dict]] = {}
    entity_table_map = _build_entity_table_map(java_files)

    # ── P1-B: 收集 @MapperScan 注册的包前缀 ──
    mapper_scan_packages: list[str] = []
    for fp in java_files:
        text = read_file(fp)
        for ms in re.finditer(r'@MapperScan\s*\(\s*(?:basePackages\s*=\s*)?\{?\s*([^}@\n]+?)\s*\}?\s*\)', text):
            for pkg in re.findall(r'"([^"]+)"', ms.group(1)):
                mapper_scan_packages.append(pkg.strip())
        # 也支持单个字符串参数
        for ms in re.finditer(r'@MapperScan\s*\(\s*["\']([^"\']+)["\']\s*\)', text):
            mapper_scan_packages.append(ms.group(1).strip())

    for fp in java_files:
        text = read_file(fp)

        # 基础条件：有明确注解/继承
        is_repo = (
            "@Repository" in text
            or "@Mapper" in text
            or "@Dao" in text
            or re.search(r"extends\s+\w*(?:Repository|Mapper|Dao)\w*\s*<", text)
            or re.search(r"extends\s+\w*(?:Repository|Mapper|Dao)\w*\b", text)
            or re.search(r"extends\s+\w*(?:Service|ServiceImpl)\w*\s*<", text)
            or re.search(r"(?:interface|class)\s+\w*(?:Mapper|Repository|Dao)\w*\b", text)
        )

        # P1-B 补充：如果类名以 Mapper/Repository/Dao 结尾，且有 @MapperScan 注册的包路径前缀 → 也是 repo
        if not is_repo and mapper_scan_packages:
            full_ns_match = re.search(r"package\s+([\w.]+)\s*;", text)
            if full_ns_match:
                full_pkg = full_ns_match.group(1)
                for scanned_pkg in mapper_scan_packages:
                    if full_pkg.startswith(scanned_pkg.rstrip(".")):
                        class_m = re.search(r"(?:interface|class)\s+(\w*(?:Mapper|Repository|Dao)\w*)\b", text)
                        if class_m:
                            is_repo = True
                            break

        if not is_repo:
            continue
        table_hint = ""
        table_match = re.search(r"@Table\s*\(\s*name\s*=\s*\"(\w+)\"", text)
        if table_match:
            table_hint = table_match.group(1)
        if not table_hint:
            tbn_match = re.search(r'@TableName\s*\(\s*"([^"]+)"\s*\)', text)
            if tbn_match:
                table_hint = tbn_match.group(1)
        entity_match = re.search(r"extends\s+\w*(?:Jpa|Crud|Mongo|Elasticsearch|Base|IService|ServiceImpl|Mapper|Repository|Dao)\w*\s*<\s*(\w+)\s*[,>]", text)
        if not entity_match:
            entity_match = re.search(r"(\w+)\s*,\s*Class<", text)
        if not entity_match:
            entity_match = re.search(r"(?:BaseMapperPlus|BaseMapper|IService|ServiceImpl|MapperPlus|Mapper)\s*<\s*(\w+)", text)
        if entity_match:
            entity = entity_match.group(1)
            if not table_hint:
                table_hint = entity_table_map.get(entity, "")
            if not table_hint:
                table_hint = guess_table_from_entity(entity)
        class_match = re.search(r"(?:interface|class)\s+(\w+)", text)
        repo_name = class_match.group(1) if class_match else os.path.basename(fp)
        is_base_mapper = bool(re.search(r"extends\s+\w*(?:Base|Mapper|Repository|Dao)\w*", text))
        methods = []
        for mm in re.finditer(r"(?:public|default)?\s*(?:[\w<>,\[\]\s]+?)\s+(\w+)\s*\(([^)]*)\)", text):
            mname = mm.group(1)
            op = None
            for key, val in DB_OP_MAP.items():
                if mname.startswith(key) or mname.endswith(key):
                    op = val
                    break
            if op:
                methods.append({"name": mname, "operation": op, "table": table_hint})
        if not methods and table_hint and is_base_mapper:
            crud_ops = {
                "selectById": "READ", "selectBatchIds": "READ", "selectOne": "READ",
                "selectCount": "READ", "selectList": "READ", "selectPage": "READ",
                "insert": "INSERT", "save": "INSERT",
                "updateById": "UPDATE", "update": "UPDATE",
                "deleteById": "DELETE", "deleteBatchIds": "DELETE", "delete": "DELETE",
            }
            for mname, op in crud_ops.items():
                methods.append({"name": mname, "operation": op, "table": table_hint})
        repos[repo_name] = methods
        repos["__tables__"] = repos.get("__tables__", []) + ([table_hint] if table_hint else [])
    return repos


def _scan_service_methods(java_files: list[str],
                          repo_methods: dict[str, list[dict]]) -> tuple[dict[str, dict], dict[str, str]]:
    services: dict[str, dict] = {}
    service_file_map: dict[str, str] = {}
    repo_class_names = set(repo_methods.keys()) - {"__tables__"}

    # 先扫一遍拿到所有 Service 类名（用于识别 Service 类型注入）
    all_service_names: set[str] = set()
    for fp in java_files:
        text = read_file(fp)
        if "@Service" in text or "@Component" in text:
            class_match = re.search(r"class\s+(\w+)", text)
            if class_match:
                all_service_names.add(class_match.group(1))

    for fp in java_files:
        text = read_file(fp)
        if "@Service" not in text and "@Component" not in text:
            continue
        class_match = re.search(r"class\s+(\w+)", text)
        if not class_match:
            continue
        svc_name = class_match.group(1)
        service_file_map[svc_name] = fp

        repo_injects: list[str] = []
        service_injects: list[str] = []  # Service→Service 嵌套追踪用
        # --- @Autowired / @Resource / @Inject 字段注入 ---
        for m in re.finditer(r"@(?:Autowired|Resource|Inject)\s+(?:private|public|protected)?\s*(?:final\s+)?([\w<>,\s]+?)\s+(\w+)\s*;", text):
            injected_type = m.group(1).strip()
            var_name = m.group(2)
            short_type = injected_type.split("<")[0].strip()
            if short_type in repo_class_names:
                repo_injects.append(var_name)
            elif short_type in all_service_names and short_type != svc_name:
                service_injects.append(var_name)

        # --- setter 注入：只把参数类型是 Repo 的加进去 ---
        setter_repo_re = re.compile(
            r"set(\w+)\s*\(\s*"
            r"(?:final\s+)?"
            r"([\w<>,\s]+?)\s+"   # 参数类型
            r"(\w+)\s*\)"          # 参数名
        )
        for m in setter_repo_re.finditer(text):
            param_type = m.group(2).strip()
            param_var = m.group(3).strip()
            short_type = param_type.split("<")[0].strip()
            if short_type in repo_class_names:
                repo_injects.append(param_var)

        method_blocks = _extract_method_bodies(text)
        svc_methods: dict[str, list[dict]] = {}
        for mname, body in method_blocks.items():
            calls = _parse_repo_calls_in_body(body, repo_injects, repo_methods)
            if calls:
                svc_methods[mname] = calls

        services[svc_name] = {
            "repo_injects": repo_injects,
            "service_injects": service_injects,
            "methods": svc_methods,
        }

    # ── P1-C post-process: Service→Service 两层递归 ──
    # 如果 Service A 注入了 Service B，且 Service B 的某个方法调了 Repo，
    # 那 Service A 的调用 Service B 的方法也要间接拿到 Repo 调用链
    svc_method_to_class = {}  # (service_var, method_name) → service_class_name
    for svc_name, svc_data in services.items():
        for svc_var in svc_data.get("service_injects", []):
            # svc_var 可能对应哪个 service？（按名字近似匹配）
            for other_svc_name in services:
                if other_svc_name != svc_name:
                    # 变量名通常是小写开头的类名（如 userService → SysUserServiceImpl）
                    short = other_svc_name.replace("ServiceImpl", "Service").replace("Impl", "")
                    if short.lower().startswith(svc_var.lower()) or svc_var.lower().startswith(short.lower()):
                        svc_method_to_class[(svc_var, other_svc_name)] = other_svc_name

    for svc_name, svc_data in services.items():
        method_blocks = _extract_method_bodies(read_file(service_file_map[svc_name]))
        for mname, body in method_blocks.items():
            if mname in svc_data["methods"]:
                continue  # 已有直接 repo 调用，跳过
            # 检查方法体里有没有调 service_injects 里的其他 service
            for other_var in svc_data.get("service_injects", []):
                other_svc_class = None
                # 找 other_var 对应的 service 类
                for osc_name in services:
                    short = osc_name.replace("ServiceImpl", "Service").replace("Impl", "")
                    if short.lower().startswith(other_var.lower()):
                        other_svc_class = osc_name
                        break
                if not other_svc_class:
                    continue
                other_data = services.get(other_svc_class)
                if not other_data:
                    continue
                # 从方法体里找调用
                pattern = re.compile(rf"\b{re.escape(other_var)}\s*\.\s*(\w+)\s*\(")
                for mm in pattern.finditer(body):
                    called_method = mm.group(1)
                    indirect_calls = other_data["methods"].get(called_method)
                    if indirect_calls:
                        # 合并进来，证据标记 via=service_service_trace
                        merged = []
                        existing_ids = {(c["table"], c["operation"]) for c in merged}
                        for c in indirect_calls:
                            if (c["table"], c["operation"]) not in existing_ids:
                                merged.append({**c, "via": "service_service_trace",
                                               "evidence": f"{svc_name}.{mname} → {other_svc_class}.{called_method} → {c.get('evidence','')}"})
                                existing_ids.add((c["table"], c["operation"]))
                        if merged:
                            svc_data["methods"][mname] = merged

    return services, service_file_map


def _extract_method_bodies(text: str) -> dict[str, str]:
    """简易 Java 方法体提取: 扫描 public/private/protected 方法签名 → 匹配首个 { 到对应 }。"""
    result: dict[str, str] = {}
    lines = text.splitlines()
    sig_pattern = re.compile(
        r"(?:public|private|protected)\s+"
        r"(?:static\s+)?(?:final\s+)?"
        r"(?:[\w<>,\[\]\s]+?)\s+"
        r"(\w+)\s*\("
    )
    i = 0
    while i < len(lines):
        line = lines[i]
        m = sig_pattern.search(line)
        if m:
            mname = m.group(1)
            brace_line_idx = i
            depth = 0
            start = -1
            j = brace_line_idx
            full_method_lines = []
            while j < len(lines):
                full_method_lines.append(lines[j])
                for ch in lines[j]:
                    if ch == "{":
                        depth += 1
                        if start < 0:
                            start = j
                    elif ch == "}":
                        depth -= 1
                        if start >= 0 and depth == 0:
                            result[mname] = "\n".join(full_method_lines[start - brace_line_idx:])
                            break
                if start >= 0 and depth == 0:
                    break
                j += 1
            i = j + 1
        else:
            i += 1
    return result


def _parse_repo_calls_in_body(body: str, repo_injects: list[str],
                              repo_methods: dict[str, list[dict]]) -> list[dict]:
    """从 Service 方法体里解析 `repoVar.methodX(...)` 调用，返回 [{"repo_var","repo_method","operation","table"}]。"""
    calls: list[dict] = []
    for repo_var in repo_injects:
        pattern = re.compile(rf"\b{re.escape(repo_var)}\s*\.\s*(\w+)\s*\(")
        for mm in pattern.finditer(body):
            called_method = mm.group(1)
            op = None
            table = ""
            for repo_name, rm_list in repo_methods.items():
                if repo_name == "__tables__":
                    continue
                for rm in rm_list:
                    if rm["name"] == called_method:
                        op = rm["operation"]
                        table = rm["table"]
                        break
                if op:
                    break
            if not op:
                for key, val in DB_OP_MAP.items():
                    if called_method.startswith(key) or called_method.endswith(key):
                        op = val
                        break
            if op:
                calls.append({
                    "repo_var": repo_var,
                    "repo_method": called_method,
                    "operation": op,
                    "table": table,
                })
    return calls


def _scan_controller_service_injects(java_files: list[str]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for fp in java_files:
        text = read_file(fp)
        if "@RestController" not in text and "@Controller" not in text:
            continue
        class_match = re.search(r"class\s+(\w+)", text)
        if not class_match:
            continue
        ctrl_name = class_match.group(1)
        injects: list[str] = []
        for m in re.finditer(r"@(?:Autowired|Resource|Inject)\s+(?:private|public|protected)?\s*(?:final\s+)?([\w<>,\s]+?)\s+(\w+)\s*;", text):
            injects.append(m.group(2))
        result[ctrl_name] = injects
    return result


def _build_repo_var_class_map(services: dict[str, dict]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for svc_name, svc_data in services.items():
        for rv in svc_data["repo_injects"]:
            if rv not in mapping:
                mapping[rv] = ""
    return mapping


def _extract_controller_method_body(cm: ControllerMethod) -> str:
    if not cm.source_file:
        return ""
    text = read_file(cm.source_file)
    if not text:
        return ""
    method_blocks = _extract_method_bodies(text)
    return method_blocks.get(cm.method_name, "")


def _find_service_calls_in_controller_body(body: str,
                                           service_var_names: list[str]) -> list[tuple[str, str]]:
    """从 Controller 方法体找 `serviceVar.methodX(...)` 调用。返回 [(service_var, service_method), ...]。"""
    calls: list[tuple[str, str]] = []
    for svc_var in service_var_names:
        pattern = re.compile(rf"\b{re.escape(svc_var)}\s*\.\s*(\w+)\s*\(")
        for mm in pattern.finditer(body):
            calls.append((svc_var, mm.group(1)))
    return calls


def _trace_controller_db_ops(cm: ControllerMethod,
                             repo_methods: dict[str, list[dict]],
                             services: dict[str, dict],
                             controller_service_injects: dict[str, list[str]],
                             repo_var_to_class: dict[str, str]) -> list[dict]:
    """追踪 Controller.method → service.method → repo.method → table。断链则 fallback 到 path 推断。"""
    service_var_names = controller_service_injects.get(cm.controller, [])
    body = _extract_controller_method_body(cm)

    traced_ops: list[dict] = []
    seen_keys: set[tuple[str, str]] = set()

    if body and service_var_names:
        service_calls = _find_service_calls_in_controller_body(body, service_var_names)
        for svc_var, svc_method in service_calls:
            for svc_name, svc_data in services.items():
                if svc_method in svc_data.get("methods", {}):
                    for rm in svc_data["methods"][svc_method]:
                        key = (rm["table"], rm["operation"])
                        if key not in seen_keys:
                            seen_keys.add(key)
                            traced_ops.append({
                                "table": rm["table"],
                                "operation": rm["operation"],
                                "via": "controller_service_trace",
                                "evidence": f"{cm.controller}.{cm.method_name} → {svc_name}.{svc_method} → {rm['repo_method']} → {rm['table']}",
                                "fields": [],
                            })
                    break

    if traced_ops:
        return traced_ops

    inferred_table = _guess_table_from_path(cm.full_path)
    if not inferred_table:
        return []
    op_map = {"GET": "READ", "POST": "INSERT", "PUT": "UPDATE", "PATCH": "UPDATE", "DELETE": "DELETE"}
    op = op_map.get(cm.http_method)
    if not op:
        return []
    return [{"table": inferred_table, "operation": op, "via": "path_inference",
             "evidence": f"path={cm.full_path}", "fields": []}]


def _guess_table_from_path(path: str) -> str:
    parts = [p for p in path.split("/") if p and not p.startswith("{")]
    if not parts:
        return ""
    last = parts[-1]
    if last.endswith("s"):
        candidate = last
    else:
        candidate = last + "s"
    return candidate


# ── P0-3: 接口级 permissions/roles 注解扫描 ──────────────────────────

# 需要扫描的权限注解列表及其值提取模式
_PERMISSION_ANNOTATIONS = {
    # 注解名 → (提取值的正则, 值类型)
    "@PreAuthorize": (r'@PreAuthorize\s*\(([^)]+)\)', "expression"),
    "@PostAuthorize": (r'@PostAuthorize\s*\(([^)]+)\)', "expression"),
    "@Secured": (r'@Secured\s*\(\s*["\']([^"\']+)["\']', "role"),
    "@RolesAllowed": (r'@RolesAllowed\s*\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']', "role"),
    "@PermitAll": (None, "permit"),
    "@DenyAll": (None, "deny"),
    "@RequiresPermissions": (r'@RequiresPermissions\s*\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']', "permission"),
    "@RequiresRoles": (r'@RequiresRoles\s*\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']', "role"),
    "@RequiresAuthentication": (None, "authc"),
    "@SaCheckPermission": (r'@SaCheckPermission\s*\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']', "permission"),
    "@SaCheckRole": (r'@SaCheckRole\s*\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']', "role"),
    "@SaCheckLogin": (None, "authc"),
    "@SaCheckSafe": (None, "authc"),
    "@SaIgnore": (None, "permit"),
    "@Anonymous": (None, "permit"),
    "@AnonymousAccess": (None, "permit"),
}

# 同一个注解可能支持数组形式: @RequiresPermissions({"p1", "p2"})
_ARRAY_VALUE_PATTERN = r'@\w+\s*\(\s*\{\s*(?:"([^"]+)"(?:\s*,\s*)?)+'

# @PreAuthorize 表达式里的权限提取模式（覆盖常见自定义 bean 检查器）
_PREAUTH_PERMISSION_PATTERNS = [
    # @ss.hasPermi('system:user:list')  — RuoYi 风格
    re.compile(r'@[\w]+\.hasPermi\s*\(\s*[\'"]([^\'"]+)[\'"]'),
    re.compile(r'@[\w]+\.hasPermission\s*\(\s*[\'"]([^\'"]+)[\'"]'),
    re.compile(r'@[\w]+\.hasPerm\s*\(\s*[\'"]([^\'"]+)[\'"]'),
    # hasAuthority('xxx') / hasPermission('xxx') — Spring Security 标准
    re.compile(r'(?:hasAuthority|hasPermission|permission)\s*\(\s*[\'"]([^\'"]+)[\'"]'),
    # @ss.hasRole('admin') / hasRole('admin')
    re.compile(r'@[\w]+\.hasRole\s*\(\s*[\'"]([^\'"]+)[\'"]'),
    re.compile(r'hasRole\s*\(\s*[\'"]([^\'"]+)[\'"]'),
    # @ss.hasAnyPermi('a','b') — 多值
    re.compile(r'@[\w]+\.hasAnyPermi?\s*\(\s*([^)]+)\)'),
]


def _extract_method_permissions(method_text: str) -> tuple[list[str], list[str], bool]:
    """从单个方法体（含注解）提取 permissions, roles, is_permit_all。

    Returns: (permissions_list, roles_list, is_permit_all)
    """
    perms: list[str] = []
    roles: list[str] = []
    is_permit_all = False

    for anno_name, (pattern, value_type) in _PERMISSION_ANNOTATIONS.items():
        if anno_name not in method_text:
            continue
        if value_type == "permit":
            is_permit_all = True
            continue
        if pattern is None:
            continue
        # 单值形式: @Anno("value") — 也支持括号内含嵌套括号的复杂表达式
        for m in re.finditer(pattern, method_text):
            val = m.group(1).strip()
            if value_type == "permission":
                # permission注解的值可能也是表达式，进一步提取
                for pm in _PREAUTH_PERMISSION_PATTERNS:
                    for p in pm.finditer(val):
                        perms.append(p.group(1).strip().strip("'\""))
                if not perms:
                    perms.append(val.strip("'\""))
            elif value_type == "role":
                roles.append(val.strip("'\""))
            elif value_type == "expression":
                # @PreAuthorize/@PostAuthorize 的表达式 — 尝试多种模式提取权限/角色
                extracted_any = False
                for pm in _PREAUTH_PERMISSION_PATTERNS:
                    for p in pm.finditer(val):
                        inner_val = p.group(1).strip().strip("'\"")
                        if "Role" in pm.pattern.lower():
                            roles.append(inner_val)
                        else:
                            perms.append(inner_val)
                        extracted_any = True
                # 兜底：如果没提取到任何权限/角色，但表达式以 @ 开头且含 hasPermi/hasRole 等
                if not extracted_any:
                    perms.append(val)

        # 数组形式: @Anno({"v1", "v2"})
        arr_pat = re.compile(re.escape(anno_name) + r'\s*\(\s*\{([^}]+)\}')
        for am in arr_pat.finditer(method_text):
            inner = am.group(1)
            arr_values = re.findall(r'["\']([^"\']+)["\']', inner)
            for val in arr_values:
                if value_type == "permission":
                    perms.append(val)
                elif value_type == "role":
                    roles.append(val)
                elif value_type == "expression":
                    # 数组形式每个元素也过一遍提取
                    for pm in _PREAUTH_PERMISSION_PATTERNS:
                        for p in pm.finditer(val):
                            inner_val = p.group(1).strip().strip("'\"")
                            if "Role" in pm.pattern.lower():
                                roles.append(inner_val)
                            else:
                                perms.append(inner_val)
                    if not perms and not roles:
                        perms.append(val)

    return list(dict.fromkeys(perms)), list(dict.fromkeys(roles)), is_permit_all


def _scan_service_method_permissions(java_files: list[str],
                                      services: dict[str, dict]) -> dict[str, dict[str, dict]]:
    """扫描所有 Service 方法的权限注解，返回 {service_class: {method_name: {permissions, roles, permit}}}。"""
    svc_perms: dict[str, dict[str, dict]] = {}

    for fp in java_files:
        text = read_file(fp)
        if "@Service" not in text and "@Component" not in text:
            continue
        class_match = re.search(r"class\s+(\w+)", text)
        if not class_match:
            continue
        svc_name = class_match.group(1)
        if svc_name not in services:
            continue

        method_blocks = _extract_method_bodies(text)
        svc_perms[svc_name] = {}
        for mname in method_blocks.keys():
            # 用 _extract_method_with_annotations 完整提取（含注解）
            full_method = _extract_method_with_annotations(text, mname)
            if not full_method:
                continue
            perms, roles, permit = _extract_method_permissions(full_method)
            if perms or roles or permit:
                svc_perms[svc_name][mname] = {
                    "permissions": perms,
                    "roles": roles,
                    "permit_all": permit,
                }

    return svc_perms


def _extract_method_with_annotations(text: str, method_name: str) -> str:
    """从 Java 源码中提取一个方法的完整文本（包含其上方的所有注解）。"""
    lines = text.splitlines()
    # 先找到方法签名所在行
    sig_pattern = re.compile(
        r"(?:public|private|protected)\s+"
        r"(?:static\s+)?(?:final\s+)?"
        r"(?:[\w<>,\[\]\s]+?)\s+"
        + re.escape(method_name) + r"\s*\("
    )
    method_line_idx = -1
    for i, line in enumerate(lines):
        if sig_pattern.search(line):
            method_line_idx = i
            break
    if method_line_idx < 0:
        return ""

    # 向上回溯，收集所有紧邻方法签名上方的注解行（跳过空行）
    anno_start = method_line_idx
    for i in range(method_line_idx - 1, -1, -1):
        stripped = lines[i].strip()
        if not stripped:
            continue
        if stripped.startswith("@"):
            anno_start = i
            continue
        # 可能是注解的延续行（注解参数太长折行）
        if stripped.startswith("(") or stripped.endswith(","):
            anno_start = i
            continue
        break

    # 向下收集方法体直到配对的 }
    brace_depth = 0
    method_end = method_line_idx
    found_open = False
    for i in range(method_line_idx, len(lines)):
        for ch in lines[i]:
            if ch == "{":
                brace_depth += 1
                found_open = True
            elif ch == "}":
                brace_depth -= 1
        if found_open and brace_depth == 0:
            method_end = i
            break

    return "\n".join(lines[anno_start:method_end + 1])


def _apply_permissions_to_controllers(controllers: list[ControllerMethod],
                                       svc_perms: dict[str, dict[str, dict]],
                                       services: dict[str, dict],
                                       controller_service_injects: dict[str, list[str]],
                                       java_files: list[str]) -> None:
    """将 Service 层权限注解 + Controller 层权限注解 聚合到 ControllerMethod 上。

    优先级: Controller 方法注解 > Service 方法注解（Controller 显式声明优先）
    """
    # 防御性: 确保所有 ControllerMethod 都有新字段（ASTBridge 可能绕开 dataclass __init__）
    for cm in controllers:
        if not hasattr(cm, "permissions"):
            setattr(cm, "permissions", [])
        if not hasattr(cm, "roles"):
            setattr(cm, "roles", [])
        if not hasattr(cm, "annotation_sources"):
            setattr(cm, "annotation_sources", [])

    for cm in controllers:
        all_perms: list[str] = []
        all_roles: list[str] = []
        permit_from_service = False

        # ── 1) Controller 方法自身的注解（含注解行，不仅仅是方法体） ──
        if cm.source_file:
            ctrl_text = read_file(cm.source_file)
            if ctrl_text:
                full_method = _extract_method_with_annotations(ctrl_text, cm.method_name)
                if full_method:
                    perms, roles, permit = _extract_method_permissions(full_method)
                    if perms or roles or permit:
                        all_perms.extend(perms)
                        all_roles.extend(roles)
                        if permit:
                            cm.auth_required = False
                        cm.annotation_sources.append(f"Controller.{cm.method_name}")

        # ── 2) Service 方法注解（通过 Controller→Service 调用链） ──
        service_var_names = controller_service_injects.get(cm.controller, [])
        body = ""
        if cm.source_file:
            body = _extract_controller_method_body(cm)

        if body and service_var_names:
            service_calls = _find_service_calls_in_controller_body(body, service_var_names)
            seen_svc_methods: set[tuple[str, str]] = set()
            for svc_var, svc_method in service_calls:
                for svc_name, svc_data in services.items():
                    # 匹配 service_var → svc_name
                    short = svc_name.replace("ServiceImpl", "Service").replace("Impl", "")
                    if not (short.lower().startswith(svc_var.lower()) or svc_var.lower().startswith(short.lower())):
                        continue
                    key = (svc_name, svc_method)
                    if key in seen_svc_methods:
                        continue
                    seen_svc_methods.add(key)

                    # 直接调用的 service 方法
                    svc_mperms = svc_perms.get(svc_name, {}).get(svc_method)
                    if svc_mperms:
                        all_perms.extend(svc_mperms.get("permissions", []))
                        all_roles.extend(svc_mperms.get("roles", []))
                        if svc_mperms.get("permit_all"):
                            permit_from_service = True
                        cm.annotation_sources.append(f"{svc_name}.{svc_method}")

                    # 间接调用 (Service→Service)
                    for other_var in svc_data.get("service_injects", []):
                        for other_svc_name in svc_perms:
                            other_short = other_svc_name.replace("ServiceImpl", "Service").replace("Impl", "")
                            if not (other_short.lower().startswith(other_var.lower())):
                                continue
                            m2 = re.compile(rf"\b{re.escape(other_var)}\s*\.\s*(\w+)\s*\(").search(body)
                            if m2:
                                indirect_method = m2.group(1)
                                indirect_perms = svc_perms[other_svc_name].get(indirect_method)
                                if indirect_perms:
                                    all_perms.extend(indirect_perms.get("permissions", []))
                                    all_roles.extend(indirect_perms.get("roles", []))
                                    cm.annotation_sources.append(f"{other_svc_name}.{indirect_method}")

        # 去重并赋值
        cm.permissions = list(dict.fromkeys(all_perms))
        cm.roles = list(dict.fromkeys(all_roles))
        if permit_from_service and not cm.annotation_sources:
            cm.annotation_sources.append("Service.permitAll")


# ── Step 2.5: ExceptionHandler 扫描 ─────────────────────────────────

def scan_exception_handlers(java_files: list[str]) -> list[dict]:
    """扫描 @RestControllerAdvice / @ControllerAdvice / ResponseEntityExceptionHandler 子类。

    增强:
      - 支持 @ExceptionHandler({A.class, B.class}) 数组语法
      - 从 handler 方法体推断 ResponseEntity.status(HttpStatus.XXX) 等显式 status
      - 支持 @ResponseStatus 注解标记的异常类
      - 从 GlobalException 继承树推断 status

    返回 exception_mappings 列表，每条:
        { exception_fqcn, status_code, advice_method, advice_class, evidence_kind }
    """
    mappings: list[dict] = []

    advice_files: list[str] = []
    re_advice_class = re.compile(
        r"@(?:Rest)?ControllerAdvice\b|class\s+\w+\s+extends\s+ResponseEntityExceptionHandler",
        re.IGNORECASE,
    )

    # ── P1-3a: 先收集所有 @ResponseStatus 标注的异常类 ──
    response_status_exceptions: dict[str, int] = {}
    for fp in java_files:
        text = read_file(fp)
        for cm in re.finditer(r'class\s+(\w+(?:Exception|Error|Throwable)\w*)\s+(?:extends|@)', text):
            exc_name = cm.group(1)
            class_text_start = cm.start()
            class_text_end = min(class_text_start + 2000, len(text))
            class_text = text[class_text_start:class_text_end]
            rs_m = re.search(r'@ResponseStatus\s*\(\s*(?:value\s*=\s*)?(\w+(?:\.\w+)*)', class_text)
            if rs_m:
                status_raw = rs_m.group(1)
                code = _http_status_to_code(status_raw)
                if code:
                    response_status_exceptions[exc_name] = code

    for fp in java_files:
        text = read_file(fp)
        if re_advice_class.search(text):
            advice_files.append(fp)

    log.info("  发现 %d 个全局异常处理类, %d 个 @ResponseStatus 异常类",
             len(advice_files), len(response_status_exceptions))

    for fp in advice_files:
        text = read_file(fp)

        import_map: dict[str, str] = {}
        for m in re.finditer(r"import\s+([\w.]+);", text):
            fqcn = m.group(1)
            short = fqcn.rsplit(".", 1)[-1]
            import_map[short] = fqcn

        class_m = re.search(r"class\s+(\w+)", text)
        advice_class = class_m.group(1) if class_m else "UnknownAdvice"

        blocks = _split_into_methods(text)

        for method_text in blocks:
            exception_classes: list[str] = []

            # ── P1-3b: 数组语法 @ExceptionHandler({A.class, B.class}) ──
            eh_array = re.search(r'@ExceptionHandler\s*\(\s*\{([^}]+)\}', method_text)
            if eh_array:
                for p in re.findall(r'(\w+)\.class', eh_array.group(1)):
                    exception_classes.append(p)
            # 原来的单值语法
            eh_m = re.search(
                r"@ExceptionHandler\s*\(\s*(?:value\s*=\s*)?(\w+(?:\s*\.\s*\w+)*)(?:\.class)?\s*\)",
                method_text,
            )
            if eh_m:
                exceptions_raw = eh_m.group(1)
                for part in re.split(r"\s*\|\s*|\s*,\s*", exceptions_raw):
                    name = part.strip().replace(".class", "")
                    if name:
                        exception_classes.append(name)

            if not exception_classes:
                continue

            # ── P1-3c: 从方法体推断显式 status ──
            body_status = _extract_status_from_method_body(method_text)

            for exc_short in exception_classes:
                exception_fqcn = import_map.get(exc_short, exc_short)

                status_code = body_status or _infer_status_from_exception(
                    exception_fqcn, exc_short, method_text
                )

                # 如果还没推断到，尝试 @ResponseStatus 异常类映射
                if not status_code:
                    status_code = response_status_exceptions.get(exc_short)

                method_name_m = re.search(r"public\s+[\w<>\[\],\s]+\s+(\w+)\s*\(", method_text)
                method_name = method_name_m.group(1) if method_name_m else "unknownHandler"

                evidence = "fact" if status_code else "guess"

                mappings.append({
                    "exception_fqcn": exception_fqcn,
                    "status_code": status_code or 500,
                    "advice_method": f"{advice_class}.{method_name}",
                    "advice_class": advice_class,
                    "source_file": fp,
                    "evidence_kind": evidence,
                })

    seen: set[str] = set()
    unique: list[dict] = []
    for m in mappings:
        key = f"{m['exception_fqcn']}::{m['status_code']}"
        if key not in seen:
            seen.add(key)
            unique.append(m)

    log.info("  ExceptionHandler 映射 %d 条", len(unique))
    return unique


def _http_status_to_code(status: str) -> int | None:
    """从 HttpStatus enum 名称 (如 BAD_REQUEST, NOT_FOUND) 转 HTTP code (如 400, 404)。"""
    mapping = {
        "CONTINUE": 100, "SWITCHING_PROTOCOLS": 101,
        "OK": 200, "CREATED": 201, "ACCEPTED": 202, "NO_CONTENT": 204,
        "MOVED_PERMANENTLY": 301, "FOUND": 302, "NOT_MODIFIED": 304, "TEMPORARY_REDIRECT": 307,
        "BAD_REQUEST": 400, "UNAUTHORIZED": 401, "FORBIDDEN": 403, "NOT_FOUND": 404,
        "METHOD_NOT_ALLOWED": 405, "CONFLICT": 409, "GONE": 410,
        "UNPROCESSABLE_ENTITY": 422, "TOO_MANY_REQUESTS": 429,
        "INTERNAL_SERVER_ERROR": 500, "NOT_IMPLEMENTED": 501, "BAD_GATEWAY": 502,
        "SERVICE_UNAVAILABLE": 503, "GATEWAY_TIMEOUT": 504,
    }
    # 直接数字
    if status.isdigit():
        return int(status)
    # HttpStatus.BAD_REQUEST
    short = status.split(".")[-1].upper()
    return mapping.get(short)


def _extract_status_from_method_body(method_text: str) -> int | None:
    """从 ExceptionHandler 方法体提取显式设置的 HTTP status code。

    支持:
      ResponseEntity.status(HttpStatus.BAD_REQUEST).body(...)
      ResponseEntity.status(400).body(...)
      ResponseEntity.badRequest().body(...)
      return ResponseEntity.notFound().build()
      return new ResponseEntity<>(..., HttpStatus.BAD_REQUEST)
    """
    # ResponseEntity.status(HttpStatus.XXX) / ResponseEntity.status(400)
    m = re.search(r'ResponseEntity\s*\.\s*status\s*\(\s*(?:HttpStatus\.)?(\w+)\s*\)', method_text)
    if m:
        code = _http_status_to_code(m.group(1))
        if code:
            return code

    # ResponseEntity.badRequest() / .notFound() / .ok() 等便捷方法
    convenience_map = {
        "badRequest": 400, "notFound": 404, "unauthorized": 401,
        "forbidden": 403, "ok": 200, "created": 201, "accepted": 202,
        "noContent": 204, "internalServerError": 500, "notImplemented": 501,
        "serviceUnavailable": 503, "gatewayTimeout": 504,
        "conflict": 409, "gone": 410, "unprocessableEntity": 422,
    }
    m = re.search(r'ResponseEntity\s*\.\s*(badRequest|notFound|unauthorized|forbidden|ok|created|'
                  r'accepted|noContent|internalServerError|conflict|gone|unprocessableEntity)\s*\(',
                  method_text)
    if m:
        return convenience_map.get(m.group(1))

    # new ResponseEntity<>(..., HttpStatus.XXX)
    m = re.search(r'new\s+ResponseEntity\s*<[^>]*>\s*\([^)]*,\s*(?:HttpStatus\.)?(\w+)\s*\)', method_text)
    if m:
        code = _http_status_to_code(m.group(1))
        if code:
            return code

    return None


def _split_into_methods(text: str) -> list[str]:
    """粗略把类源码按 public 方法 + 花括号边界切分。"""
    methods: list[str] = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if re.match(r"\s*public\s+(?!class|interface|enum|@)", line):
            block_lines = []
            j = i - 1
            while j >= 0:
                prev = lines[j].strip()
                if prev.startswith("@") or prev.startswith("/**") or prev.startswith("*") or prev.startswith("//") or prev == "":
                    block_lines.insert(0, lines[j])
                    j -= 1
                else:
                    break
            block_lines.append(line)
            depth = 0
            started = False
            while i + 1 < len(lines):
                i += 1
                block_lines.append(lines[i])
                for ch in lines[i]:
                    if ch == "{":
                        depth += 1
                        started = True
                    elif ch == "}":
                        depth -= 1
                if started and depth == 0:
                    break
            methods.append("\n".join(block_lines))
        i += 1
    return methods


def _infer_status_from_exception(exception_fqcn: str, exc_short: str, method_text: str) -> int:
    """三层推断：① @ResponseStatus 注解 → ② ResponseEntity.status() 调用 → ③ 查表"""

    resp_status = re.search(r"@ResponseStatus\s*\(\s*(?:value\s*=\s*)?(\w+)(?:\s*,\s*reason\s*=|[\s\)])", method_text)
    if resp_status:
        code_name = resp_status.group(1)
        if code_name.isdigit():
            return int(code_name)
        if code_name.upper() in HTTP_STATUS_CODE_MAP:
            return HTTP_STATUS_CODE_MAP[code_name.upper()]

    re_entity = re.search(r"ResponseEntity\s*\.\s*status\s*\(\s*(\w+)\s*\)", method_text)
    if re_entity:
        code_name = re_entity.group(1)
        if code_name.isdigit():
            return int(code_name)
        if code_name.upper() in HTTP_STATUS_CODE_MAP:
            return HTTP_STATUS_CODE_MAP[code_name.upper()]

    re_entity2 = re.search(r"ResponseEntity\s*\.\s*status\s*\(\s*(\d+)\s*\)", method_text)
    if re_entity2:
        return int(re_entity2.group(1))

    for fqcn, code in EXCEPTION_STATUS_MAP.items():
        if exception_fqcn == fqcn or exception_fqcn.endswith("." + fqcn.rsplit(".", 1)[-1]):
            return code
        if exc_short == fqcn.rsplit(".", 1)[-1]:
            return code

    if "AjaxResult" in method_text or "R" in method_text or "Result" in method_text:
        return 200

    return 500


# ── Step 4: Entity 表结构 ────────────────────────────────────────────

def scan_entities(java_files: list[str]) -> list[dict]:
    tables: list[dict] = []
    for fp in java_files:
        text = read_file(fp)
        is_jpa = "@Entity" in text or re.search(r"@Table\s*\(", text)
        is_mbp = re.search(r"@TableName\s*\(", text) is not None
        if not (is_jpa or is_mbp):
            continue
        class_match = re.search(r"class\s+(\w+)", text)
        if not class_match:
            continue
        entity_name = class_match.group(1)
        if is_mbp:
            table_name = extract_annotation_value(text, "TableName")
        else:
            table_name = extract_annotation_value(text, "Table")
        if not table_name:
            table_name = guess_table_from_entity(entity_name)
        columns = []
        id_positions = [m.start() for m in re.finditer(r"@(?:Id|GeneratedValue|EmbeddedId|TableId)\b", text)]
        for mm in re.finditer(
            r"(?:@Column\s*\([^)]*\)\s*|@TableField\s*\([^)]*\)\s*|@TableId\s*\([^)]*\)\s*|@OrderBy\s*\([^)]*\)\s*|@Version\b\s*|@TableLogic\b\s*|@Serial\b\s*|@JsonIgnore\b\s*|@JsonSerialize\b\s*\([^)]*\)\s*)?"
            r"(?:private|protected|public)\s+([\w<>?, \[\]]+?)\s+(\w+)\s*;",
            text,
        ):
            col_type = resolve_java_type(mm.group(1).strip())
            col_name = mm.group(2)
            if col_name in ("serialVersionUID",):
                continue
            pk = False
            match_start = mm.start()
            for idp in id_positions:
                if idp < match_start and match_start - idp < 80:
                    pk = True
                    break
            column_attrs = re.search(r"@(Column|TableId|TableField)\s*\(([^)]*)\)", text[max(0, match_start - 120):match_start + len(mm.group(0))])
            nullable = True
            unique = False
            if column_attrs:
                cattr = column_attrs.group(2)
                if "nullable" in cattr and "false" in cattr:
                    nullable = False
                if "unique" in cattr and "true" in cattr:
                    unique = True
                nm = re.search(r'(?:value|name)\s*=\s*"([^"]*)"', cattr)
                if nm:
                    col_name = nm.group(1)
                if column_attrs.group(1) == "TableId":
                    pk = True
            columns.append({"name": col_name, "type": col_type, "pk": pk, "nullable": nullable, "unique": unique})
        tables.append({
            "name": table_name,
            "entity": entity_name,
            "columns": columns,
            "referenced_by": [],
        })
    return tables


# ── Step 5: 鉴权扫描 ─────────────────────────────────────────────────

def _parse_spring_security_dsl(text: str, java_files: list[str] | None = None) -> list[dict]:
    """通用 Spring Security DSL 解析器（SecurityFilterChain 链式调用）。

    支持:
      .antMatchers(HttpMethod.GET, "/a", "/b").permitAll()
      .antMatchers("/c").authenticated()
      .requestMatchers(HttpMethod.OPTIONS, "/**").permitAll()
      .pathMatchers("/d").anonymous()
      .anyRequest().authenticated()
      .anyRequest().permitAll()
      registry.antMatchers(url).permitAll() (for-loop 内动态 URL)
      registry.antMatchers(HttpMethod.OPTIONS).permitAll() (仅方法 matcher)
      for (String url : xxxConfig().getUrls()) { ...antMatchers(url).permitAll(); }

    返回: [ {"http_methods": ["GET"], "patterns": ["/a", "/b"], "action": "permitAll", ...}, ... ]
         http_methods 为 ["*"] 时表示所有方法（未指定）
    """
    rules: list[dict] = []
    lines = text.splitlines()

    # ── 额外 1: 处理 for 循环内的 registry.antMatchers(url).permitAll() ──
    # 模式: for (String url : xxxConfig().getUrls()) { registry.antMatchers(url).permitAll(); }
    # 或者: registry.antMatchers(url).permitAll() 作为独立语句（不在链式调用里）
    for_loop_pattern = re.compile(
        r'for\s*\([^)]*\)\s*\{([^}]*antMatchers\s*\(\s*\w+\s*\)\s*\.\s*(permitAll|authenticated|denyAll)\s*\(\s*\)[^}]*)\}',
        re.DOTALL
    )
    for fm in for_loop_pattern.finditer(text):
        loop_body = fm.group(1)
        for am in re.finditer(
            r'antMatchers\s*\(\s*\w+\s*\)\s*\.\s*(permitAll|authenticated|denyAll)\s*\(\s*\)',
            loop_body
        ):
            action = am.group(1)
            # 动态 URL：尝试从 xxxConfig 里找默认路径
            # 先找到 for 循环的 iterable: xxxConfig().getUrls() 里的 xxxConfig
            for_match = re.search(r'for\s*\(\s*\w+\s+(\w+)\s*:\s*(\w+)\s*\(', text[max(0, fm.start() - 50):fm.start() + 10])
            config_class = for_match.group(2) if for_match else ""

            rules.append({
                "http_methods": ["*"],
                "patterns": ["/**"],  # 动态 URL，保守兜底 /**
                "action": action,
                "matcher": "antMatchers",
                "dynamic_url_source": f"{config_class}.getUrls()" if config_class else "for-loop-variable",
            })

    # ── 额外 2: 非链式的 registry.antMatchers(args).permitAll() 独立语句 ──
    standalone_pattern = re.compile(
        r'(?:\w+\s*\.\s*)?antMatchers\s*\(([^)]*)\)\s*\.\s*(permitAll|authenticated|denyAll|hasRole|hasAuthority|access)\s*\(\s*\)'
    )
    for sm in standalone_pattern.finditer(text):
        matcher_args = sm.group(1)
        action = sm.group(2)
        if matcher_args.strip() == "":
            continue

        http_methods: list[str] = ["*"]
        patterns: list[str] = []
        http_methods_found = re.findall(r'HttpMethod\.(\w+)', matcher_args)
        http_methods_found2 = re.findall(r'RequestMethod\.(\w+)', matcher_args)
        all_methods = http_methods_found + http_methods_found2
        if all_methods:
            http_methods = [hm.upper() for hm in all_methods]
        patterns = re.findall(r'"([^"]*)"', matcher_args)

        if not patterns:
            # 仅方法匹配 (如 HttpMethod.OPTIONS): 覆盖所有路径
            if all_methods:
                patterns = ["/**"]
            else:
                # 变量引用 (如 url): 跳过，上面 for-loop 已处理
                continue

        rules.append({
            "http_methods": http_methods,
            "patterns": patterns,
            "action": action,
            "matcher": "antMatchers",
            "source": "standalone",
        })

    # ── 主逻辑: 链式 DSL 解析 ──
    one_line = " ".join(
        stripped for stripped in (l.strip() for l in text.splitlines())
        if stripped and not stripped.startswith("//")
    )

    matcher_pattern = r'\.(antMatchers|requestMatchers|pathMatchers|anyRequest)\s*\(([^)]*)\)\s*\.'
    action_pattern = r'(permitAll|authenticated|fullyAuthenticated|anonymous|hasRole|hasAuthority|access|denyAll)\s*\('

    pos = 0
    while True:
        m = re.search(matcher_pattern, one_line[pos:])
        if not m:
            break
        matcher_name = m.group(1)
        matcher_args = m.group(2)
        block_start = pos + m.start()
        after_matcher = one_line[pos + m.end():pos + m.end() + 200]
        act = re.search(action_pattern, after_matcher)
        if not act:
            pos = block_start + len(m.group(0))
            continue
        action_name = act.group(1)
        pos = block_start + len(m.group(0))

        # P4-z: 提取 hasRole('ADMIN') / hasAuthority('xxx') 的角色参数，
        # 供下游判定接口所需角色（如 /api/admin/** 需 ADMIN），据此生成对应角色凭证。
        role_value = None
        action_text = after_matcher
        if action_name in ("hasRole", "hasAuthority", "hasAnyRole", "hasAnyAuthority"):
            role_m = re.search(
                r'has(?:Any)?(Role|Authority)\s*\(\s*([^)]*)\)',
                action_text, re.DOTALL,
            )
            if role_m:
                role_args = role_m.group(2)
                # 提取字符串字面量（'ADMIN' / "ADMIN"），去除 ROLE_ 前缀
                literals = re.findall(r'[\'"]([^\'"]+)[\'"]', role_args)
                if literals:
                    role_value = [lit.upper().replace("ROLE_", "") for lit in literals]
                else:
                    # 可能拼接如 hasRole(Role.ADMIN)
                    consts = re.findall(r'Role\.(\w+)', role_args)
                    if consts:
                        role_value = [c.upper() for c in consts]

        http_methods: list[str] = ["*"]
        patterns: list[str] = []

        if matcher_name == "anyRequest":
            patterns = ["/**"]
            http_methods = ["*"]
        else:
            http_methods_found = re.findall(r'HttpMethod\.(\w+)', matcher_args)
            if http_methods_found:
                http_methods = [hm.upper() for hm in http_methods_found]
            http_methods_found2 = re.findall(r'RequestMethod\.(\w+)', matcher_args)
            if http_methods_found2:
                http_methods = [hm.upper() for hm in http_methods_found2]
            patterns = re.findall(r'"([^"]*)"', matcher_args)

        # ── P0-2 关键修复: 仅方法匹配也产生规则（如 HttpMethod.OPTIONS）──
        if not patterns and http_methods != ["*"]:
            patterns = ["/**"]
        # 跳过变量引用 (如 antMatchers(url))，for-loop 单独处理了
        if not patterns:
            # 检查 matcher_args 是不是纯变量引用
            if re.match(r'^\w+$', matcher_args.strip()) or '()' in matcher_args:
                continue
            patterns = ["/**"]  # 兜底

        # 去重避免重复添加
        existing = any(
            r.get("patterns") == patterns and r.get("action") == action_name
            for r in rules
        )
        if not existing:
            rules.append({
                "http_methods": http_methods,
                "patterns": patterns,
                "action": action_name,
                "matcher": matcher_name,
                "source": "chain",
                "role": role_value,
            })

    return rules


# P0-1c: 标识 SpringSecurity 安全兜底规则的类型（用于冲突解决）
_SECURITY_FALLBACK_ACTIONS = {"authenticated", "fullyAuthenticated"}


def _parse_class_extends(text: str) -> list[str]:
    """从 Java 文件文本里解析所有 class_declaration 的 extends 类名列表（不含泛型参数）。"""
    # class Foo extends Bar<Baz>, Qux implements ...
    results = []
    for m in re.finditer(r"class\s+\w+\s+extends\s+([^{;]+?)(?:\bimplements\b|\{)", text):
        extends_raw = m.group(1).strip()
        # 去掉泛型参数
        cleaned = re.sub(r"<[^>]*>", "", extends_raw)
        # 逗号分隔的多继承
        for part in cleaned.split(","):
            short = part.strip().split()[-1] if part.strip() else ""
            if short:
                results.append(short)
    return results


def _walk_extends_chain(class_name: str, all_classes_extends: dict[str, list[str]],
                        visited: set[str] | None = None) -> list[str]:
    """从 class_name 向上遍历 extends 链，返回所有祖先类名（去重，顺序：先自己再祖先）。"""
    if visited is None:
        visited = set()
    if class_name in visited:
        return []
    visited.add(class_name)
    result = [class_name]
    for parent in all_classes_extends.get(class_name, []):
        if parent in all_classes_extends:
            result.extend(_walk_extends_chain(parent, all_classes_extends, visited))
    return result


def scan_seed_users(java_files: list[str]) -> list[dict]:
    """扫描 bootstrap/seed 类里预置的账号（如 DataInitializer.saveUser("admin","admin123",...,Role.ADMIN)）。

    通用规则：在实现 CommandLineRunner / ApplicationRunner / @PostConstruct 的类中，
    匹配形如 `xxx("username", "password", ..., Role.ADMIN)` 的调用，提取用户名/密码/角色。
    这类账号是应用启动即存在的固定凭证，供 pipeline 对需要特定角色的接口做登录。
    """
    users: list[dict] = []
    for fp in java_files:
        text = read_file(fp)
        # 只扫 bootstrap/seed 类
        is_bootstrap = any(k in text for k in (
            "CommandLineRunner", "ApplicationRunner", "@PostConstruct",
            "DataInitializer", "DataSeeder", "Bootstrap", "SeedData", "InitialData",
        ))
        if not is_bootstrap:
            continue
        # 匹配 saveUser("u","p",...) 或 addUser(...)/createUser(...) 形式
        for m in re.finditer(
            r'(?:saveUser|addUser|createUser|insertUser|seedUser|newUser|registerUser)\s*\(\s*'
            r'[\'"]([^\'"]+)[\'"]\s*,\s*'
            r'[\'"]([^\'"]+)[\'"]', text):
            username, password = m.group(1), m.group(2)
            # 从调用片段找 Role.XXX 或 role 参数
            seg = text[m.start():m.start() + 400]
            role = "USER"
            rm = re.search(r'Role\.(\w+)', seg)
            if rm:
                role = rm.group(1).upper()
            elif re.search(r'\.setRole\s*\(\s*[\'"]?(\w+)', seg):
                role = re.search(r'\.setRole\s*\(\s*[\'"]?(\w+)', seg).group(1).upper()
            users.append({
                "username": username,
                "password": password,
                "role": role,
                "source_file": fp,
            })
    # 去重（同 username 保留第一个）
    seen: set[str] = set()
    uniq: list[dict] = []
    for u in users:
        if u["username"] in seen:
            continue
        seen.add(u["username"])
        uniq.append(u)
    return uniq


def scan_auth(java_files: list[str], controllers: list[ControllerMethod]) -> dict:
    auth = {"rules": [], "jwt_header": "Authorization", "jwt_prefix": "Bearer ", "secret_source": "", "expiration_ms": 0}
    _seed_users = scan_seed_users(java_files)
    auth_frameworks = []  # 记录识别到的鉴权框架
    permit_patterns = []

    # ── P0-1a 预处理：建立类名→extends链索引，以及所有文件→extends类名索引 ──
    # 这样可以在子类命中时，同时把父类的 SecurityConfig 也扫到
    all_classes_extends: dict[str, list[str]] = {}  # class_name → [parent_names]
    file_class_map: dict[str, str] = {}  # class_name → file_path
    for fp in java_files:
        text = read_file(fp)
        cm = re.search(r"(?:abstract\s+)?class\s+(\w+)", text)
        if cm:
            cls = cm.group(1)
            file_class_map[cls] = fp
            all_classes_extends[cls] = _parse_class_extends(text)

    # 标记哪些文件已经通过继承链间接处理过（避免同一文件被多次扫）
    _processed_files: set[str] = set()

    def _scan_security_file(fp: str, reason_tag: str = "") -> list[dict]:
        """扫描单个 Java 文件里的 SpringSecurity DSL 规则，返回 rule 列表。"""
        if fp in _processed_files:
            return []
        _processed_files.add(fp)
        text = read_file(fp)
        collected: list[dict] = []

        dsl_rules = _parse_spring_security_dsl(text)
        for dsl in dsl_rules:
            for pattern in dsl["patterns"]:
                collected.append({
                    "pattern": pattern,
                    "action": dsl["action"],
                    "http_methods": dsl["http_methods"],
                    "reason": f"SecurityConfig({dsl['matcher']}.{dsl['action']}){reason_tag}",
                    "role": dsl.get("role"),
                })

        # 旧版兜底：DSL 解析没产出时，用简单正则
        if not collected:
            permit_pats = re.findall(r'\.requestMatchers\(([^)]*)\)\s*\.permitAll\(\)', text, re.DOTALL)
            permit_pats += re.findall(r'\.antMatchers\(([^)]*)\)\s*\.permitAll\(\)', text, re.DOTALL)
            permit_pats += re.findall(r'\.pathMatchers\(([^)]*)\)\s*\.permitAll\(\)', text, re.DOTALL)
            for p in permit_pats:
                paths = re.findall(r'"([^"]*)"', p) if isinstance(p, str) else []
                for path in paths:
                    collected.append({"pattern": path, "action": "permitAll", "reason": "SecurityConfig" + reason_tag})
        return collected

    for fp in java_files:
        text = read_file(fp)

        # ── P0-1a: 入口条件改为 OR，支持抽象基类继承识别 ──
        # 旧条件（已废弃）: "@Configuration" AND "SecurityConfig..."
        # 新条件: 有 SecurityConfig 相关关键字即可（不管有没有 @Configuration）
        # ⚠️ 注意: 不能 continue！因为 Shiro/Sa-Token/Gateway/@Anonymous 扫描也在同一个循环里
        is_security_cfg = (
            "SecurityConfig" in text or "WebSecurityConfig" in text
            or "SecurityFilterChain" in text or "WebSecurityConfigurerAdapter" in text
        )

        if is_security_cfg:
            auth_frameworks.append("SpringSecurity")
            cm = re.search(r"(?:abstract\s+)?class\s+(\w+)", text)
            this_class = cm.group(1) if cm else ""

            # 先扫当前文件自己的 DSL 规则
            auth["rules"].extend(_scan_security_file(fp))

            # ── P0-1a 继承链: 如果当前类 extends 了另一个 SecurityConfig 相关类 ──
            # 向上遍历 extends 链，把所有祖先类的 SecurityConfig 文件也扫进来
            if this_class and this_class in all_classes_extends:
                ancestors = _walk_extends_chain(this_class, all_classes_extends)
                for ancestor_cls in ancestors[1:]:  # ancestors[0] 是自己，已扫过
                    ancestor_fp = file_class_map.get(ancestor_cls)
                    if ancestor_fp and ancestor_fp not in _processed_files:
                        auth["rules"].extend(_scan_security_file(ancestor_fp, reason_tag=f"← inherits {ancestor_cls}"))

            jwt_header = re.search(r"setHeader\s*\(\s*[\"'](\w+)[\"']", text)
            if jwt_header: auth["jwt_header"] = jwt_header.group(1)
            # Bearer 前缀可能在 JwtFilter/JwtUtil 中，不在 SecurityConfig 中，移到全局扫描判断

        # ── 2) Apache Shiro (ShiroConfig + filterChainDefinitionMap) ──
        # （注意：这个块必须和 SpringSecurity 独立，不能被 is_security_cfg 的 continue 跳过）
        if "ShiroConfig" in text or "org.apache.shiro" in text:
            auth_frameworks.append("Shiro")
            # filterChainDefinitionMap.put("/xxx", "anon")  — anon=匿名可访问
            anon_rules = re.findall(
                r"filterChainDefinitionMap\.put\(\s*[\"']([^\"']+)[\"']\s*,\s*[\"']([^\"']+)[\"']", text)
            for path, filter_chain in anon_rules:
                chain_lower = filter_chain.lower()
                if "anon" in chain_lower or "permissive" in chain_lower:
                    auth["rules"].append({"pattern": path, "action": "permitAll", "reason": f"Shiro({filter_chain})"})
                elif "authc" in chain_lower or "user" in chain_lower:
                    auth["rules"].append({"pattern": path, "action": "authenticated", "reason": f"Shiro({filter_chain})"})
                else:
                    auth["rules"].append({"pattern": path, "action": filter_chain, "reason": f"Shiro"})

        # ── 3) Sa-Token (StpUtil / @SaCheckLogin) ──
        if "cn.dev33.satoken" in text or "StpUtil" in text:
            auth_frameworks.append("Sa-Token")
            permit_patterns += re.findall(r"@SaCheckLogin\s*\(\s*false\s*\)", text)
            permit_patterns += re.findall(r"@SaIgnore\b", text)

        # ── 4) Spring Cloud Gateway ──
        if "GatewayFilter" in text and (text.strip().endswith(".java") or "RouteLocator" in text):
            auth_frameworks.append("Gateway")

        # ── 5) @Anonymous / @PermitAll 注解（类或方法级别） ──
        for anno_path in re.findall(r"@Anonymous\s*\(\s*path\s*=\s*[\"']([^\"']+)[\"']\s*\)", text):
            auth["rules"].append({"pattern": anno_path, "action": "permitAll", "reason": "@Anonymous"})

    auth["frameworks"] = list(dict.fromkeys(auth_frameworks))

    # ── P0-1c: 冲突解决：authenticated 兜底规则优先于 permitAll /** ──
    # SpringSecurity 的语义是：更具体的规则优先；anyRequest() 是兜底，应该是最低优先级。
    # 如果出现 permitAll /** 同时又有 authenticated /**，permitAll /** 且 http_methods=["*"] 的
    # 一定是调试代码或 demo 模块，应当降级。但特定 http_methods (如 OPTIONS) 的 permitAll /**
    # 是真实的 CORS 预检放行，必须保留！
    _rules = auth["rules"]
    has_authenticated_fallback = any(
        r.get("pattern") == "/**" and r.get("action") in _SECURITY_FALLBACK_ACTIONS
        for r in _rules
    )
    if has_authenticated_fallback:
        _filtered = [
            r for r in _rules
            if not (
                r.get("pattern") == "/**"
                and r.get("action") == "permitAll"
                and (r.get("http_methods", ["*"]) == ["*"])
            )
        ]
        if len(_filtered) != len(_rules):
            removed = len(_rules) - len(_filtered)
            log.info(
                "  P0-1c 冲突解决: 移除了 %d 条 permitAll /** (http_methods=*, 有 authenticated /** 兜底)"
                "  保留特定 http_methods 的 permitAll (如 OPTIONS CORS)", removed
            )
            auth["rules"] = _filtered

    # ── 6) 鉴权注解扫描：@RequiresPermissions / @PreAuthorize → auth_required=True ──
    requires_perm_paths = []
    pre_auth_paths = []
    for cm in controllers:
        src_text = cm.source_file and read_file(cm.source_file) or ""
        if "@RequiresPermissions" in src_text or "@RequiresRoles" in src_text or "@RequiresAuthentication" in src_text:
            # 简化：如果整个类有 Shiro 注解，则 auth_required=True（默认已 True，不用改）
            pass
        if re.search(r"@PreAuthorize\s*\(\s*['\"]@", src_text):
            pre_auth_paths.append(cm.full_path)

    # ── 7) auth_flow.login / register 精确识别（修复子串匹配 bug） ──
    suspicious_keywords = [
        "checkloginname", "checklogin", "unique", "exist", "select", "find",
        "query", "test", "hello", "demo", "count", "get", "list", "all",
        "info", "status", "config", "settings", "captcha", "code", "authinfo",
    ]

    def _looks_like_auth_endpoint(cm: ControllerMethod, kind: str) -> bool:
        """精确判断 endpoint 是否像登录/注册接口（排除业务查询接口）。"""
        path_lower = cm.full_path.lower().rstrip("/")
        method_lower = cm.method_name.lower()

        # 精确路径匹配：/login, /register, /auth/login, /api/auth/login 等
        if kind == "login":
            exact_paths = ["/login", "/auth/login", "/api/auth/login", "/users/login",
                           "/admin/login", "/signin", "/oauth/login", "/oauth2/login"]
            exact_methods = ["login", "signin", "authenticate", "doLogin", "submitLogin", "ajaxLogin"]
            if path_lower in exact_paths or path_lower.endswith("/login") or path_lower.endswith("/signin"):
                # 进一步排除含可疑关键词的
                if any(kw in path_lower for kw in suspicious_keywords):
                    return False
                return True
            if method_lower in exact_methods or method_lower.endswith("Login") or method_lower.endswith("SignIn"):
                if any(kw in path_lower for kw in suspicious_keywords):
                    return False
                return True
            # fallback：path 同时含 auth + login
            if "auth" in path_lower and "login" in path_lower:
                return True
        else:  # register
            exact_paths = ["/register", "/auth/register", "/api/auth/register", "/users/register",
                           "/admin/register", "/signup"]
            exact_methods = ["register", "signup", "doRegister"]
            if path_lower in exact_paths or path_lower.endswith("/register") or path_lower.endswith("/signup"):
                if any(kw in path_lower for kw in suspicious_keywords):
                    return False
                return True
            if method_lower in exact_methods:
                if any(kw in path_lower for kw in suspicious_keywords):
                    return False
                return True
        return False

    # 优先顺序：精确匹配 POST 方法（登录一般用 POST）
    register_endpoint = ""
    login_endpoint = ""

    # 第一轮：只考虑 POST / PUT（写操作）
    for cm in controllers:
        if cm.http_method in ("POST", "PUT"):
            if _looks_like_auth_endpoint(cm, "register") and not register_endpoint:
                register_endpoint = f"{cm.http_method} {cm.full_path}"
                cm.auth_required = False
            if _looks_like_auth_endpoint(cm, "login") and not login_endpoint:
                login_endpoint = f"{cm.http_method} {cm.full_path}"
                cm.auth_required = False

    # 第二轮：如果第一轮没找到，再放宽到 GET（兜底）
    if not login_endpoint or not register_endpoint:
        for cm in controllers:
            if cm.http_method not in ("POST", "PUT"):
                if not register_endpoint and _looks_like_auth_endpoint(cm, "register"):
                    register_endpoint = f"{cm.http_method} {cm.full_path}"
                    cm.auth_required = False
                if not login_endpoint and _looks_like_auth_endpoint(cm, "login"):
                    login_endpoint = f"{cm.http_method} {cm.full_path}"
                    cm.auth_required = False

    # 第三轮：Spring Security / Shiro 兜底 — 如果项目用了这些框架但没找到 Controller 层 login，
    # 说明它走框架内置的认证端点（Spring Security 默认 /login POST，Shiro 默认 /login）
    frameworks_found = auth.get("frameworks", [])
    has_auth_framework = bool(frameworks_found)
    if not login_endpoint and has_auth_framework:
        # 看 SecurityConfig/ShiroConfig 文件里有没有自定义 login endpoint
        for fp in java_files:
            text = read_file(fp)
            # Spring Security formLogin().loginProcessingUrl("/xxx")
            m = re.search(r'loginProcessingUrl\s*\(\s*["\']([^"\']+)["\']', text)
            if m:
                login_endpoint = f"POST {m.group(1)}"
                break
            # Spring Security formLogin().loginPage("/xxx") — 登录页面（GET），端点还是 /login
            m2 = re.search(r'loginPage\s*\(\s*["\']([^"\']+)["\']', text)
            if m2 and not login_endpoint:
                # 有 formLogin 配置但没指定 loginProcessingUrl → Spring Security 默认 POST /login
                login_endpoint = "POST /login"
                break
            # Shiro / Spring Security 自定义 filter 的 /login 路径
            m3 = re.search(r'\.loginUrl\s*\(\s*["\']([^"\']+)["\']', text)
            if m3:
                login_endpoint = f"POST {m3.group(1)}"
                break

        # 最终兜底：只要有鉴权框架就标默认端点（runner 可以尝试调用，失败了再跳过）
        if not login_endpoint and has_auth_framework:
            login_endpoint = "POST /login"  # Spring Security / Shiro 默认
            log.info("    auth_flow: Controller 层未找到 login endpoint，但检测到 %s → 使用默认 POST /login", frameworks_found)

    # ── 从登录/注册接口源码推断 token 位置与验证码依赖 ──
    def _method_window(cm) -> str:
        try:
            src_lines = read_file(cm.source_file).splitlines()
        except OSError:
            return ""
        start = max(0, cm.line - 2)
        return "\n".join(src_lines[start:start + 45])

    login_method, _, login_path = login_endpoint.partition(" ")
    token_in_response = "data.token"
    login_cm = None
    for cm in controllers:
        if login_endpoint and f"{cm.http_method} {cm.full_path}" == login_endpoint:
            login_cm = cm
            break
    if login_cm:
        window = _method_window(login_cm)
        # 根级 token：AjaxResult.success().put("token", xxx) / Map.of("token", ...)
        if re.search(r'\.put\(\s*(?:"token"|"access_token"|[A-Za-z0-9_.]*TOKEN\b)', window):
            token_in_response = "token"
        elif re.search(r'["\']token["\']\s*,\s*\w*[Tt]oken', window):
            token_in_response = "token"

    register_requires_captcha = False
    if register_endpoint:
        for cm in controllers:
            if f"{cm.http_method} {cm.full_path}" == register_endpoint:
                if re.search(r'captcha|verifyCode|checkCaptcha', _method_window(cm), re.I):
                    register_requires_captcha = True
                break

    # ── 全局扫描 Bearer 前缀（JwtFilter/JwtUtil 等，可能不在 SecurityConfig 中）──
    bearer_found = False
    for fp in java_files:
        if re.search(r"Bearer\s+", read_file(fp)):
            bearer_found = True
            break
    if not bearer_found:
        auth["jwt_prefix"] = ""

    auth_flow = {
        "register_endpoint": register_endpoint,
        "register_requires_captcha": register_requires_captcha,
        "login_endpoint": login_endpoint,
        "login_method": login_method or "POST",
        "login_path": login_path or "/login",
        "token_in_response": token_in_response,
        "token_header": auth["jwt_header"],
        "token_prefix": auth["jwt_prefix"],
        "protected_patterns": [],
        "default_credentials_template": {"username": "test_user_{uuid}", "password": "Test@1234"},
        # P4-z: 应用启动即存在的固定凭证（如 DataInitializer 预置的 admin/admin123）。
        # 供 modeler 对需要特定角色的接口生成对应角色的登录。
        "seed_users": _seed_users,
    }
    auth["flow"] = auth_flow
    return auth


def _spring_pattern_to_fnmatch(pattern: str) -> str:
    """Spring Ant-style pattern → fnmatch 兼容模式。

    Spring 的 path pattern 语法和 fnmatch 基本一致，只有少量差异:
      /** 匹配任意层级 → fnmatch 不支持，但可简化为 ** (Python 3.11+ fnmatch 支持)
      /*/  匹配单层 → fnmatch 相同
      *.html 相同
    """
    # fnmatch 把 ** 当作 * 处理，对于 API path 场景（不含目录内嵌 . 和特殊字符）影响不大
    # 这里保持原样即可
    return pattern


def _http_method_matches(rule_methods: list[str], cm_method: str) -> bool:
    """判断 controller 方法的 HTTP method 是否命中规则的 http_methods。"""
    if "*" in rule_methods:
        return True
    return cm_method.upper() in (m.upper() for m in rule_methods)


def _path_matches_pattern(path: str, pattern: str) -> bool:
    """判断 path 是否匹配 Spring pattern。支持 /**, /*, *.html, 精确匹配等。"""
    import fnmatch
    # Spring pattern 和 fnmatch pattern 兼容性处理
    p = _spring_pattern_to_fnmatch(pattern)
    # 先用 fnmatch 试
    if fnmatch.fnmatch(path, p):
        return True
    # 也去掉尾部 / 再试（Spring 通常忽略尾部斜杠）
    if path.endswith("/") and fnmatch.fnmatch(path.rstrip("/"), p):
        return True
    if not path.endswith("/") and fnmatch.fnmatch(path + "/", p):
        return True
    # 兜底: 前缀匹配 + ** 后缀
    if p.endswith("/**"):
        prefix = p[:-3]
        if path.startswith(prefix):
            return True
    return False


def _apply_auth_rules_to_controllers(controllers: list[ControllerMethod], auth: dict) -> None:
    """通用修复：把 auth rules 应用到每个 ControllerMethod 的 auth_required。

    Spring Security / Shiro 的规则是按声明顺序匹配，最后一个匹配的规则生效。
    规则的 action 决定 auth_required:
      - permitAll / anonymous / access("permitAll") → auth_required = False
      - authenticated / fullyAuthenticated / hasRole / hasAuthority / access → auth_required = True

    如果只有部分规则（静态资源、OPTIONS 等 permitAll），其余接口保持默认 auth_required=True。
    """
    rules = auth.get("rules", [])
    if not rules:
        return  # 没有规则，保持默认 auth_required=True

    for cm in controllers:
        # 通用修复: 如果 ControllerMethod 已经被注解显式标记为 auth_required=False
        # (如 @Anonymous*Mapping), 保持不变，不让 auth rules 覆盖
        if cm.auth_required is False:
            continue

        # 重要：Spring Security / Shiro 都是"第一个匹配生效"（声明顺序，前面的规则先匹配）
        # 这里用 break 确保第一个匹配的规则生效，后面的不再覆盖
        for rule in rules:
            pattern = rule.get("pattern", "")
            http_methods = rule.get("http_methods", ["*"])
            action = rule.get("action", "")

            if not pattern:
                continue
            if not _http_method_matches(http_methods, cm.http_method):
                continue
            if not _path_matches_pattern(cm.full_path, pattern):
                continue

            # 命中规则
            if action in ("permitAll", "anonymous", "permissive"):
                cm.auth_required = False
            elif action in ("authenticated", "fullyAuthenticated", "authc", "user"):
                cm.auth_required = True
            elif action.startswith("has") or action == "access":
                cm.auth_required = True
                # P4-z: 从 URL 安全规则（hasRole/hasAuthority）提取所需角色，
                # 与注解角色合并去重，供下游生成对应角色的凭证。
                rule_roles = rule.get("role") or []
                if isinstance(rule_roles, list):
                    for rr in rule_roles:
                        if rr and rr not in cm.roles:
                            cm.roles.append(rr)
            # 其他 action 不改变 auth_required（保持默认）
            break  # 第一个匹配就生效，不再继续覆盖

    # 日志
    from collections import Counter
    auth_states = Counter(c.auth_required for c in controllers)
    log.info("    auth rules applied: permit_all=%d  authenticated=%d", auth_states.get(False, 0), auth_states.get(True, 0))


# ── Step 5.5: 响应格式检测 ────────────────────────────────────────────────

_SPRING_STATUS_CODES = {
    "OK": 200, "CREATED": 201, "ACCEPTED": 202, "NO_CONTENT": 204,
    "BAD_REQUEST": 400, "UNAUTHORIZED": 401, "FORBIDDEN": 403,
    "NOT_FOUND": 404, "METHOD_NOT_ALLOWED": 405, "CONFLICT": 409,
    "UNPROCESSABLE_ENTITY": 422, "INTERNAL_SERVER_ERROR": 500,
}


def _parse_status_expr(expr: str) -> int | None:
    """把 HttpStatus.CREATED / HttpStatus.OK.value() / 201 等表达式解析为状态码。"""
    m = re.search(r'HttpStatus\.([A-Z_]+)', expr)
    if m:
        return _SPRING_STATUS_CODES.get(m.group(1))
    m = re.search(r'\b(\d{3})\b', expr)
    if m:
        return int(m.group(1))
    return None


def _extract_success_value(java_files: list[str], top_wrapper: str,
                           wrapper_info: dict) -> tuple[int | None, str]:
    """从包装类/常量类源码中提取业务成功码。

    覆盖:
      - public static final int SUCCESS = 200;
      - public static final int SUCCESS = HttpStatus.OK.value();
      - enum ResultCode { SUCCESS(200, "操作成功") }
      - RuoYi 自定义 HttpStatus.SUCCESS = 200（包装类本身没有常量时回退扫描）
    """
    if not java_files:
        return None, ""

    def _scan(text: str) -> tuple[int | None, str]:
        for cm in re.finditer(
                r'(?:public|protected|private)?\s*static\s+final\s+'
                r'(?:int|Integer|long|Long)\s+'
                r'(?:SUCCESS|SUCCESS_CODE|CODE_SUCCESS)\s*=\s*([^;]+);', text):
            val = _parse_status_expr(cm.group(1))
            if val is not None:
                return val, f"static final int = {cm.group(1).strip()}"
        for em in re.finditer(r'\bSUCCESS\s*\(\s*(\d{1,3})\s*[,)]', text):
            return int(em.group(1)), f"enum SUCCESS({em.group(1)})"
        for em in re.finditer(r'\bSUCCESS\s*\(\s*HttpStatus\.([A-Z_]+)', text):
            val = _SPRING_STATUS_CODES.get(em.group(1))
            if val is not None:
                return val, f"enum SUCCESS(HttpStatus.{em.group(1)})"
        return None, ""

    # 1) 包装类自身文件优先
    wrapper_file = wrapper_info.get("file", "")
    if wrapper_file and os.path.isfile(wrapper_file):
        val, src = _scan(read_file(wrapper_file))
        if val is not None:
            return val, f"{top_wrapper}: {src}"

    # 2) 常量类 / 状态码类 / 枚举类（按文件名和类名收敛，避免误命中业务常量）
    candidate_re = re.compile(r'(?:Result|Response|Constants?|HttpStatus|ErrorCode|Code|Status)')
    for fp in java_files:
        base = os.path.basename(fp)
        if not candidate_re.search(os.path.splitext(base)[0]):
            continue
        if fp == wrapper_file:
            continue
        text = read_file(fp)
        if "SUCCESS" not in text:
            continue
        val, src = _scan(text)
        if val is not None:
            return val, f"{base}: {src}"
    return None, ""


def _extract_error_codes(
    java_files: list[str], success_value: int | None,
) -> tuple[list[int], list[int]]:
    """从常量类/枚举类源码提取业务错误码，供 modeler 生成"合法业务拒绝"白名单。

    覆盖:
      - public static final int XXX_ERROR = 40001;
      - enum ResultCode { XXX_NOT_FOUND(40401, "资源不存在") }
      - 枚举/常量名含 ERROR/FAIL/NOT_FOUND/FORBIDDEN/DENIED/INVALID/EXISTS 等语义
    只保留 4~5 位、且不等于成功码的整数，避免把 HTTP 状态码或业务枚举值混入。
    不依赖具体文件名：任何 Java 源文件中的错误码常量/枚举都会被收集。

    返回 (全部错误码, 权限类错误码)。权限类（名称含 FORBIDDEN/DENIED/UNAUTHORIZED/
    PERMISSION/NO_AUTH）单独返回：测试账号角色固定，管理端接口返回"无权限"属于
    环境限制而非接口缺陷，modeler 据此放宽无路径参数接口的断言。
    """
    if not java_files:
        return [], []
    name_re = re.compile(
        r'(ERROR|FAIL|NOT_FOUND|FORBIDDEN|DENIED|INVALID|EXISTS|UNAUTHORIZED|'
        r'NOT_CLAIMED|NOT_EXIST|NOT_OWNED|OCCUPIED|LIMIT|EXCEED|CONFLICT|REJECT|'
        r'UNAVAILABLE|EXPIRED|DUPLICATE|ILLEGAL|BAD_REQUEST|TIMEOUT|BUSY|LOCKED|'
        r'NOT_ENOUGH|OFF_SHELF|OFFLINE|DISABLED|INVALID_STATUS)', re.I)
    perm_re = re.compile(r'(FORBIDDEN|DENIED|UNAUTHORIZED|PERMISSION|NO_AUTH|NO_PERM)', re.I)
    codes: set[int] = set()
    perm_codes: set[int] = set()

    for fp in java_files:
        text = read_file(fp)
        if not text:
            continue
        # 常量：static final int XXX_ERROR = 40001;
        for cm in re.finditer(
                r'static\s+final\s+(?:int|Integer|long|Long)\s+(\w+)\s*=\s*(\d{4,5})\s*;', text):
            if name_re.search(cm.group(1)):
                codes.add(int(cm.group(2)))
                if perm_re.search(cm.group(1)):
                    perm_codes.add(int(cm.group(2)))
        # 枚举：NAME(40001, "msg") / NAME(40001)
        for em in re.finditer(r'\b([A-Z][A-Z0-9_]{2,})\s*\(\s*(\d{4,5})\s*[,)]', text):
            if name_re.search(em.group(1)):
                codes.add(int(em.group(2)))
                if perm_re.search(em.group(1)):
                    perm_codes.add(int(em.group(2)))

    codes.discard(success_value)
    perm_codes.discard(success_value)
    return sorted(codes), sorted(perm_codes)


def _infer_declared_status(cm: "ControllerMethod") -> int | None:
    """从方法上的 @ResponseStatus / ResponseEntity 用法推断成功状态码（无证据返回 None）。"""
    fp = getattr(cm, "source_file", "")
    if not fp or not os.path.isfile(fp):
        return None
    lines = read_file(fp).splitlines()
    start = max(0, cm.line - 4)
    window = "\n".join(lines[start:start + 40])

    m = re.search(r'@ResponseStatus\s*\(\s*(?:value\s*=|code\s*=)?\s*([A-Za-z0-9_.]+)', window)
    if m:
        val = _parse_status_expr(m.group(1))
        if val is not None:
            return val
    if re.search(r'ResponseEntity\.created\s*\(', window):
        return 201
    if re.search(r'ResponseEntity\.noContent\s*\(', window):
        return 204
    m = re.search(r'return\s+ResponseEntity\.status\s*\(\s*([A-Za-z0-9_.]+)', window)
    if m:
        return _parse_status_expr(m.group(1))
    return None


def detect_response_format(java_files: list[str]) -> dict:
    """扫描 Controller 返回类型，推断项目通用响应包装类的字段名。

    常见响应结构:
      - RuoYi AjaxResult  : { code: 0, msg: "success", data: ... }
      - Mall  CommonResult: { code: 200, message: "success", data: ... }
      - 若依  R           : { code: 200, msg: "...", data: ... }
      - Spring ResponseEntity: 无统一包装，直接返回对象
    """
    import re as _re
    from collections import Counter

    wrapper_classes = {}       # class_name -> { fields: [], package: ... }
    controller_returns = []    # 收集 Controller 方法的返回类型

    for fp in java_files:
        text = read_file(fp)
        # 找所有 class 定义 + 字段
        # 只扫描包含 success/ok/ok 等成功方法 且 failed/error/fail 等失败方法的类（大概率是 Result wrapper）
        has_success = "success" in text or "ok" in text
        has_failure = "failed" in text or "error" in text or "fail" in text
        if not (has_success and has_failure):
            continue

        # 找 public class 定义
        for class_m in _re.finditer(
                r'(?:public\s+)?class\s+(\w+)(?:<[^>]+>)?(?:\s+extends\s+[\w.]+(?:<[^>]+>)?)?(?:\s+implements\s+[\w., <>\[\]]+)?\s*\{',
                text):
            cls_name = class_m.group(1)
            if cls_name in ("Controller", "Service", "ServiceImpl", "Config", "Util", "Exception"):
                continue
            # 提取该类大括号范围内的字段
            brace_start = text.index("{", class_m.start()) if "{" in text[class_m.start():] else -1
            if brace_start < 0:
                continue
            # 简化: 找配对的 }
            depth = 0
            brace_end = brace_start
            for i in range(brace_start, len(text)):
                if text[i] == "{":
                    depth += 1
                elif text[i] == "}":
                    depth -= 1
                    if depth == 0:
                        brace_end = i
                        break
            class_body = text[brace_start:brace_end]

            # 同时收集 private/protected 字段 和 HashMap 子类的常量 key
            # private 字段: 如 Mall CommonResult 的 code/message/data
            # 常量 key:    如 RuoYi AjaxResult 的 CODE_TAG="code", MSG_TAG="msg"
            fields = []
            # 1) private/protected 实例字段（过滤 enum 内部的 value、常见噪音）
            _noisy_private = {"serialVersionUID", "log", "logger", "value", "ordinal"}
            for fm in _re.finditer(
                    r'(?:private|protected)\s+(?:static\s+)?(?:final\s+)?(?:[\w<>\[\], ]+)\s+(\w+)\s*[;=]',
                    class_body):
                fname = fm.group(1)
                if fname in _noisy_private:
                    continue
                fields.append(fname)

            # 2) HashMap 子类用的 public static final String XXX_TAG = "fieldname"
            for cm_tag in _re.finditer(
                    r'public\s+static\s+final\s+String\s+\w*(?:CODE|MSG|MESSAGE|DATA|STATUS|SUCCESS|ERROR|RESULT)\w*\s*=\s*"([^"]+)"',
                    class_body):
                fields.append(cm_tag.group(1))

            # 去重保序
            fields = list(dict.fromkeys(fields))

            # 过滤: 字段数 1~6 且包含 code/message/success/data 关键词的才是 wrapper
            known_resp_fields = {"code", "status", "success", "message", "msg", "data", "result", "payload", "token", "timestamp"}
            if 1 <= len(fields) <= 6 and set(fields) & known_resp_fields:
                wrapper_classes[cls_name] = {
                    "fields": fields,
                    "file": fp,
                }

    # 从 Controller 方法返回类型统计最常用的 wrapper
    wrapper_usage = Counter()
    for fp in java_files:
        text = read_file(fp)
        if not ("@RestController" in text or "@Controller" in text):
            continue
        for cm in _re.finditer(
                r'(?:public|protected)\s+([\w<>\[\], ]+?)\s+\w+\s*\([^)]*\)\s*(?:throws\s+[\w., ]+)?\s*\{',
                text):
            ret_type = cm.group(1).strip()
            # 提取类名（去掉泛型参数）
            cls_short = _re.sub(r'<.*>', '', ret_type).strip().split()[-1] if ret_type else ""
            # 如果是已知 wrapper 或包含 Result/Response/R 关键词
            if cls_short in wrapper_classes or (
                    len(cls_short) <= 12 and
                    ("Result" in cls_short or "Response" in cls_short or cls_short in ("R", "RespVO"))
            ):
                wrapper_usage[cls_short] += 1

    if not wrapper_usage and not wrapper_classes:
        log.info("  response_format: 未检测到统一响应包装类（可能直接返回对象）")
        return {
            "detected": False,
            "pattern": "direct_object",
            "fields": {},
            "success_value": None,
            "success_value_source": "",
            "note": "项目可能直接返回 ResponseEntity 或对象，无统一包装",
        }

    # 取使用最多的 wrapper
    top_wrapper = wrapper_usage.most_common(1)[0][0] if wrapper_usage else (
        list(wrapper_classes.keys())[0] if wrapper_classes else "")

    wrapper_info = wrapper_classes.get(top_wrapper, {})
    fields = wrapper_info.get("fields", [])

    # 推断各字段语义
    code_field = ""
    message_field = ""
    data_field = ""
    success_field = ""
    for f in fields:
        fl = f.lower()
        if fl in ("code", "status"):
            code_field = f
        elif fl in ("message", "msg", "errmsg", "error_message", "messageText"):
            message_field = f
        elif fl in ("data", "result", "payload", "content", "body"):
            data_field = f
        elif fl in ("success", "ok"):
            success_field = f

    # 如果没找到 wrapper 但有 success 方法，默认推断
    if not fields:
        code_field = "code"
        message_field = "message"
        data_field = "data"

    # 业务成功码：从包装类/常量类源码提取，供 modeler 生成断言（不再用 0 兜底）
    success_value, success_value_source = _extract_success_value(
        java_files, top_wrapper, wrapper_info)

    # 业务错误码：从常量类/枚举类源码提取，供 modeler 生成"合法业务拒绝"白名单，
    # 避免把项目自定义错误码硬编码进模型层。
    error_codes, permission_error_codes = _extract_error_codes(java_files, success_value)

    fmt = {
        "detected": True,
        "wrapper_class": top_wrapper,
        "code_field": code_field,
        "message_field": message_field,
        "data_field": data_field,
        "success_field": success_field,
        "success_value": success_value,
        "success_value_source": success_value_source,
        "error_codes": error_codes,
        "permission_error_codes": permission_error_codes,
        "all_fields": fields,
        "pattern": top_wrapper,
        "usage_count": wrapper_usage.most_common(1)[0][1] if wrapper_usage else 0,
    }
    log.info("  response_format: %s → code=%s, msg=%s, data=%s, success_value=%s (usage=%d)",
             top_wrapper, code_field, message_field, data_field,
             success_value if success_value is not None else "unknown",
             fmt["usage_count"])
    return fmt


# ── Step 6: OpenAPI 生成 ────────────────────────────────────────────

def generate_openapi(controllers: list[ControllerMethod], db_config: dict,
                     registry: dict | None = None,
                     response_format: dict | None = None) -> dict:
    """生成 OpenAPI 3.0 文档。

    增强: 当 registry 可用时，从 interfaces[].request.body_fields 聚合 DTO schema，
         从 response_format 生成统一响应包装 schema。
    """
    openapi = {
        "openapi": "3.0.3",
        "info": {"title": "API Registry OpenAPI", "version": "1.0.0"},
        "paths": {},
        "components": {"securitySchemes": {
            "bearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
        }},
    }

    # ── 增强: 从 registry 聚合 DTO → components.schemas ──
    dto_schemas: dict[str, dict] = {}
    resp_wrapper_schema = None
    if registry:
        _TF_MAP = {
            "string": {"type": "string"},
            "integer": {"type": "integer"},
            "long": {"type": "integer", "format": "int64"},
            "double": {"type": "number", "format": "double"},
            "float": {"type": "number", "format": "float"},
            "boolean": {"type": "boolean"},
            "date": {"type": "string", "format": "date"},
            "datetime": {"type": "string", "format": "date-time"},
            "array": {"type": "array"},
        }

        for intf in registry.get("interfaces", []):
            bt = intf.get("request", {}).get("body_type", "")
            bfs = intf.get("request", {}).get("body_fields", [])
            if bt and bfs and bt not in dto_schemas:
                properties = {}
                required_fields = []
                for f in bfs:
                    fname = f.get("name", f.get("json_name", ""))
                    if not fname:
                        continue
                    ftype = f.get("type", "string")
                    properties[fname] = _TF_MAP.get(ftype, {"type": "string"})
                    if f.get("required"):
                        required_fields.append(fname)
                schema = {"type": "object", "properties": properties}
                if required_fields:
                    schema["required"] = required_fields
                dto_schemas[bt] = schema

        # 生成统一响应包装 schema
        if response_format and response_format.get("detected"):
            rf = response_format
            wrapper_name = rf.get("wrapper_class", "ApiResponse")
            props = {}
            if rf.get("code_field"):
                props[rf["code_field"]] = {"type": "integer", "description": "状态码"}
            if rf.get("message_field"):
                props[rf["message_field"]] = {"type": "string", "description": "提示信息"}
            if rf.get("data_field"):
                props[rf["data_field"]] = {"description": "业务数据"}
            if props:
                resp_wrapper_schema = {
                    "type": "object",
                    "description": f"统一响应包装 ({wrapper_name})",
                    "properties": props,
                }

    for cm in controllers:
        path_entry = openapi["paths"].setdefault(cm.full_path, {})
        params = []
        for pp in cm.path_params:
            params.append({"name": pp.name, "in": "path", "required": pp.required, "schema": {"type": pp.type}})
        for qp in cm.query_params:
            params.append({"name": qp.name, "in": "query", "required": qp.required, "schema": {"type": qp.type}})
        method_entry = {
            "operationId": f"{cm.controller}_{cm.method_name}",
            "summary": cm.description or cm.method_name,
            "parameters": params,
            "responses": {"200": {"description": "Success"}},
        }
        if cm.body_type:
            ref = f"#/components/schemas/{cm.body_type}"
            schema = {"$ref": ref} if cm.body_type in dto_schemas else {"type": "object"}
            method_entry["requestBody"] = {
                "required": True,
                "content": {"application/json": {"schema": schema}}
            }
        if cm.auth_required:
            method_entry["security"] = [{"bearerAuth": []}]

        # 增强: 响应 schema 引用统一包装
        if resp_wrapper_schema:
            method_entry["responses"]["200"] = {
                "description": "Success",
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ApiResponse"}}}
            }

        path_entry[cm.http_method.lower()] = method_entry

    # 汇总 schemas
    all_schemas = dict(dto_schemas)
    if resp_wrapper_schema:
        all_schemas["ApiResponse"] = resp_wrapper_schema
    if all_schemas:
        openapi["components"]["schemas"] = all_schemas

    return openapi


# ── Step 7: 生成 api_registry.json ──────────────────────────────────

# P2 修复：path_inference 会把 URL 动词段（/add, /edit, /remove, /login, /upload...）
# 推断为数据库表，但数据库表几乎不会叫 adds / edits / removes 这种动词形式。
# 这里定义常见"动词型伪表"黑名单，过滤掉 path_inference 的错误推断。
_FAKE_TABLE_BLACKLIST = {
    # CRUD 动词
    "add", "adds", "added", "adding",
    "edit", "edits", "edited", "editing", "edt",
    "remove", "removes", "removed", "removing", "delete", "deletes", "deleted",
    "deletebyids", "deletebyid", "deleteby", "deletebatch", "deleteall", "del",
    "update", "updates", "updated", "updating", "upd",
    "insert", "inserts", "inserted", "inserting", "ins",
    "save", "saves", "saved", "saving",
    "create", "creates", "created", "creating",
    "modify", "modifies", "modified", "modifying", "mod",
    "operate", "operates", "operated", "operating", "ops",
    "batch", "batches", "importbatch", "deletebatch", "batchsave",
    "export", "exports", "exported", "exporting",
    "import", "imports", "imported", "importing",
    "download", "downloads", "downloaded", "downloading",
    "upload", "uploads", "uploaded", "uploading",
    "send", "sends", "sent", "sending",
    "receive", "receives", "received", "receiving",
    # 查询动词
    "list", "lists", "listed", "listing", "lst",
    "query", "queries", "queried", "querying", "qry",
    "search", "searches", "searched", "searching", "srch",
    "find", "finds", "found", "finding",
    "get", "gets", "got", "getting",
    "select", "selects", "selected", "selecting", "sel",
    "fetch", "fetches", "fetched", "fetching",
    "load", "loads", "loaded", "loading",
    "info", "infos", "detail", "details", "dtl",
    "status", "states", "state",
    "test", "tests", "tested", "testing", "demo", "sample",
    # 页面/UI 相关
    "index", "home", "main", "welcome", "dashboard",
    "page", "pages", "view", "views", "render",
    "form", "forms", "dialog", "dialogs",
    "layout", "layouts", "icons", "button", "buttons",
    "tree", "trees", "menu", "menus",
    # 认证
    "login", "logins", "logged", "logging",
    "logout", "logouts", "logouting",
    "register", "registers", "registered", "registering", "signup",
    "signin", "signins", "signout", "signouts",
    "refresh", "refreshes", "refreshed", "refreshing",
    "captcha", "code", "codes", "token", "tokens",
    # 其他常见
    "start", "starts", "started", "starting",
    "stop", "stops", "stopped", "stopping",
    "pause", "pauses", "paused", "pausing",
    "resume", "resumes", "resumed", "resuming",
    "restart", "restarts", "restarted", "restarting",
    "check", "checks", "checked", "checking",
    "validate", "validates", "validated", "validating",
    "verify", "verifies", "verified", "verifying",
    "change", "changes", "changed", "changing",
    "changestatus", "changepassword", "changeemail",
    "reset", "resets", "reseted", "resetting",
    "approve", "approves", "approved", "approving",
    "reject", "rejects", "rejected", "rejecting",
    "submit", "submits", "submitted", "submitting",
    "confirm", "confirms", "confirmed", "confirming",
    "cancel", "cancels", "canceled", "cancelling",
    "close", "closes", "closed", "closing",
    "open", "opens", "opened", "opening",
    "lock", "locks", "locked", "locking", "unlock", "unlocks",
    "enable", "enables", "enabled", "enabling",
    "disable", "disables", "disabled", "disabling",
    "cache", "caches", "cached", "caching", "clear", "clears",
    "config", "configs", "settings", "setting",
    "datas", "data", "datum", "dummies",
    "others", "other", "misc", "miscs",
    "tables", "datatable", "datatables", "grid", "grids",
    "jobs", "job", "task", "tasks", "schedule", "schedules",
    "logs", "log", "history", "histories",
}


def _filter_fake_db_ops(ops: list[dict], cm) -> list[dict]:
    """
    过滤 path_inference 推断的"动词型伪表"。

    规则：
    1. 只过滤 via="path_inference" 的项
    2. 如果推断的 table 在 _FAKE_TABLE_BLACKLIST 里，就删掉
    3. 同时过滤：operation 看起来像动词但 table 也像动词（双重不确定）
    """
    if not ops:
        return ops

    filtered = []
    for op in ops:
        if op.get("via") != "path_inference":
            filtered.append(op)
            continue

        table = (op.get("table", "") or "").lower().strip()
        if not table:
            continue  # 空表名直接丢

        # 黑名单精确匹配
        if table in _FAKE_TABLE_BLACKLIST:
            continue

        # 额外启发式：表名以 -status, -password 结尾
        if table.endswith("status") or table.endswith("password") or table.endswith("email"):
            continue

        # 保留
        filtered.append(op)

    return filtered


def _is_page_controller(cm) -> bool:
    """
    判断 Controller 方法是否是"返回 JSP/Thymeleaf 页面"的（而非 REST API）。

    判定逻辑（按优先级）：
    1. 整个类文件有 @RestController → 不是（全 REST）
    2. 当前方法有 @ResponseBody（向上回溯方法前的注解区）→ 不是
    3. 类是纯 @Controller 且当前方法无 @ResponseBody → 可能是页面，再看 return 语句
       - return "redirect:xxx" / "forward:xxx" / "template/path" → 是页面
    """
    src = cm.source_file and read_file(cm.source_file) or ""
    if not src:
        return False

    # 整个类是 @RestController → 全 REST
    if "@RestController" in src:
        return False

    # 找当前方法的位置，向上回溯注解
    import re as _re
    lines = src.splitlines()
    # cm.line 是 1-based
    method_start = cm.line - 1  # 转 0-based
    if method_start < 0 or method_start >= len(lines):
        return False

    # 向上扫描，找 @ResponseBody 或 @GetMapping/@PostMapping 等
    for i in range(method_start, max(0, method_start - 30), -1):
        line = lines[i].strip()
        if "@ResponseBody" in line:
            return False  # 这个方法有 @ResponseBody → 不是 page controller
        # 遇到方法声明/括号/return 之前的代码 → 停止往上找
        if line.startswith("public ") or line.startswith("private ") or line.startswith("protected "):
            if "(" in line:
                break

    # 到这里：类不是 @RestController，方法也没有 @ResponseBody → 可能是页面
    # 再看方法体里的 return 语句
    idx = src.find(f"{cm.method_name}(")
    if idx < 0:
        return False
    block_start = src.find("{", idx)
    if block_start < 0:
        return False
    # 取方法体内容（找匹配的 }）
    depth = 0
    body_end = block_start
    for j in range(block_start, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                body_end = j
                break
    body = src[block_start:body_end]
    returns = _re.findall(r"return\s+\"([^\"]+)\"", body)
    for r in returns:
        if r.startswith("redirect:") or r.startswith("forward:"):
            return True
        # 形如 "system/config/add" 的模板路径
        if "/" in r and not r.startswith("/") and "redirect" not in r.lower() and "forward" not in r.lower():
            return True

    return False


def build_registry(
    controllers: list[ControllerMethod],
    db_ops: dict,
    tables: list[dict],
    auth: dict,
    db_config: dict,
    source_path: str,
    input_audit: dict,
    exception_mappings: list[dict] | None = None,
    java_files: list[str] | None = None,
    response_format: dict | None = None,
    remote_calls: dict | None = None,
) -> dict:
    _dto_cache: dict[str, list[dict]] = {}
    interfaces = []
    for cm in controllers:
        key = f"{cm.method_name}::{cm.full_path}"
        ops = db_ops.get(key, [])
        # ── P2: 过滤 path_inference 推断的"动词型伪表" ──
        ops = _filter_fake_db_ops(ops, cm)
        # ── P2.5: Demo/Template Controller 的 path_inference 全部丢弃 ──
        # 这些 Controller 返回 HTML/模板，不操作数据库，path_inference 只会瞎猜
        _demo_ctl_blacklist = (
            "Demo", "demo", "Template", "template", "Preview", "preview",
        )
        _demo_path_blacklist = (
            "demo", "template", "preview",
        )
        _is_demo_ctl = any(kw in (cm.controller or "") for kw in _demo_ctl_blacklist)
        _is_demo_path = any(kw in (cm.full_path or "").lower() for kw in _demo_path_blacklist)
        if _is_demo_ctl or _is_demo_path:
            # 丢弃所有 path_inference 来源的 ops，只保留 AST trace 的真实 DB 操作
            ops = [op for op in ops if op.get("via") != "path_inference"]
        request_obj = {
            "body_type": cm.body_type or "",
            "body_is_dto": cm.body_is_dto,
            "fields": [],
            "body_fields": [],
            "path_params": [
                {"name": p.name, "type": p.type, "required": p.required, "source": p.source}
                for p in cm.path_params
            ],
            "query_params": [
                {"name": p.name, "type": p.type, "required": p.required, "source": p.source}
                for p in cm.query_params
            ],
            "file_params": [
                {"name": p.name, "type": "file", "required": True, "source": "file"}
                for p in getattr(cm, "file_params", []) or []
            ],
        }
        if getattr(cm, "consumes", None):
            request_obj["consumes"] = list(cm.consumes)
        if cm.body_type:
            request_obj["body_type"] = cm.body_type
        if cm.body_is_dto and java_files:
            dto_fields = _resolve_dto_fields(cm.body_type, java_files, _dto_cache)
            visible = [f for f in dto_fields if not f.get("ignored")]
            request_obj["body_fields"] = visible
            request_obj["body_fields_total"] = len(dto_fields)
            request_obj["body_fields_inherited"] = sum(1 for f in dto_fields if f.get("inherited_from"))
        elif getattr(cm, "map_body_keys", None) and not request_obj.get("body_fields"):
            # @RequestBody Map 无 DTO 字段：以方法体读取的键名作为占位字段，
            # 避免请求体缺键导致服务端 NPE 兜底 500（服务端契约未知，不臆造嵌套结构）
            request_obj["body_fields"] = [
                {"name": k, "type": "string", "required": False, "source": "map_body_key"}
                for k in cm.map_body_keys
            ]
            # D1：请求侧约束驱动取值（可选）。复用响应侧 Observation→Confirmation，
            # 只挂 confirmed 约束，避免把不可判定约束用于生成"业务合法值"。
            if _DETECTOR_REQUEST_CONSTRAINTS:
                _cand = _extract_response_constraints(cm.body_type, java_files)
                _conf = _confirm_response_constraints(
                    _cand, api_desc=f"{cm.http_method} {cm.full_path}",
                    use_llm=_DETECTOR_LLM_CONFIRM) if _cand else []
                _by_field = {c.get("field"): c.get("constraints") or []
                             for c in _conf if c.get("field")}
                for _f in visible:
                    _name = _f.get("json_name") or _f.get("name")
                    if _name in _by_field and _by_field[_name]:
                        _f["constraints"] = _by_field[_name]
        response_obj = {
            "primary_type": cm.returns_entity or cm.returns_async or "",
            "status_codes": [200, 400, 401, 500],
            # 仅记录源码证据（@ResponseStatus / ResponseEntity）；None 表示未知，下游不得臆断 201/204
            "status_code": _infer_declared_status(cm),
            "body_fields": [],
            "body_type_fixed": False,
        }
        # 通用修复: 从返回类型追踪 DTO 字段（Response body_fields）
        resp_type_raw = cm.returns_entity or ""
        if resp_type_raw and java_files:
            # 从泛型里提取 DTO 类型：ResponseEntity<T> / List<T> / Page<T> / Mono<T> 等
            dto_type = _extract_inner_generic(resp_type_raw) or resp_type_raw
            # 过滤包装类型（ResponseEntity、Result、R、AjaxResult 等）
            if dto_type and dto_type not in JAVA_TYPE_MAP:
                dto_fields = _resolve_dto_fields(dto_type, java_files, _dto_cache)
                visible = [f for f in dto_fields if not f.get("ignored")]
                if visible:
                    response_obj["body_fields"] = visible
                    response_obj["body_type_fixed"] = True
                # 4.3: RBCTest OC 约束挖掘（Observation → Confirmation）
                candidates = _extract_response_constraints(dto_type, java_files)
                if candidates:
                    confirmed = _confirm_response_constraints(
                        candidates, api_desc=f"{cm.http_method} {cm.full_path}",
                        use_llm=_DETECTOR_LLM_CONFIRM,
                    )
                    response_obj["constraints"] = {
                        "source": "rbctest_oc",
                        "candidates": candidates,
                        "confirmed": confirmed,
                        "confirmed_count": len(confirmed),
                    }
        interfaces.append({
            "id": f"{cm.http_method} {cm.full_path}@{cm.controller}:{cm.line}",
            "controller": cm.controller,
            "method": cm.http_method,
            "path": cm.path,
            "full_path": cm.full_path,
            "line": str(cm.line),
            "description": cm.description,
            "auth_required": cm.auth_required,
            # ── P0-3: 接口级 permissions/roles（Controller + Service 双层穿透） ──
            "permissions": getattr(cm, "permissions", []),
            "roles": getattr(cm, "roles", []),
            "annotation_sources": getattr(cm, "annotation_sources", []),
            "async": cm.returns_async,
            "location": cm.location,
            "source_file": cm.source_file or cm.location,
            "profiles": cm.profiles,
            "conditional": cm.conditional,
            "condition_expression": cm.condition_expression,
            "request": request_obj,
            "response": response_obj,
            "db": {"tables_touched": ops},
            "remote_calls": (remote_calls or {}).get(key, []),
            "exceptions": [],
            "exception_mappings": exception_mappings or [],
            "negative_scenarios": _infer_negative_scenarios(cm),
            "evidence_kind": "fact",
            # ── P2: 新增控制器类型标记，下游可据此过滤非 API 接口 ──
            "is_page_controller": _is_page_controller(cm),
        })
    cross_deps = []
    for t in tables:
        for col in t["columns"]:
            if col["name"].endswith("_id") and col["pk"] is False:
                ref_table = col["name"][:-3] + "s"
                cross_deps.append({"from": ref_table, "to": t["name"], "type": "FK"})
                col["fk_from"] = ref_table
                if ref_table not in t["referenced_by"]:
                    t["referenced_by"].append(ref_table)
    param_flows = _infer_param_flows(interfaces)
    log.info("  param_flows: %d 条（同表/同前缀 producer→consumer）", len(param_flows))
    registry = {
        "input_audit": input_audit,
        "doubts": [],
        "exception_mappings": exception_mappings or [],
        "project": {
            "path": source_path,
            "db_type": db_config["db_type"],
            "db_name": db_config.get("db_name", ""),
            "port": db_config["port"],
            "server_port": db_config.get("server_port", 8080),
            "context_path": db_config.get("context_path", ""),
            "active_profile": db_config.get("active_profile", "default"),
            "config_profiles": db_config.get("config_profiles", {}),
            # 请求体/上传大小上限：存在该配置时 N7_001（请求体过大）才可能被服务端
            # 确定性拒绝；未配置时服务端通常接受大 body，"过大"规则不适用。
            "request_size_limit": db_config.get("multipart_max_size", "") or "",
            "spring_boot_version": db_config.get("spring_boot_version", ""),
            "total_interfaces": len(interfaces),
            "async_interfaces": sum(1 for c in controllers if c.returns_async),
            "profiled_interfaces": sum(1 for c in controllers if c.profiles != ["*"]),
            "permit_all_patterns": db_config.get("permit_all_patterns", []),
        },
        "interfaces": interfaces,
        "tables": tables,
        "auth": {"rules": auth.get("rules", []), "jwt_header": auth.get("jwt_header", "Authorization"),
                 "jwt_prefix": auth.get("jwt_prefix", "Bearer "), "secret_source": auth.get("secret_source", ""),
                 "expiration_ms": auth.get("expiration_ms", 0),
                 # 补全 scan_auth 识别到的框架标签（下游可据此判断 auth_required 的可信度）
                 "frameworks": auth.get("frameworks", [])},
        "cross_table_deps": cross_deps,
        "param_flows": param_flows,
        "auth_flow": auth.get("flow", {}),
        "response_format": response_format or {},
        # HTTP 状态码策略：统一包装类项目（业务码在 body）恒返回 200；
        # 否则按真实 HTTP 状态码断言。下游不得在无证据时臆断 201/204。
        "http_status": {
            "strategy": "body_code" if (response_format or {}).get("detected") else "http_status",
            "default_success": 200,
            "success_code": (response_format or {}).get("success_value"),
            "note": "body_code: HTTP 200 + body 业务码；http_status: 使用源码推断/默认 200",
        },
    }
    return registry


def _infer_negative_scenarios(cm: ControllerMethod) -> list[dict]:
    rules = []
    # P1-1: 规则适用性门控 —— 仅对接口实际具备的输入形态生成对应负向规则，
    # 避免为“公开/无输入”接口生成不可能成立的负向断言（假失败）。
    has_body = bool(cm.body_type)
    has_path = bool(cm.path_params)
    has_query = bool(cm.query_params)
    has_input = has_body or has_path or has_query
    is_auth = bool(getattr(cm, "auth_required", True))

    # N1_001 缺失必填参数：仅当存在必填输入（body/path/query）时才可能被拒绝
    if has_input:
        rules.append({"rule": "N1_001", "description": "缺失必填参数", "param_override": {}, "expected_status": 400, "evidence": f"接口 {cm.full_path} 有 path 或 body 必填字段", "evidence_kind": "inference"})
    if cm.path_params:
        rules.append({"rule": "N1_002", "description": "path 参数非法值", "param_override": {}, "expected_status": 400, "evidence": "path 参数类型校验", "evidence_kind": "inference"})
    if cm.query_params:
        rules.append({"rule": "N1_003", "description": "query 参数缺失/非法", "param_override": {}, "expected_status": 400, "evidence": "query 参数校验", "evidence_kind": "inference"})
    # N2_001/N2_002 鉴权：仅当接口确实要求鉴权时才可被拒绝，公开接口不生成
    if is_auth:
        rules.append({"rule": "N2_001", "description": "未授权访问", "param_override": {}, "expected_status": 401, "evidence": "auth_required=true", "evidence_kind": "inference"})
        rules.append({"rule": "N2_002", "description": "过期/无效 token", "param_override": {}, "expected_status": 401, "evidence": "auth_required=true", "evidence_kind": "inference"})
    if cm.body_type:
        rules.append({"rule": "N3_001", "description": "body 字段类型错误", "param_override": {}, "expected_status": 400, "evidence": f"有 body type {cm.body_type}", "evidence_kind": "inference"})
        rules.append({"rule": "N3_002", "description": "body JSON 格式错误", "param_override": {}, "expected_status": 400, "evidence": "body content-type", "evidence_kind": "inference"})
    if cm.http_method == "POST":
        rules.append({"rule": "N4_001", "description": "重复创建（唯一约束冲突）", "param_override": {}, "expected_status": 409, "evidence": "POST 可能有唯一字段", "evidence_kind": "inference"})
    # N5_001/N5_002 不存在记录：仅当有路径参数指向资源时才有意义
    if cm.http_method in ("PUT", "PATCH") and cm.path_params:
        rules.append({"rule": "N5_001", "description": "更新不存在记录", "param_override": {}, "expected_status": 404, "evidence": "PUT/PATCH 操作路径参数", "evidence_kind": "inference"})
    if cm.http_method == "DELETE" and cm.path_params:
        rules.append({"rule": "N5_002", "description": "删除不存在记录", "param_override": {}, "expected_status": 404, "evidence": "DELETE 操作路径参数", "evidence_kind": "inference"})
    # N6_001 跨用户数据隔离：仅当有路径参数指向用户资源且要求鉴权
    if is_auth and cm.path_params:
        rules.append({"rule": "N6_001", "description": "跨用户数据隔离", "param_override": {}, "expected_status": 403, "evidence": "多租户场景", "evidence_kind": "inference"})
    # N7_001 请求体过大：仅当有请求体时才可能触发 413
    if has_body:
        rules.append({"rule": "N7_001", "description": "请求体过大", "param_override": {}, "expected_status": 413, "evidence": "框架默认限制", "evidence_kind": "inference"})
    # N8_001 由 analyzer 统一匹配（需结合同路径已注册方法选择真正不支持的方法），
    # detector 不再预置，避免 analyzer 因去重而沿用错误的 method_override。

    return rules


def _path_prefix(intf_id: str) -> str:
    m = re.match(r"\w+\s+/([^/]+)", intf_id)
    return m.group(1) if m else ""


def _infer_param_flows(interfaces: list[dict]) -> list[dict]:
    flows = []

    table_groups: dict[str, list[dict]] = {}
    prefix_groups: dict[str, list[dict]] = {}
    for i in interfaces:
        for t in i.get("db", {}).get("tables_touched", []):
            tbl = t.get("table", "")
            if tbl:
                table_groups.setdefault(tbl, []).append(i)
        pfx = _path_prefix(i["id"])
        if pfx and pfx not in ("common", "demo"):
            prefix_groups.setdefault(pfx, []).append(i)

    seen_pairs: set[tuple[str, str, str]] = set()

    def _try_add_flow(producer: dict, consumer: dict, tables: list[str] | None = None):
        p_intf = producer["id"]
        c_intf = consumer["id"]
        key = (p_intf, c_intf)
        if key in seen_pairs:
            return
        seen_pairs.add(key)

        path_params = consumer["request"].get("path_params", [])
        query_params = consumer["request"].get("query_params", [])
        all_params = path_params + query_params
        if not all_params:
            return

        entity_singular = singularize(_path_prefix(p_intf))
        param_name = ""
        for pp in all_params:
            pname = pp.get("name", "") if isinstance(pp, dict) else pp
            if not pname:
                continue
            if entity_singular and (pname == "id" or pname.endswith("_id") or pname == entity_singular + "Id"):
                param_name = pname
                break
        if not param_name:
            for pp in all_params:
                pname = pp.get("name", "") if isinstance(pp, dict) else pp
                if re.search(r"[Ii]d$", pname):
                    param_name = pname
                    break
        if not param_name:
            return

        entity_name = _path_prefix(p_intf)
        response_field_candidates = [
            f"data.{entity_singular}Id" if entity_singular else "data.id",
            "data.id", "data.Id",
            f"data.{entity_name}Id",
            "id",
        ]

        for rf in response_field_candidates:
            if (p_intf, c_intf, rf, param_name) in seen_pairs:
                continue
            seen_pairs.add((p_intf, c_intf, rf, param_name))
            flows.append({
                "from": {"api": p_intf, "field": rf},
                "to": {"api": c_intf, "param": param_name},
                "transform": "direct",
                "evidence_kind": "heuristic",
            })
            break

    for tbl, intfs in table_groups.items():
        writers = [i for i in intfs
                   if any(t.get("operation") in ("INSERT", "UPDATE", "DELETE")
                          for t in i.get("db", {}).get("tables_touched", []))]
        readers = [i for i in intfs
                   if i["method"] in ("GET", "PUT", "DELETE")
                   and writers and i != writers[0]]
        for w in writers:
            for r in readers:
                if w["id"] != r["id"]:
                    _try_add_flow(w, r, [tbl])

    for pfx, intfs in prefix_groups.items():
        writers = [i for i in intfs if i["method"] in ("POST",)]
        consumers = [i for i in intfs
                     if i["method"] in ("GET", "PUT", "DELETE")
                     and any(isinstance(pp, dict) and pp.get("name")
                              for pp in i["request"].get("path_params", []))]
        for w in writers:
            for c in consumers:
                if w["id"] != c["id"]:
                    _try_add_flow(w, c)

    return flows


# ── 主入口 ──────────────────────────────────────────────────────────

# 4.3: RBCTest OC Confirmation 阶段的可选 LLM 开关（全局，由 --llm-confirm 设置）
_DETECTOR_LLM_CONFIRM = False

# D1：请求侧约束驱动取值（全局，由 --request-constraints 设置）。默认关闭，
# 不传开关时 request.body_fields 不新增 constraints 字段，产物字节级不变。
_DETECTOR_REQUEST_CONSTRAINTS = False


def main() -> int:
    ap = argparse.ArgumentParser(description="api-interface-detector v5")
    ap.add_argument("--backend", required=True, help="Spring Boot 项目根目录")
    ap.add_argument("--frontend", default=None,
                    help="可选前端项目路径，多个用逗号分隔: path1,path2  (支持 N:M 多对多)")
    ap.add_argument("--gateway", default=None,
                    help="可选 API Gateway 配置路径 (Spring Cloud Gateway / Kong 等)")
    ap.add_argument("--focus", default=None, help="定向扫描 glob（逗号分隔）")
    ap.add_argument("--output", required=True, help="输出目录")
    ap.add_argument("--feedback", default=None,
                    help="可选：runner/pipeline 产出的 feedback.json，用于剪枝/晋升链路")
    ap.add_argument("--llm-confirm", action="store_true",
                    help="4.3: RBCTest OC Confirmation 阶段启用可选 LLM 语义确认（未接入 LLM 时回退规则确认）")
    ap.add_argument("--request-constraints", action="store_true",
                    help="D1：复用响应侧约束挖掘，把 @Size/@Pattern/@Min/@Max 等写入 "
                         "request.body_fields[].constraints（默认关闭，不传时产物不变）")
    ap.add_argument("--business-knowledge", default=None,
                    help="可选：人工确认业务知识库 business_knowledge.json 路径；"
                         "缺省时自动发现输出目录下同名文件。合并优先级 人工确认>源码推断>机器反馈，不改写 confidence")
    ap.add_argument("--no-business-knowledge", action="store_true",
                    help="关闭人工业务知识合并（默认开启，无文件则原逻辑不变）")
    ap.add_argument("--incremental", action="store_true",
                    help="B3：增量接口索引（默认关）。复用输出目录下 api_registry.json 的 "
                         "first_seen/last_seen 历史，标注新增/变更/消失接口，不改变接口集合")
    ap.add_argument("--no-implicit-constraints", action="store_true",
                    help="关闭源码隐式约束探测（默认开启）。探测软删除/乐观锁/唯一键/"
                         "配置默认值/事务·定时·MQ，只落 registry 不改 confidence")
    args = ap.parse_args()

    global _DETECTOR_LLM_CONFIRM
    _DETECTOR_LLM_CONFIRM = args.llm_confirm
    global _DETECTOR_REQUEST_CONSTRAINTS
    _DETECTOR_REQUEST_CONSTRAINTS = args.request_constraints

    backend = args.backend
    if not os.path.isdir(backend):
        log.error("backend path 不存在: %s", backend)
        return 2

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    focus_files = None
    if args.focus:
        focus_files = [f.strip() for f in args.focus.split(",") if f.strip()]

    log.info("Step 0: Evidence Contract 审计")
    input_audit = {
        "known": 0, "missing": 0, "conflicting": 0, "stale": 0,
        "out_of_scope": 0, "assumptions": 0, "notes": [],
    }

    log.info("Step 1: DB 配置识别")
    db_config = scan_db_config(backend)
    log.info("  db_type=%s  db_name=%s  port=%s", db_config.get("db_type"), db_config.get("db_name"), db_config.get("port"))

    java_files = glob_java_files(backend, focus_files)
    log.info("  扫描 %d 个 .java 文件", len(java_files))

    # ── 通用修复 1: 预扫描自定义 Mapping 注解，merge 到全局 HTTP_METHOD_MAP ──
    _custom_map, _permit_annos = discover_custom_mapping_annotations(java_files)
    if _custom_map:
        log.info("  发现 %d 个自定义 Mapping 注解: %s", len(_custom_map), ", ".join(_custom_map.keys()))
        HTTP_METHOD_MAP.update(_custom_map)
        # 同步到 ast_scanner（如果后面会用到）
        try:
            import ast_scanner as _ast_scanner
            _ast_scanner.HTTP_METHOD_MAP.update(_custom_map)
            # 通用修复 R1: 同步免鉴权注解集合，让 ASTBridge 也能通用识别
            _ast_scanner.PERMIT_ANNOTATIONS.update(_permit_annos)
        except ImportError:
            pass

    # ── 预扫描 Mapper XML: 先拿 resultMap type → table 映射，用于 AST Entity 识别 ──
    xml_entity_map: dict[str, str] = {}
    mapper_xmls_pre = _glob_mapper_xmls(backend)
    if mapper_xmls_pre:
        import re as _pre_re
        for fp in mapper_xmls_pre:
            txt = read_file(fp)
            for rm_match in _pre_re.finditer(
                    r'<resultMap\b([^>]*)>(.*?)</resultMap>', txt, _pre_re.DOTALL | _pre_re.IGNORECASE):
                rm_attrs = rm_match.group(1)
                type_m = _pre_re.search(r'type\s*=\s*["\']?([\w$.]+)', rm_attrs, _pre_re.IGNORECASE)
                if not type_m:
                    continue
                entity_short = type_m.group(1).rsplit(".", 1)[-1]
                # 从同文件 SQL 里推断表名
                table_name = ""
                for tag, attrs, body in _XML_SQL_TAG_RE.findall(txt):
                    tables_in_file = _SQL_TABLE_RE.findall(body)
                    for t in tables_in_file:
                        tl = t.lower()
                        if tl and tl not in ("select", "where", "on", "and", "or", "set", "values",
                                             "from", "join", "insert", "into", "update", "delete",
                                             "a", "b", "c", "d", "e", "u", "t", "r"):
                            table_name = tl
                            break
                    if table_name:
                        break
                if not table_name:
                    table_name = guess_table_from_entity(entity_short)
                if entity_short not in xml_entity_map:
                    xml_entity_map[entity_short] = table_name
        if xml_entity_map:
            log.info("  XML resultMap 预扫描: %d 个 Entity→table 映射", len(xml_entity_map))

    # R1: 统一解析后端为 tree-sitter。tree-sitter 是本项目唯一受支持的 AST 后端，
    # 正则 fallback 仅作为 tree-sitter 无法安装时的降级，且必须打明确 WARN 并在
    # input_audit 中记录，避免「解析降级但结果仍被当作正常扫描」的隐性偏差。
    _ast = None
    try:
        from ast_scanner import ASTBridge
        if ASTBridge.available():
            _ast = ASTBridge(java_files, xml_entity_map=xml_entity_map)
            log.info("  ✓ tree-sitter AST 路径可用")
        else:
            log.warning("  R1: tree-sitter 不可用，降级到正则 fallback（结果精度下降）")
            input_audit["notes"].append("R1: tree-sitter 不可用，降级到正则 fallback，接口边界/嵌套结构识别精度下降")
    except Exception as exc:
        log.warning("  R1: ASTBridge 加载失败 (%s)，降级到正则 fallback（结果精度下降）", exc)
        input_audit["notes"].append(f"R1: ASTBridge 加载失败（{exc}），降级到正则 fallback，结果精度下降")
        _ast = None

    log.info("Step 2: Controller 接口扫描")

    # ── P3-3: 多框架自动检测 ──
    try:
        from framework_adapters import auto_detect_adapter
        # C7: 复用 Step 1 已扫描的 java_files（focus 模式下不再全量 glob 一遍）；
        # .py 文件按构建产物目录过滤，避免 target/venv 里的脚本混进框架探测。
        _py_files = [
            str(p) for p in Path(backend).rglob("*.py")
            if not (set(p.parts) & _ALWAYS_SKIP_DIRS)
        ]
        all_project_files = list(java_files) + _py_files
        adapter = auto_detect_adapter(all_project_files)
        log.info("  P3-3 framework detect: %s", adapter.name)
    except Exception:
        adapter = None

    if _ast:
        controllers, controller_file_map = _ast.scan_controllers()
    else:
        controllers, controller_file_map = scan_controllers(java_files)
    log.info("  识别到 %d 个 HTTP 接口", len(controllers))
    if not controllers:
        if adapter and adapter.name != "spring_boot":
            log.info("  非 Spring Boot 项目 (%s), adapter fallback 扫描", adapter.name)
            try:
                ep_infos = adapter.scan_endpoints(all_project_files)
                for e in ep_infos:
                    controllers.append(ControllerMethod(
                        method_name=e.method_name,
                        http_method=e.http_method,
                        path=e.path,
                        full_path=e.full_path,
                        controller=e.controller,
                        description=e.description,
                        line=e.line,
                        location=e.location,
                        auth_required=e.auth_required,
                        body_type=e.body_type,
                        body_is_dto=e.body_is_dto,
                        returns_entity=e.returns_entity,
                        returns_async=e.returns_async,
                        path_params=[],
                        query_params=[],
                        profiles=e.profiles,
                        conditional=e.conditional,
                        condition_expression=e.condition_expression,
                    ))
                log.info("  adapter fallback 发现 %d 端点", len(controllers))
            except Exception as exc:
                log.warning("  adapter fallback 扫描失败: %s", exc)
        if not controllers:
            log.warning("  未发现任何 Controller — 项目可能不是 Spring Boot，或 focus 过滤范围过窄")
            input_audit["missing"] += 1
            input_audit["notes"].append("未发现 Controller，请确认 backend_path 是否正确")

    log.info("Step 2.5: GlobalExceptionHandler 扫描")
    exception_mappings = scan_exception_handlers(java_files)

    log.info("Step 2.7: Mapper XML 扫描")
    # C8: 复用 Step 2 预扫描得到的 XML 列表，避免重复遍历整棵源码树
    mapper_xmls = mapper_xmls_pre
    if mapper_xmls:
        xml_mapper_data = scan_mapper_xmls(mapper_xmls)
    else:
        xml_mapper_data = None
        log.info("  未发现 MyBatis Mapper XML")

    log.info("Step 3: DB 操作推断")
    db_ops: dict[str, list[dict]] = {}
    if _ast:
        ast_db_ops = _ast.infer_db_ops(controllers, xml_mapper_data=xml_mapper_data)
        for k, v in ast_db_ops.items():
            db_ops.setdefault(k, [])
            for op in v:
                if not any(
                    existing.get("table") == op.get("table")
                    and existing.get("operation") == op.get("operation")
                    for existing in db_ops[k]
                ):
                    db_ops[k].append(op)
        log.info("  使用 AST 追踪结果 (%d 接口)", len(db_ops))
    else:
        regex_db_ops = infer_db_ops(controllers, java_files, controller_file_map, xml_mapper_data)
        for k, v in regex_db_ops.items():
            db_ops.setdefault(k, [])
            for op in v:
                if not any(
                    existing.get("table") == op.get("table")
                    and existing.get("operation") == op.get("operation")
                    for existing in db_ops[k]
                ):
                    db_ops[k].append(op)
    log.info("  %d 个接口推断出 DB 操作", len(db_ops))

    # ── P0-3: Step 3.6 权限注解扫描（Controller + Service 双层穿透） ──
    log.info("Step 3.6: 接口级 permissions/roles 注解扫描")
    try:
        # 重新计算 services 和 controller_service_injects（fast 纯文本扫描）
        _repo_methods = _scan_repo_methods(java_files)
        _services, _svc_file_map = _scan_service_methods(java_files, _repo_methods)
        _ctrl_svc_injects = _scan_controller_service_injects(java_files)
        _svc_perms = _scan_service_method_permissions(java_files, _services)
        _apply_permissions_to_controllers(controllers, _svc_perms, _services, _ctrl_svc_injects, java_files)
        _perm_ctrls = sum(1 for c in controllers if c.permissions or c.roles)
        log.info("  有 permissions/roles 的接口: %d/%d  (Controller 注解穿透 + Service 层注解穿透)", _perm_ctrls, len(controllers))
    except Exception as _exc:
        log.warning("  权限注解扫描失败 (非致命): %s", _exc)

    # ── Step 3.5: FeignClient 远程调用追踪（微服务架构接口间依赖） ──
    remote_calls: dict[str, list[dict]] = {}
    if _ast:
        try:
            remote_calls = _ast.scan_remote_calls(controllers)
        except Exception as exc:
            log.warning("  远程调用追踪失败 (非致命): %s", exc)

    log.info("Step 4: Entity 表结构")
    if _ast:
        tables = _ast.scan_entities()
    else:
        tables = scan_entities(java_files)
    log.info("  %d 张表", len(tables))

    if xml_mapper_data:
        existing_names = {t["name"] for t in tables}
        xml_table_count = 0
        # 同时解析 resultMap 拿列结构
        xml_columns_data = parse_resultmaps_from_xmls(mapper_xmls)
        for mapper_name, methods in xml_mapper_data.items():
            for m in methods:
                tn = m.get("table", "")
                if tn and tn not in existing_names:
                    col_info = xml_columns_data.get(tn, {})
                    tables.append({
                        "name": tn,
                        "entity": "",
                        "columns": col_info.get("columns", []),
                        "primary_keys": col_info.get("primary_keys", []),
                        "foreign_keys": col_info.get("foreign_keys", []),
                        "indexes": [],
                        "referenced_by": [],
                        "comment": f"从 Mapper XML {mapper_name} 推断",
                    })
                    existing_names.add(tn)
                    xml_table_count += 1
        # 对已有表补充列结构 + referenced_by
        for t in tables:
            tn = t["name"]
            col_info = xml_columns_data.get(tn, {})
            if col_info and not t.get("columns"):
                t["columns"] = col_info.get("columns", [])
                t["primary_keys"] = col_info.get("primary_keys", [])
                t["foreign_keys"] = col_info.get("foreign_keys", [])
                t["comment"] = (t.get("comment", "") + " +resultMap").strip()
            if "referenced_by" not in t:
                t["referenced_by"] = []
        if xml_table_count:
            log.info("  Mapper XML 补充 %d 张引用表（其中 %d 张带列结构）",
                     xml_table_count,
                     sum(1 for t in tables if t.get("columns")))

    log.info("Step 5: 鉴权扫描")
    auth = scan_auth(java_files, controllers)

    # ── 通用修复 3: 把 auth rules 应用到每个 controller 的 auth_required ──
    _apply_auth_rules_to_controllers(controllers, auth)

    auth_count = sum(1 for c in controllers if c.auth_required)
    log.info("  鉴权规则 %d, 需鉴权接口 %d/%d", len(auth.get("rules", [])), auth_count, len(controllers))
    if auth.get("flow", {}).get("login_endpoint"):
        log.info("  发现 auth_flow: register=%s  login=%s", auth["flow"]["register_endpoint"], auth["flow"]["login_endpoint"])

    log.info("Step 5.5: 响应格式检测")
    response_format = detect_response_format(java_files)

    log.info("Step 6: 构建 api_registry.json")
    registry = build_registry(controllers, db_ops, tables, auth, db_config, backend, input_audit, exception_mappings,
                              java_files=java_files, response_format=response_format,
                              remote_calls=remote_calls or {})

    # 路径参数必须有对应的 `{}` 占位符；否则是框架把多路径映射拆出来的无效路由
    # （如 @GetMapping({"/", "/{userId}"}) 产出 GET /system/user + GET /system/user/{userId}）
    _kept_ifaces = []
    _dropped_routes = 0
    for _i in registry.get("interfaces", []):
        _params = (_i.get("request", {}) or {}).get("path_params") or []
        if _params and "{" not in (_i.get("full_path") or ""):
            _dropped_routes += 1
            continue
        _kept_ifaces.append(_i)
    if _dropped_routes:
        registry["interfaces"] = _kept_ifaces
        registry["invalid_route_filtered"] = _dropped_routes
        log.info("  清理无占位符的路径参数路由: %d 条", _dropped_routes)

    # 空项目短路：0 接口时不再产出 openapi / knowledge base / 流程图等噪音文件
    if not registry.get("interfaces"):
        registry["empty_project"] = True
        registry["empty_project_note"] = (
            "未识别到任何 Controller 接口；请确认 --backend 指向含 @RestController/@Controller 的源码根目录，"
            "或项目使用非 Spring MVC 技术栈。"
        )
        empty_registry_path = out_dir / "api_registry.json"
        with open(empty_registry_path, "w", encoding="utf-8") as f:
            json.dump(registry, f, ensure_ascii=False, indent=2)
        log.error("未识别到任何接口 → 短路输出 %s（不生成 openapi/knowledge base/流程图）",
                  empty_registry_path)
        return 4

    # ── Step 6.4: 人工确认业务知识合并（默认开启，失败无感）────────────
    if not args.no_business_knowledge:
        try:
            from business_knowledge import load as _bk_load, apply as _bk_apply, render_markdown as _bk_render
            _bk_path = args.business_knowledge or str(out_dir / "business_knowledge.json")
            _bk = _bk_load(_bk_path)
            if _bk.get("entries"):
                registry = _bk_apply(registry, _bk)
                _bk_markdown_section = _bk_render(registry, _bk)
            else:
                _bk_markdown_section = ""
                log.info("  无人工业务知识（%s 不存在或为空），保持原逻辑不变", _bk_path)
        except Exception as exc:  # 失败无感
            log.warning("  人工业务知识合并跳过（非致命）: %s", exc)
            _bk_markdown_section = ""
    else:
        _bk_markdown_section = ""

    # ── Step 6.6: B3 增量接口索引（默认关，--incremental 开启）────────────
    # 复用输出目录下上一版 api_registry.json 的 first_seen/last_seen，标注
    # 新增/变更/消失接口。只读历史 + 打标，不改变接口集合，失败无感。
    if args.incremental:
        try:
            _prev_path = out_dir / "api_registry.json"
            _prev = None
            if _prev_path.is_file():
                with open(_prev_path, "r", encoding="utf-8") as _f:
                    _prev = json.load(_f)
            _now = dt.datetime.now(dt.timezone.utc).isoformat()
            _prev_map = {}
            if _prev:
                for _pi in _prev.get("interfaces", []) or []:
                    _prev_map[_pi.get("id")] = _pi
            _added, _changed, _seen = [], [], set()
            for _i in registry.get("interfaces", []) or []:
                _iid = _i.get("id")
                _seen.add(_iid)
                _old = _prev_map.get(_iid)
                if _old is None:
                    _i["first_seen"] = _now
                    _i["last_seen"] = _now
                    _i["change_status"] = "added"
                    _added.append(_iid)
                else:
                    _i["first_seen"] = _old.get("first_seen") or _now
                    _i["last_seen"] = _now
                    _sig_old = json.dumps(_old.get("request", {}), sort_keys=True, ensure_ascii=False)
                    _sig_new = json.dumps(_i.get("request", {}), sort_keys=True, ensure_ascii=False)
                    if _sig_old != _sig_new:
                        _i["change_status"] = "changed"
                        _changed.append(_iid)
                    else:
                        _i["change_status"] = "unchanged"
            _removed = [k for k in _prev_map if k not in _seen]
            registry["incremental_index"] = {
                "generated_at": _now,
                "added": _added,
                "changed": _changed,
                "removed": _removed,
                "added_count": len(_added),
                "changed_count": len(_changed),
                "removed_count": len(_removed),
            }
            log.info("  增量索引：新增 %d / 变更 %d / 消失 %d",
                     len(_added), len(_changed), len(_removed))
        except Exception as exc:  # 失败无感
            log.warning("  增量索引跳过（非致命）: %s", exc)

    # ── Step 6.7: 源码隐式约束探测（默认开启，失败无感）──────────────
    # 软删除 / 乐观锁 / 唯一键 / 配置默认值 / 事务·定时·MQ：只探测并落 registry，
    # 不生成用例、不改 confidence；下游需显式开启才消费（A3 探测与生成分离）。
    if not args.no_implicit_constraints:
        try:
            from implicit_constraints import scan_implicit_constraints
            registry["implicit_constraints"] = scan_implicit_constraints(
                java_files, backend, registry.get("tables") or [])
            _ic = registry["implicit_constraints"]["summary"]
            log.info("  隐式约束：软删除 %d / 乐观锁 %d / 唯一键 %d 表，配置默认值 %d，事务 %d，定时 %d，MQ %d",
                     _ic["tables_with_soft_delete"], _ic["tables_with_version"],
                     _ic["tables_with_unique"], _ic["config_defaults"],
                     _ic["transactions"], _ic["scheduled"], _ic["mq_listeners"])
        except Exception as exc:  # 失败无感
            log.warning("  隐式约束探测跳过（非致命）: %s", exc)

    log.info("Step 6.5: OpenAPI 生成 (增强版, DTO schema + 响应包装)")
    openapi = generate_openapi(controllers, db_config, registry=registry, response_format=response_format)
    registry["openapi"] = openapi

    registry_path = out_dir / "api_registry.json"
    openapi_path = out_dir / "openapi.json"
    kb_path = out_dir / "api_knowledge_base.md"

    # ── Step 7.5: 前端扫描 + 前后端匹配 ─────────────────────────
    frontend_graph = None
    match_result = None

    if args.frontend:
        try:
            log.info("Step 7.5: 前端扫描 + 前后端接口匹配 (N:M 多对多)")

            from frontend_detector import scan_frontends, scan_gateway_routes
            from frontend_backend_matcher import match_frontend_backend, merge_frontend_into_registry

            # 1. 扫描前端（支持多路径逗号分隔）
            frontend_graph = scan_frontends(args.frontend)

            # 2. 可选：扫描 API Gateway 路由
            gateway_routes = None
            if args.gateway:
                gateway_routes = scan_gateway_routes(args.gateway)

            # 3. 匹配
            # build_registry 产出的 registry 里 interfaces 已经有 http_method + full_path
            match_result = match_frontend_backend(
                frontend_graph=frontend_graph,
                backend_interfaces=registry.get('interfaces', []),
                gateway_routes=gateway_routes,
            )

            # 4. 合并到 registry
            registry = merge_frontend_into_registry(registry, match_result)

            # 4.5 前端调用顺序证据 → api_id（then 链 / 条件分支 / await 序列）
            flow_edges = _build_frontend_flow_edges(
                frontend_graph, match_result, registry.get("interfaces", []))
            registry["frontend_flow_edges"] = flow_edges
            fe_flows_path = out_dir / "frontend_flows.json"
            with open(fe_flows_path, "w", encoding="utf-8") as f:
                json.dump({
                    "then_chains": frontend_graph.get("then_chains", []),
                    "conditional_chains": frontend_graph.get("conditional_chains", []),
                    "mapped_edges": flow_edges,
                    "summary": {
                        "then_chains": len(frontend_graph.get("then_chains", []) or []),
                        "conditional_chains": len(frontend_graph.get("conditional_chains", []) or []),
                        "mapped_edges": len(flow_edges),
                    },
                }, f, ensure_ascii=False, indent=2)
            log.info("  前端顺序证据输出: frontend_flows.json（映射 %d 条 api_id 边）", len(flow_edges))

            # 5. 输出详细匹配结果
            fe_detail_path = out_dir / "frontend_match_detail.json"
            fe_detail_payload = {
                "frontend_graph": {
                    "frontends": frontend_graph.get("frontends", {}),
                    "base_urls": frontend_graph.get("base_urls", {}),
                    "total_call_lines": frontend_graph.get("total_call_lines", 0),
                    "unique_call_count": frontend_graph.get("unique_call_count", 0),
                    # 不写全量 calls 数组，避免文件太大
                    "unique_calls_sample": [
                        {"method": m, "url": u, "count": info['count']}
                        for (m, u), info in list(frontend_graph.get('unique_calls', {}).items())[:50]
                    ],
                },
                "match": match_result,
            }
            with open(fe_detail_path, "w", encoding="utf-8") as f:
                json.dump(fe_detail_payload, f, ensure_ascii=False, indent=2)
            log.info("  前端匹配详情输出: frontend_match_detail.json")

        except Exception as exc:
            log.warning("Step 7.5 前端扫描失败 (非致命): %s", exc)
            registry['frontend'] = {
                "enabled": False,
                "error": str(exc),
                "note": "前端扫描失败，registry 不影响后端数据",
            }
    else:
        registry['frontend'] = {
            "enabled": False,
            "note": "未指定 --frontend，跳过前端扫描。加 --frontend path1,path2 可启用",
        }

    with open(registry_path, "w", encoding="utf-8") as f:
        json.dump(registry, f, ensure_ascii=False, indent=2)
    with open(openapi_path, "w", encoding="utf-8") as f:
        json.dump(openapi, f, ensure_ascii=False, indent=2)

    kb_md = _generate_knowledge_base_markdown(registry)
    if _bk_markdown_section:
        kb_md = kb_md.rstrip() + "\n" + _bk_markdown_section
    with open(kb_path, "w", encoding="utf-8") as f:
        f.write(kb_md)

    # ── Step 8: 业务流程链路图（跨接口调用顺序） ──────────
    try:
        mmd_path = str(out_dir / "api_flows.mmd")
        md_path = str(out_dir / "api_flows.md")

        feedback = None
        if args.feedback:
            try:
                with open(args.feedback, encoding="utf-8") as f:
                    feedback = json.load(f)
                log.info("Step 8: 读取执行反馈 %s（%d 条边）",
                         args.feedback, len(feedback.get("edges", []) or []))
            except (OSError, json.JSONDecodeError) as exc:
                log.warning("反馈文件读取失败，忽略 --feedback: %s", exc)
        if feedback:
            # M1：feedback 决定边的剪枝/晋升，必须随 registry 一起落盘；
            # 否则 flow_metrics --snapshot 读不到 _feedback，离线重放永远退化为无剪枝结果。
            registry["_feedback"] = feedback
            with open(registry_path, "w", encoding="utf-8") as f:
                json.dump(registry, f, ensure_ascii=False, indent=2)

        chains = _build_business_flow_chains(
            registry.get("interfaces", []),
            registry.get("param_flows", []),
            flow_edges=registry.get("frontend_flow_edges", []),
            feedback=feedback,
        )
        mmd_text, md_text = _generate_business_flows(registry, chains=chains)
        with open(mmd_path, "w", encoding="utf-8") as f:
            f.write(mmd_text)
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(md_text)
        log.info("✓ 产出: %s (业务流程链路 Mermaid)", mmd_path)
        log.info("✓ 产出: %s (业务流程链路 Markdown)", md_path)

        # Step 8b: OpenAPI links 回填（内部证据），需要重写 openapi.json 与 registry.json
        link_count = _attach_openapi_links(registry, chains)
        if link_count:
            with open(openapi_path, "w", encoding="utf-8") as f:
                json.dump(registry["openapi"], f, ensure_ascii=False, indent=2)
            with open(registry_path, "w", encoding="utf-8") as f:
                json.dump(registry, f, ensure_ascii=False, indent=2)
            log.info("✓ OpenAPI links 回填 %d 条（内部证据，不作为对外契约承诺）", link_count)
    except Exception as exc:
        log.warning("业务流程链路图生成失败 (非致命): %s", exc)

    # ── Step 9: 单接口内部调用链（Controller→Service→Mapper→DB） ──
    try:
        inter_mmd_path = str(out_dir / "api_inter_service_flows.mmd")
        inter_md_path = str(out_dir / "api_inter_service_flows.md")
        inter_mmd, inter_md = _generate_mermaid_flows(registry)
        with open(inter_mmd_path, "w", encoding="utf-8") as f:
            f.write(inter_mmd)
        with open(inter_md_path, "w", encoding="utf-8") as f:
            f.write(inter_md)
        log.info("✓ 产出: %s (单接口内部调用链, Controller→Service→Mapper→DB)", inter_md_path)
    except Exception as exc:
        log.warning("单接口内部调用链生成失败 (非致命): %s", exc)

    # ── Step 9b: Feign 跨服务远程调用依赖图（仅微服务架构有） ──
    try:
        feign_mmd_path = str(out_dir / "api_feign_flows.mmd")
        feign_md_path = str(out_dir / "api_feign_flows.md")
        feign_mmd, feign_md = _generate_inter_service_flows(registry)
        with open(feign_mmd_path, "w", encoding="utf-8") as f:
            f.write(feign_mmd)
        with open(feign_md_path, "w", encoding="utf-8") as f:
            f.write(feign_md)
        has_inter = any(i.get("remote_calls") for i in registry["interfaces"])
        if has_inter:
            log.info("✓ 产出: %s (Feign 跨服务远程调用)", feign_md_path)
        else:
            log.info("  (无 Feign 跨服务调用，跳过)")
    except Exception as exc:
        log.warning("Feign 跨服务调用生成失败 (非致命): %s", exc)

    log.info("✓ 产出: %s", registry_path)
    log.info("✓ 产出: %s", openapi_path)
    log.info("✓ 产出: %s", kb_path)
    log.info("  接口总数: %d  表数: %d  鉴权规则: %d", len(registry["interfaces"]), len(tables), len(auth.get("rules", [])))

    return 0


# ── 产出生成簇（Knowledge Base / Mermaid / 业务流程链路）已拆分为独立模块 ──
from flow_outputs import (  # noqa: E402
    _attach_openapi_links,
    _build_business_flow_chains,
    _build_frontend_flow_edges,
    _generate_business_flow_narrative,
    _generate_business_flows,
    _generate_inter_service_flows,
    _generate_knowledge_base_markdown,
    _generate_mermaid_flows,
)


if __name__ == "__main__":
    raise SystemExit(main())