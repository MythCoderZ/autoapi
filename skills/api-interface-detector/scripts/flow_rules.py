#!/usr/bin/env python3
"""flow_rules — detector / analyzer 共享的链路推断规则（单一事实来源）。

背景：
    detector._build_business_flow_chains 与 analyzer.build_odg 历史上各自维护了一份
    字段匹配（n-gram + 同义词）和实体名归一化逻辑，导致同一条链路在 api_flows.md
    与 odg.json 里的判定结果可能不一致。本模块把这类"纯函数规则"收敛到一处：

      - 字段名归一化 / 字符 n-gram / Jaccard
      - 同义词表加载（patterns/field-synonyms.yaml）
      - fields_match(f1, f2) -> (matched, confidence, evidence)
      - collect_interface_params(iface) 接口 path/query 参数名
      - entity_from_path / singularize / plural_of / is_same_entity
      - is_resource_identity(name, entity) 资源标识白名单
      - type_family / types_compatible 字段类型兼容

    只放"无副作用、无 registry 依赖"的规则；ODG 边类型与置信度阈值属于各阶段
    业务语义，仍由调用方决定。
"""
from __future__ import annotations

import re
from pathlib import Path

# ── 字段名归一化 + 相似度 ────────────────────────────────────────────


def normalize_field(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(name or "")).lower()


def char_ngrams(s: str, n: int = 2) -> set[str]:
    clean = re.sub(r"[^A-Za-z0-9]", "", str(s or ""))
    if len(clean) < n:
        return {clean} if clean else set()
    return {clean[i:i + n] for i in range(len(clean) - n + 1)}


def jaccard(set_a: set, set_b: set) -> float:
    if not set_a and not set_b:
        return 1.0
    if not set_a or not set_b:
        return 0.0
    inter = set_a & set_b
    union = set_a | set_b
    return len(inter) / len(union) if union else 0.0


def _parse_simple_yaml(path: Path) -> dict:
    """不依赖 PyYAML 的极简解析，兼容 `- name:` / `fields: [...]` 两层结构。"""
    groups: list[dict] = []
    current_group: dict | None = None
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\n").rstrip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("- name:"):
                if current_group:
                    groups.append(current_group)
                current_group = {"name": line.split(":", 1)[1].strip(), "fields": []}
            elif line.startswith("fields:") and current_group is not None:
                raw_fields = line.split(":", 1)[1].strip()
                names = re.findall(r"\[([^\]]+)\]", raw_fields)
                if names:
                    current_group["fields"] = [n.strip() for n in names[0].split(",")]
    if current_group:
        groups.append(current_group)
    return {"groups": groups}


def _synonym_candidates() -> list[Path]:
    """按优先级查找 field-synonyms.yaml（detector / analyzer / API 根 patterns）。"""
    detector_dir = Path(__file__).resolve().parent.parent          # api-interface-detector
    api_root = detector_dir.parent                                 # API
    return [
        detector_dir / "patterns" / "field-synonyms.yaml",
        api_root / "api-impact-analyzer" / "patterns" / "field-synonyms.yaml",
        api_root / "patterns" / "field-synonyms.yaml",
    ]


_SYNONYM_CACHE: dict[str, str] | None = None


def load_field_synonyms() -> dict[str, str]:
    """字段名（归一化后）→ 同义词组名。"""
    global _SYNONYM_CACHE
    if _SYNONYM_CACHE is not None:
        return _SYNONYM_CACHE

    synonyms: dict[str, str] = {}
    yaml_path = next((c for c in _synonym_candidates() if c.exists()), None)
    if yaml_path is None:
        _SYNONYM_CACHE = synonyms
        return synonyms

    try:
        import yaml as _yaml
        with open(yaml_path, encoding="utf-8") as f:
            data = _yaml.safe_load(f) or {}
    except ImportError:
        data = _parse_simple_yaml(yaml_path)

    for grp in data.get("groups", []) if isinstance(data, dict) else []:
        group_name = grp.get("name", "")
        for field in grp.get("fields", []):
            key = normalize_field(field)
            if key:
                synonyms[key] = group_name

    _SYNONYM_CACHE = synonyms
    return synonyms


def get_synonym_group(field_name: str) -> str:
    return load_field_synonyms().get(normalize_field(field_name), "")


def fields_match(f1: str, f2: str) -> tuple[bool, float, str]:
    """字段级匹配：精确 → 同义词组 → 字符 n-gram Jaccard(>=0.70)。

    返回 (matched, confidence, evidence)。
    """
    if normalize_field(f1) == normalize_field(f2):
        return True, 0.99, "exact"

    g1 = get_synonym_group(f1)
    g2 = get_synonym_group(f2)
    if g1 and g2 and g1 == g2:
        return True, 0.95, f"synonym:{g1}"

    jac = jaccard(char_ngrams(f1), char_ngrams(f2))
    if jac >= 0.70:
        return True, round(jac, 2), f"ngram_jaccard_{jac:.2f}"

    return False, 0.0, ""


def collect_interface_params(intf: dict) -> list[str]:
    """接口的 path + query 参数名（consumer 侧可被前序接口填充的入参）。"""
    params: list[str] = []
    request = intf.get("request", {}) or {}
    for key in ("path_params", "query_params"):
        for p in request.get(key, []) or []:
            pname = p.get("name", "") if isinstance(p, dict) else str(p)
            if pname:
                params.append(pname)
    return params


def collect_body_fields(intf: dict, side: str = "response") -> list[str]:
    """接口 body 字段名（side=response 取产出字段，side=request 取入参字段）。"""
    obj = intf.get(side, {}) or {}
    names: list[str] = []
    for f in obj.get("body_fields", []) or []:
        fname = f.get("name", "") if isinstance(f, dict) else str(f)
        if fname:
            names.append(fname)
    return names


# ── 实体名归一化 ─────────────────────────────────────────────────────

_PATH_SEG_ENTITY_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")

# 模块级前缀（不是业务实体）：/system/user → user，/tool/gen → gen
_GENERIC_MODULE_SEGMENTS = {
    "api", "v1", "v2", "v3", "v4", "v5", "public", "internal",
    "system", "sys", "monitor", "tool", "common",
}


def entity_from_path(path: str) -> str:
    """从 REST 路径推断 entity 名：/api/users/{id} -> users，/system/user/list -> user。"""
    if not path:
        return ""
    segs = [s for s in path.split("/") if s and "{" not in s]
    candidates = [s for s in segs if _PATH_SEG_ENTITY_RE.match(s) and len(s) >= 2]
    # 跳过版本/模块前缀，避免 /system/user 与 /system/role 被当成同一实体
    while len(candidates) > 1 and candidates[0].lower() in _GENERIC_MODULE_SEGMENTS:
        candidates = candidates[1:]
    for seg in candidates:
        if seg.lower() in _GENERIC_MODULE_SEGMENTS and len(candidates) > 1:
            continue
        return seg.lower()
    return candidates[0].lower() if candidates else ""


def _entity_key(name: str) -> str:
    """实体比较用归一化：去掉分隔符，user-auth 与 userAuth 等价。"""
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def singularize(name: str) -> str:
    if not name:
        return name
    if name.endswith("ies") and len(name) > 3:
        return name[:-3] + "y"
    if name.endswith("ses") or name.endswith("xes") or name.endswith("ches") or name.endswith("shes"):
        return name[:-2]
    if name.endswith("s") and not name.endswith(("ss", "us", "is")) and len(name) > 1:
        return name[:-1]
    return name


def plural_of(name: str) -> str:
    if not name:
        return name
    if name.endswith("y") and not name.endswith(("ay", "ey", "iy", "oy", "uy")):
        return name[:-1] + "ies"
    if name.endswith(("s", "x", "z", "ch", "sh")):
        return name + "es"
    return name + "s"


def is_same_entity(a: str, b: str) -> bool:
    if not a or not b:
        return False
    la, lb = _entity_key(a), _entity_key(b)
    if not la or not lb:
        return False
    if la == lb:
        return True
    if plural_of(la) == lb or la == plural_of(lb):
        return True
    if singularize(la) == lb or la == singularize(lb):
        return True
    return False


# ── 资源标识白名单 / 类型兼容 ────────────────────────────────────────

# 父节点、来源、目标等引用不是"本资源标识"，不能作为 producer→consumer 的依据
_NON_RESOURCE_ID_FIELDS = {
    "pid", "parentid", "parentsid", "previd", "prevpageid", "nextid",
    "sourceid", "targetid", "fromid", "toid", "beginid", "endid",
    "startid", "originid", "referenceid", "refid",
}


def is_resource_identity(name: str, entity: str = "") -> bool:
    """资源标识白名单：id / <entity>Id / <entity>_id。

    - `pid` / `parentId` / `*_parent_id` 等父节点引用显式排除；
    - 提供 entity 时只认该实体的标识，避免同 Controller 内跨实体 id→id 误连；
    - 无 entity 时退化为"以 id 结尾"，但同样受排除表约束。
    """
    norm = normalize_field(name)
    if not norm:
        return False
    if norm in _NON_RESOURCE_ID_FIELDS:
        return False
    if norm == "id":
        return True
    if entity:
        key = _entity_key(entity)
        if key:
            accepted = {
                _entity_key(entity + "id"),
                _entity_key(singularize(entity) + "id"),
                _entity_key(plural_of(entity) + "id"),
            }
            return norm in accepted
    return norm.endswith("id") and len(norm) > 2


_TYPE_MODIFIERS = re.compile(
    r"\b(public|private|protected|static|final|transient|volatile|readonly)\b", re.I)

_TYPE_FAMILY_HINTS = (
    ("collection", ("[]", "list<", "set<", "collection<", "array", "list", "set")),
    ("time", ("date", "time", "timestamp", "localdatetime", "localdate", "instant")),
    ("boolean", ("bool", "boolean")),
    ("number", ("bigdecimal", "biginteger", "integer", "long", "short", "byte",
                "double", "float", "decimal", "number")),
    ("string", ("string", "char", "uuid", "text", "varchar")),
)


def type_family(type_name: str) -> str:
    """Java / OpenAPI 类型 → 粗粒度家族（无法识别时返回空串，不参与否决）。"""
    t = _TYPE_MODIFIERS.sub("", str(type_name or "")).strip().lower()
    if not t:
        return ""
    for family, hints in _TYPE_FAMILY_HINTS:
        if any(h in t for h in hints):
            return family
    return ""


def types_compatible(producer_type: str, consumer_type: str) -> bool:
    """字段类型兼容性校验（只否决明确不兼容的组合）。

    路径/查询参数通常是 String，Java 侧会自动把 long 转字符串，因此
    string ↔ number 视为兼容；number/time/boolean 之间的互转视为不兼容。
    """
    a = type_family(producer_type)
    b = type_family(consumer_type)
    if not a or not b or a == b:
        return True
    if a == "string" or b == "string":
        return True
    return False


# ── 执行反馈统计 ────────────────────────────────────────────────────

def wilson_lower_bound(successes: int, attempts: int, z: float = 1.96) -> float:
    """Wilson 成功率的置信下界（3 次 2 成功不会被当成高置信）。"""
    import math
    if attempts <= 0:
        return 0.0
    successes = max(0, min(int(successes), int(attempts)))
    p = successes / attempts
    denom = 1 + z * z / attempts
    centre = p + z * z / (2 * attempts)
    margin = z * math.sqrt(p * (1 - p) / attempts + z * z / (4 * attempts * attempts))
    return max(0.0, (centre - margin) / denom)
