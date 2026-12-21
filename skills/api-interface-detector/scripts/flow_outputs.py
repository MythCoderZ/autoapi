#!/usr/bin/env python3
"""api-interface-detector 产出生成模块（业务流程链路 / Mermaid / Knowledge Base）。

从 detector.py 拆分出的尾部产出簇（约 2550 行）：包含
- Knowledge Base Markdown 生成
- 业务流程链路（business flow chains）推断与图渲染
- Mermaid 流程图 / 跨服务 Feign 调用图
- OpenAPI links 回填

只依赖 flow_rules（共享链路规则）与标准库，不依赖 detector.py 的扫描逻辑。
"""
from __future__ import annotations

import json
import logging
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("detector.flow")

# ── 执行反馈（promote / prune）阈值 ──
# Wilson 下界达标才晋升；样本太少时不晋升，避免一两次偶然成功被当成证据。
FEEDBACK_PROMOTE_MIN_ATTEMPTS = 5      # 晋升所需最小执行次数
FEEDBACK_PROMOTE_MIN_LOWER_BOUND = 0.6  # 晋升所需 Wilson 下界
FEEDBACK_PRUNE_MIN_ATTEMPTS = 3        # 剪枝所需最小执行次数
FEEDBACK_PRUNE_LOWER_BOUND = 0.2       # 下界低于此值直接剪枝
FEEDBACK_PRUNE_SUCCESS_RATE = 0.5      # 依赖失败的边：成功率低于此值即剪枝

# 与 detector.py 共享的链路规则（单一事实来源）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from flow_rules import (  # noqa: E402
    collect_body_fields,
    entity_from_path,
    fields_match,
    is_resource_identity,
    is_same_entity,
    normalize_field,
    types_compatible,
    wilson_lower_bound,
)


def _path_prefix(intf_id: str) -> str:
    m = re.match(r"\w+\s+/([^/]+)", intf_id)
    return m.group(1) if m else ""
def _generate_knowledge_base_markdown(registry: dict) -> str:
    lines = [f"# API Knowledge Base\n", f"- 项目路径: {registry['project']['path']}",
             f"- DB: {registry['project']['db_type']} / {registry['project']['db_name']}:{registry['project']['port']}",
             f"- 接口总数: {registry['project']['total_interfaces']}",
             f"- 表数: {len(registry['tables'])}\n",
             "## 接口列表\n"]
    for i in registry["interfaces"]:
        lines.append(f"- **{i['method']} {i['full_path']}**  `{i['controller']}`  auth={i['auth_required']}")
        for t in i["db"]["tables_touched"]:
            lines.append(f"    - DB: {t['table']} [{t['operation']}]")
    if registry["auth_flow"].get("login_endpoint"):
        lines.append(f"\n## Auth Flow\n")
        lines.append(f"- register: {registry['auth_flow']['register_endpoint']}")
        lines.append(f"- login: {registry['auth_flow']['login_endpoint']}")
    return "\n".join(lines)


# ── Step 8: Mermaid 流程图生成 ──────────────────────────

def _mmd_escape(text: str) -> str:
    """转义 Mermaid 节点文本里的特殊字符（label 在引号内，保留 {} 路径参数）。"""
    return (text.replace("\\", "&#92;")
                .replace('"', "&quot;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace("|", "/"))


def _parse_trace_evidence(evidence: str) -> list[str]:
    """解析 evidence 字符串，拆成节点序列。
    格式: "Controller.method → Service.method → Mapper.method → table[OP]"
    """
    if not evidence:
        return []
    parts = [p.strip() for p in evidence.split("→")]
    return parts


def _node_id(prefix: str, idx: int) -> str:
    """生成 Mermaid 唯一节点 id（字母开头 + 数字）。"""
    safe = re.sub(r"[^A-Za-z0-9]", "", prefix)[:12]
    return f"N{idx}{safe}"


def _interface_to_mermaid(iface: dict, idx_base: int) -> tuple[str, list[str], int]:
    """单个接口生成 Mermaid flowchart 片段。
    返回 (flow_text, style_lines, next_node_idx)。
    """
    method = iface.get("method", "")
    path = iface.get("full_path", iface.get("path", ""))
    ctrl = iface.get("controller", "?")
    db_ops = iface.get("db", {}).get("tables_touched", [])
    auth = iface.get("auth_required", True)
    remote_calls = iface.get("remote_calls", [])

    lines: list[str] = []
    styles: list[str] = []
    node_idx = idx_base

    # 1) HTTP 请求节点
    http_id = _node_id("HTTP", node_idx); node_idx += 1
    http_label = f"{method} {path}"
    lines.append(f'{http_id}["{_mmd_escape(http_label)}"]')
    styles.append("classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px")
    styles.append(f"class {http_id} http")

    # 2) Controller 节点
    ctrl_id = _node_id("CTRL", node_idx); node_idx += 1
    ctrl_label = f"{ctrl}"
    lines.append(f'{ctrl_id}["{_mmd_escape(ctrl_label)}"]')
    styles.append("classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px")
    styles.append(f"class {ctrl_id} ctrl")
    lines.append(f"{http_id} --> {ctrl_id}")

    # ── 增强 4: Feign 远程调用分支 ──
    feign_node_ids: list[str] = []
    if remote_calls:
        for rc in remote_calls:
            feign_type = rc.get("feign_client", "?")
            feign_m = rc.get("feign_method", "?")
            remote_m = rc.get("http_method", "GET")
            remote_p = rc.get("remote_path", "?")
            tgt_svc = rc.get("target_service", "")

            # FeignClient 节点（橙色虚线）
            fid = _node_id("FEIGN", node_idx); node_idx += 1
            feign_label = f"{feign_type}.{feign_m}"
            lines.append(f'{fid}["{_mmd_escape(feign_label)}"]')
            styles.append("classDef feign fill:#fff8e1,stroke:#ff8f00,color:#e65100,stroke-width:2px,stroke-dasharray:5 3")
            styles.append(f"class {fid} feign")
            lines.append(f"{ctrl_id} -.->|Feign| {fid}")
            feign_node_ids.append(fid)

            # 远程 HTTP 接口节点（红色，表示跨服务调用）
            rid = _node_id("REMOTE", node_idx); node_idx += 1
            remote_label = f"{remote_m} {remote_p}"
            if tgt_svc:
                remote_label += f"<br/>→ {tgt_svc}"
            lines.append(f'{rid}>|"{_mmd_escape(remote_label)}"|')
            styles.append("classDef remote fill:#ffebee,stroke:#c62828,color:#b71c1c,stroke-width:2px")
            styles.append(f"class {rid} remote")
            lines.append(f"{fid} -.->|HTTP| {rid}")

    # 3) DB 操作节点
    if db_ops:
        # 按 via 分组
        traced = [op for op in db_ops if "trace" in op.get("via", "")
                  or "service_trace" in op.get("via", "")]
        xml_ops = [op for op in db_ops if "xml" in op.get("via", "")]
        param_ops = [op for op in db_ops if "param" in op.get("via", "")]
        pi_ops = [op for op in db_ops if "path_inference" in op.get("via", "")
                  or (op.get("via", "") not in ("controller_service_trace", "xml_mapper",
                      "mapper_xml", "controller_param_trace"))]

        # trace 链上拆 evidence → Service/Mapper 节点
        svc_nodes: list[tuple[str, str]] = []   # [(node_id, class_name)]
        mapper_nodes: list[tuple[str, str]] = []
        svc_seen: set[str] = set()
        mapper_seen: set[str] = set()
        evidence_map: dict[str, str] = {}  # cls_name → 完整 evidence 片段

        for op in traced:
            evidence = op.get("evidence", "")
            parsed = _parse_trace_evidence(evidence)
            for part in parsed:
                part = part.strip()
                if not part or part.startswith(ctrl):
                    continue
                if "[" in part and "]" in part:
                    continue
                cls_name = part.split(".")[0] if "." in part else part
                if "Service" in cls_name and cls_name not in svc_seen:
                    svc_seen.add(cls_name)
                    sid = _node_id("SVC", node_idx); node_idx += 1
                    svc_nodes.append((sid, cls_name))
                    # 节点标签显示完整方法名（part 已有 Service.method 格式）
                    label_text = part if "." in part else f"{part}"
                    lines.append(f'{sid}["{_mmd_escape(label_text)}"]')
                    styles.append("classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px")
                    styles.append(f"class {sid} svc")
                elif any(kw in cls_name for kw in ("Mapper", "Dao", "Repository")):
                    if cls_name not in mapper_seen:
                        mapper_seen.add(cls_name)
                        mid = _node_id("MAP", node_idx); node_idx += 1
                        mapper_nodes.append((mid, cls_name))
                        label_text = part if "." in part else f"{part}"
                        lines.append(f'{mid}["{_mmd_escape(label_text)}"]')
                        styles.append("classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px")
                        styles.append(f"class {mid} map")

        # 连线：Controller → 所有 Service 并行分支；Service → Mapper 链式
        if svc_nodes:
            for sid, _ in svc_nodes:
                lines.append(f"{ctrl_id} --> {sid}")
            # Service 之间链式：SVC1 --> SVC2（如果有多个）
            for i in range(1, len(svc_nodes)):
                lines.append(f"{svc_nodes[i-1][0]} --> {svc_nodes[i][0]}")
        if mapper_nodes:
            # 最后一个 Service → 第一个 Mapper；Mapper 之间链式
            if svc_nodes:
                lines.append(f"{svc_nodes[-1][0]} --> {mapper_nodes[0][0]}")
            else:
                lines.append(f"{ctrl_id} --> {mapper_nodes[0][0]}")
            for i in range(1, len(mapper_nodes)):
                lines.append(f"{mapper_nodes[i-1][0]} --> {mapper_nodes[i][0]}")

        # 画 DB 表节点
        db_anchor = mapper_nodes[-1][0] if mapper_nodes else (
            svc_nodes[-1][0] if svc_nodes else ctrl_id
        )
        for op in db_ops:
            table = op.get("table", "?")
            oper = op.get("operation", "?")
            via = op.get("via", "")
            db_label = f"{table} [{oper}]"
            db_id = _node_id("DB", node_idx); node_idx += 1
            lines.append(f'{db_id}[("{_mmd_escape(db_label)}")]')
            styles.append("classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px")
            styles.append(f"class {db_id} db")
            if "path_inference" in via:
                lines.append(f"{db_anchor} -.->|推断| {db_id}")
            elif "param" in via:
                lines.append(f"{ctrl_id} ==>|入参 Entity| {db_id}")
            elif "xml" in via:
                lines.append(f"{db_anchor} -.->|XML| {db_id}")
            else:
                lines.append(f"{db_anchor} --> {db_id}")

    elif remote_calls:
        # 只有 Feign 调用无 DB 操作（如 Auth 网关只验 token 远程调用户服务）
        pass  # Feign 分支已在上面画好

    else:
        # 纯空壳：Controller 直连静态工具 / 第三方 API / 无任何可追踪依赖
        static_id = _node_id("STATIC", node_idx); node_idx += 1
        lines.append(f'{static_id}[/静态方法/第三方 API/]')
        styles.append("classDef static fill:#fafafa,stroke:#9e9e9e,color:#424242,stroke-width:1px,stroke-dasharray:5 5")
        styles.append(f"class {static_id} static")
        lines.append(f"{ctrl_id} -.-> {static_id}")

    return "\n".join(lines), styles, node_idx


# ── Step 8 NEW: 服务内业务流程链路生成 ────────────────────

# HTTP 方法语义优先级 (数字越小越靠前)
_HTTP_SEMANTIC = {
    "POST": 1,    # 创建/提交
    "PUT": 2,     # 全量更新
    "PATCH": 3,   # 部分更新
    "DELETE": 4,  # 删除/取消
    "GET": 5,     # 查询
}

# 业务域识别映射 — 检查 Controller 名里是否包含关键业务名
# 规则：按匹配顺序返回第一个命中的 domain，长的放前面（避免短的误匹配）
_BUSINESS_DOMAIN_HINTS = [
    # Controller 名包含关键业务名
    ("OmsPortalOrderReturnApply", "订单售后域 (ReturnApply)"),
    ("OmsCartItem", "购物车域 (Cart)"),
    ("OmsOrderSetting", "订单域 (Order/Delivery/Return)"),
    ("OmsOrderReturnReason", "订单域 (Order/Delivery/Return)"),
    ("OmsOrderReturnApply", "订单域 (Order/Delivery/Return)"),
    ("OmsOrderOperateHistory", "订单域 (Order/Delivery/Return)"),
    ("OmsOrder", "订单域 (Order/Delivery/Return)"),       # OmsOrderController, OmsPortalOrderController...
    ("OmsPortalOrder", "订单域 (Order/Delivery/Return)"),
    ("UmsMemberCouponHistory", "用户-优惠券域"),
    ("UmsMemberCoupon", "用户-优惠券域"),
    ("UmsMemberLevel", "用户-会员域"),
    ("UmsMember", "用户域 (User/Member)"),
    ("UmsAdminRoleRelation", "用户-管理员域"),
    ("UmsAdmin", "用户-管理员域"),
    ("PmsProductAttributeCategory", "商品属性域"),
    ("PmsProductAttribute", "商品属性域"),
    ("PmsProductCategory", "商品分类域"),
    ("PmsProduct", "商品域"),
    ("PmsBrand", "品牌域"),
    ("CmsSubject", "专题域"),
    ("CmsPrefrenceArea", "优选区域域"),
    ("CmsHelp", "帮助域"),
    ("SmsFlashPromotionSession", "秒杀活动域"),
    ("SmsFlashPromotion", "秒杀活动域"),
    ("SmsCouponHistory", "优惠券历史域"),
    ("SmsCoupon", "优惠券域"),
    ("SmsHomeRecommendProduct", "首页推荐域"),
    ("SmsHomeRecommendSubject", "首页推荐域"),
    ("SmsHomeNewProduct", "首页新品域"),
    ("SmsHomeAdvertise", "首页广告域"),
    ("SmsBasicMarking", "短信基础配置域"),
    ("Alipay", "支付域 (Alipay/Pay)"),
    ("WxPay", "支付域 (WeChat Pay)"),
    ("SysOperLog", "系统日志域"),
    ("SysDictData", "数据字典域"),
    ("SysNotice", "通知公告域"),
    ("SysPost", "岗位域"),
    ("SysDept", "部门域"),
    ("SysUser", "用户域"),
    ("SysRole", "角色域"),
    ("SysMenu", "菜单域"),
    ("RuoYi", "系统管理域"),
    ("Demo", "演示域"),
    ("Common", "公共/文件域"),
    ("Test", "测试域"),
    ("Home", "首页聚合域"),
]


def _detect_business_domain(ctrl_name: str, full_path: str = "") -> str:
    """从 Controller 名和路径推断业务域名称。

    匹配策略（按优先级）：
      1. Controller 名包含关键业务名（长的放前面优先匹配）
      2. 路径里包含关键业务段（/order/, /cart/ 等）
      3. 兜底：从 Controller 名提取第一个大写前缀
    """
    # 策略 1: Controller 名包含关键业务名
    for hint, domain in _BUSINESS_DOMAIN_HINTS:
        if hint in ctrl_name:
            return domain

    # 策略 2: 路径包含关键业务段
    if full_path:
        path_lower = full_path.lower()
        # 提取路径第一段作为业务名
        parts = [p for p in path_lower.split("/") if p]
        if parts:
            first_segment = parts[0]
            path_domain_map = {
                "order": "订单域 (Order/Delivery/Return)",
                "cart": "购物车域 (Cart)",
                "pay": "支付域",
                "brand": "品牌域",
                "product": "商品域",
                "category": "商品分类域",
                "member": "用户域 (User/Member)",
                "user": "用户域",
                "login": "认证域",
                "auth": "认证域",
                "coupon": "优惠券域",
                "flash": "秒杀活动域",
                "return": "售后域",
                "home": "首页聚合域",
            }
            if first_segment in path_domain_map:
                return path_domain_map[first_segment]

    # 策略 3: 兜底
    import re as _re
    m = _re.match(r"([A-Z][a-zA-Z]+)", ctrl_name)
    if m:
        return f"{m.group(1)} 域"
    return "其他域"


def _interface_semantic_key(iface: dict) -> tuple:
    """生成接口的语义排序 key，用于推断业务流程顺序。

    CRUD 生命周期顺序: create(INSERT) → update → read → delete。
    读操作排在删除之前，避免生成"删完再查"这类伪流程。
    """
    method = iface.get("method", "GET")
    db_ops = iface.get("db", {}).get("tables_touched", [])
    db_op_set = {t.get("operation", "READ") for t in db_ops}
    if "INSERT" in db_op_set:
        write_weight = 1
    elif "UPDATE" in db_op_set:
        write_weight = 2
    elif "READ" in db_op_set:
        write_weight = 3
    elif "DELETE" in db_op_set:
        write_weight = 4
    else:
        write_weight = 5
    return (write_weight, _HTTP_SEMANTIC.get(method, 6), iface.get("full_path", ""))


_ACTION_SEGMENTS = {
    "export", "import", "importdata", "download", "upload", "avatar",
    "template", "print", "preview",
}

# 终点动作：删除/关闭/支付/登出之后不会再"产出"可被下游消费的资源 id
_TERMINAL_SEGMENTS = {
    "delete", "remove", "clear", "close", "cancel", "refund", "logout",
    "pay", "paysuccess", "paycallback", "complete", "finish", "settle",
    "abort", "rollback",
}

# hub 表：被大量接口共享的"全局表"，作为链路锚点时降权（不是业务主线）
_HUB_TABLES = {
    "sys_user", "users", "sys_config", "sys_dict_data", "sys_dict_type",
    "sys_menu", "sys_role", "sys_dept", "sys_post",
}

# 路径动词语义猜测（Step 3.5）默认关闭：
# 它会把 GET list → POST export、GET → POST create 这类没有因果关系的接口连成"流程"，
# 实测在 RuoYi 等管理后台会产生大量伪链路。需要时显式开启并只在低置信附录中展示。
ENABLE_SEMANTIC_FLOW_GUESS = False

# ── Step 3.5 动词语义推断：统一阶段词表 ─────────────────────────────
# 阶段编号越小越靠前：查询(0) < 创建(1) < 更新(2) < 支付(3) < 执行(4)
#                    < 完成(5) < 撤销(6) < 删除(7)
# 词表同时用于"动词识别"和"阶段判定"，避免两处词表漂移。
_SEMANTIC_VERB_STAGES: dict[str, int] = {
    **{v: 0 for v in (
        "get", "list", "search", "detail", "show", "page", "query", "find",
        "simplelist", "listall", "selectlist", "withattr", "listtree",
        "info", "count", "tree", "lazy", "select",
    )},
    **{v: 1 for v in (
        "create", "add", "submit", "save", "join", "register", "generate", "build",
        "confirmorder", "confirmsession", "confirmcartorder",
    )},
    **{v: 2 for v in (
        "update", "set", "bind", "link", "config", "apply", "confirm", "verify",
        "verifystatus", "check", "reset", "alloc", "change",
        "updatehidden", "updatestatus", "updaterecommendstatus",
        "updatepublishstatus", "updatenavstatus", "updateshowstatus",
        "updatefactorystatus", "updatequantity", "updateattr", "updateinfo",
        "updateverify",
    )},
    **{v: 3 for v in (
        "pay", "paycallback", "paysuccess", "payfail", "checkpay", "checkstatus",
    )},
    **{v: 4 for v in (
        "execute", "ship", "deliver", "delivery", "deliverylist",
        "process", "handle", "send", "dispatch",
    )},
    **{v: 5 for v in (
        "complete", "finish", "close", "settle", "receive",
        "confirmreceive", "confirmreceiving",
    )},
    **{v: 6 for v in (
        "cancel", "refund", "reverse", "abort", "rollback",
        "cancelorder", "canceluserorder", "canceltimeoutorder",
    )},
    **{v: 7 for v in (
        "delete", "remove", "clear", "deletebatch", "deletecategory", "deletecoupon",
    )},
}

# 长词优先（同一位置有多个候选时取最具体的动词），且顺序固定，保证结果可复现。
_SEMANTIC_VERBS_ORDERED: tuple[str, ...] = tuple(
    sorted(_SEMANTIC_VERB_STAGES, key=lambda v: (-len(v), v))
)

_CAMEL_TOKEN_RE = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")


def _path_tokens(segment: str) -> set[str]:
    """把一个路径段拆成可精确比对的 token 集合。

    覆盖三种常见写法：
      - 短横/下划线/混写：`import-table` / `import_table`
      - camelCase：`generateOrder` → generate + order
      - 带路径变量或数字后缀：`{id}` 丢弃、`list2` → list2 与 list
    """
    raw_seg = re.sub(r"\{[^}]*\}", "", segment or "")
    if not raw_seg:
        return set()
    tokens: set[str] = set()
    for raw in re.split(r"[^A-Za-z0-9]+", raw_seg):
        if not raw:
            continue
        lowered = raw.lower()
        tokens.add(lowered)
        tokens.add(re.sub(r"\d+$", "", lowered))
        for part in _CAMEL_TOKEN_RE.findall(raw):
            tokens.add(part.lower())
    return {t for t in tokens if t}


def _is_action_interface(iface: dict) -> bool:
    """导出/导入/上传等动作型接口不是业务流转节点，不能作为后继。"""
    if iface.get("method", "GET") not in ("GET", "POST"):
        return False
    segments = {p.lower() for p in re.split(r"[^A-Za-z0-9]+", iface.get("full_path", "")) if p}
    return bool(segments & _ACTION_SEGMENTS)


def _primary_tables(iface: dict) -> set[str]:
    """推断接口的主实体表：优先写操作 + 与路径/Controller 词根重合的表。

    避免把 sys_role_menu / sys_user_role 这类关联表的写操作当成业务流程主线。
    """
    ops = [t for t in iface.get("db", {}).get("tables_touched", []) if t.get("table")]
    if not ops:
        return set()
    writes = [t for t in ops if t.get("operation") in ("INSERT", "UPDATE", "DELETE")] or ops
    tokens = {p.lower() for p in re.split(r"[^A-Za-z0-9]+", iface.get("full_path", "")) if p}
    tokens |= {p.lower() for p in re.split(r"[^A-Za-z0-9]+", iface.get("controller", "")) if p}

    def _score(t: dict) -> tuple[int, int]:
        parts = set(t["table"].lower().split("_"))
        overlap = len(parts & tokens)
        op_rank = {"INSERT": 3, "UPDATE": 2, "DELETE": 1}.get(t.get("operation"), 0)
        return (overlap, op_rank)

    best = max(_score(t) for t in writes)
    return {t["table"] for t in writes if _score(t) == best}


def _flow_style(iface: dict) -> str:
    """按主实体表的真实 DB 操作决定颜色，而不是"碰巧包含 DELETE 就算删除"。"""
    primary = _primary_tables(iface)
    ops = {t.get("operation") for t in iface.get("db", {}).get("tables_touched", [])
           if t.get("table") in primary}
    if "INSERT" in ops:
        return "insert"
    if "UPDATE" in ops:
        return "update"
    if "DELETE" in ops:
        return "delete"
    if iface.get("method") == "GET":
        return "read"
    return "step"


def _path_role_hint(iface: dict) -> str:
    """从 REST 路径语义判断 CRUD 角色（优先于 DB 操作集合）。

    典型问题：/order/update/moneyInfo 会 INSERT 操作流水表而被判成 create，
    但它在业务上是更新。路径动词能稳定区分这类"写操作流水"的更新接口。
    """
    segs = {p.lower() for p in re.split(r"[^A-Za-z0-9]+", iface.get("full_path", "")) if p}
    if not segs:
        return ""
    delete_tokens = {"delete", "remove", "clear", "cancel", "refund", "revoke"}
    update_tokens = {"update", "modify", "edit", "change", "set", "assign", "grant",
                     "reset", "status", "pay", "confirm"}
    create_tokens = {"create", "add", "save", "insert", "register", "submit", "generate"}
    for seg in segs:
        if seg in delete_tokens or any(seg.startswith(t) for t in ("delete", "remove")):
            return "delete"
    for seg in segs:
        if seg in update_tokens or any(seg.startswith(t) for t in ("update", "modify", "change")):
            return "update"
    for seg in segs:
        if seg in create_tokens or any(seg.startswith(t) for t in ("create", "add")):
            return "create"
    if (iface.get("method") or "").upper() == "GET":
        return "read"
    return ""


def _flow_role(iface: dict) -> str:
    """接口在 CRUD 生命周期中的角色，用于避免同一链路出现多个 update/read。"""
    primary = _primary_tables(iface)
    ops = {t.get("operation") for t in iface.get("db", {}).get("tables_touched", [])
           if t.get("table") in primary}
    if "INSERT" in ops:
        return "create"
    if "UPDATE" in ops:
        return "update"
    if "DELETE" in ops:
        return "delete"
    if "READ" in ops or iface.get("method") == "GET":
        return "read"
    return "other"


def _shared_tables(a: dict, b: dict) -> set[str]:
    """两个接口共享的 DB 表集合。"""
    ta = {t.get("table", "") for t in a.get("db", {}).get("tables_touched", [])}
    tb = {t.get("table", "") for t in b.get("db", {}).get("tables_touched", [])}
    return ta & tb


def _can_follow(producer: dict, consumer: dict, shared: set[str]) -> bool:
    """判断 consumer 是否可能是 producer 的下一步业务步骤。

    只保留"写 → 读/改/删"的表事件因果关系：
      1. 共享表必须是双方的主实体表（排除关联表/日志表造成的误连）
      2. producer 在共享表上必须有写操作（INSERT/UPDATE/DELETE）
      3. consumer 必须在共享表上做 READ/UPDATE/DELETE，不能是纯读→纯读
      4. 动作型接口（export/import/upload…）不作为后继
    """
    if not shared or producer["id"] == consumer["id"]:
        return False
    if consumer.get("method") not in ("GET", "PUT", "PATCH", "DELETE"):
        return False

    p_primary = _primary_tables(producer)
    c_primary = _primary_tables(consumer)
    if not (shared & p_primary):
        return False
    if c_primary and not (shared & c_primary):
        return False
    if _is_action_interface(consumer):
        return False
    if _is_action_interface(producer):
        return False

    p_ops = {t.get("operation") for t in producer.get("db", {}).get("tables_touched", [])
             if t.get("table") in shared}
    c_ops = {t.get("operation") for t in consumer.get("db", {}).get("tables_touched", [])
             if t.get("table") in shared}
    if not (p_ops & {"INSERT", "UPDATE", "DELETE"}):
        return False
    if not (c_ops & {"READ", "UPDATE", "DELETE"}):
        return False
    # 删除是终点：删除之后再接任何接口都是伪流程
    if producer.get("method") == "DELETE" or _flow_role(producer) == "delete":
        return False
    return True


def _is_identity_field(name: str, entity: str = "") -> bool:
    """id / <entity>Id / <entity>_id 这类资源标识字段。

    父节点引用（pid / parentId / *_parent_id）与来源/目标引用显式排除，
    避免"按父节点查子列表"被当成业务先后（见 flow_rules.is_resource_identity）。
    """
    return is_resource_identity(name, entity)


def _param_type_map(iface: dict) -> dict[str, str]:
    """consumer 的 path/query 参数名（归一化）→ 声明类型。"""
    out: dict[str, str] = {}
    request = iface.get("request", {}) or {}
    for key in ("path_params", "query_params"):
        for p in request.get(key, []) or []:
            if isinstance(p, dict) and p.get("name"):
                out[normalize_field(p["name"])] = p.get("type", "")
    return out


def _body_field_type_map(iface: dict, side: str = "response") -> dict[str, str]:
    """body 字段名（归一化）→ 类型。side=response 为产出，request 为入参。"""
    out: dict[str, str] = {}
    for f in (iface.get(side, {}) or {}).get("body_fields", []) or []:
        if isinstance(f, dict) and f.get("name"):
            out[normalize_field(f["name"])] = f.get("type", "")
    return out


def _same_scope(a: dict, b: dict) -> bool:
    """同路径实体才允许字段级串联。

    字段级推断必须比表因果更严：同 Controller 下的不同实体（如
    /system/user 与 /system/role）不构成资源依赖；Controller 只在
    路径无法解析出实体时作兜底。
    """
    ea = entity_from_path(a.get("full_path", ""))
    eb = entity_from_path(b.get("full_path", ""))
    if ea and eb:
        return is_same_entity(ea, eb)
    return bool(a.get("controller")) and a.get("controller") == b.get("controller")


def _strip_wrapper(field: str) -> str:
    """去掉响应包装前缀：data.userId -> userId，result.data.id -> id。"""
    return field.split(".")[-1]


_READ_SEGMENTS = {
    "list", "query", "search", "page", "detail", "get", "info", "find",
    "select", "count", "tree", "lazy", "withattr",
}


def _is_read_like(iface: dict) -> bool:
    """读类接口（含用 POST 承载的查询接口）不能作为字段依赖的 producer。"""
    if _flow_role(iface) == "read":
        return True
    segs = {p.lower() for p in re.split(r"[^A-Za-z0-9]+", iface.get("full_path", "")) if p}
    return bool(segs & _READ_SEGMENTS)


def _is_terminal_action(iface: dict) -> bool:
    """删除/关闭/支付等终点动作不能作为字段依赖的 producer。"""
    segs = {p.lower() for p in re.split(r"[^A-Za-z0-9]+", iface.get("full_path", "")) if p}
    return bool(segs & _TERMINAL_SEGMENTS) or _flow_role(iface) == "delete"


# 生命周期终结点（破坏性动作）：create/update 之后再删除/取消属于"生命周期对"，
# 不是典型业务先后。支付/发货/完成是正向状态迁移，不在此列。
_LIFECYCLE_END_SEGMENTS = {
    "delete", "deletebatch", "remove", "clear", "cancel", "cancelorder",
    "canceluserorder", "canceltimeoutorder", "refund", "reverse", "abort",
    "rollback", "logout",
}


# 统一响应包装的元数据字段（不含业务 data 内部字段）：
# 命中这些字段说明 DTO 没能解析出来（如 AjaxResult extends HashMap），
# 此时 producer 的"产出字段"应回退到请求体 DTO。
_WRAPPER_ONLY_FIELDS = {
    "serialversionuid", "code", "msg", "message", "data", "total", "rows",
    "codetag", "msgtag", "datatag", "success", "timestamp", "traceid",
    "requestid", "status", "path",
}


def _is_wrapper_only_fields(fields: list[str]) -> bool:
    return bool(fields) and all(normalize_field(f) in _WRAPPER_ONLY_FIELDS for f in fields)


def _consumer_is_lifecycle_end(iface: dict) -> bool:
    """consumer 是否是破坏性终结点（删除/取消/退款），用于标记 lifecycle_pair。

    只看 HTTP 方法或路径语义，不看 DB 操作集合——像 authRole（先删后插关联表）
    这类"授权"接口不是生命周期终点。
    """
    if (iface.get("method") or "").upper() == "DELETE":
        return True
    segs = {p.lower() for p in re.split(r"[^A-Za-z0-9]+", iface.get("full_path", "")) if p}
    # deleteOrder / cancelUserOrder 这类粘连写法也要识别
    return any(seg in _LIFECYCLE_END_SEGMENTS or
               any(seg.startswith(k) for k in _LIFECYCLE_END_SEGMENTS)
               for seg in segs)


def _field_link_meta(producer: dict, consumer: dict) -> dict | None:
    """字段级依赖的完整判定结果（含角色/生命周期信息）。

    精度护栏（对应调查报告 §6.1）：
      1. consumer 入参必须是资源标识白名单（id / <entity>Id），pid/parentId 排除；
      2. 生产者角色只能是 create/update；create→create、update→update 直接拒绝；
      3. 只有 create→read/update 才保留高置信；update→read 上限 medium；
         create/update→delete 标 lifecycle_pair 并降为 low；
      4. 字段类型明显不兼容（number vs time/boolean）时拒绝；
      5. 额外支持 consumer 的请求体资源 ID（如 POST /pay {orderId}）。
    """
    if producer["id"] == consumer["id"]:
        return None
    if producer.get("method") not in ("POST", "PUT", "PATCH"):
        return None
    if consumer.get("method") not in ("GET", "PUT", "PATCH", "DELETE", "POST"):
        return None
    if _is_action_interface(producer) or _is_action_interface(consumer):
        return None
    if _is_terminal_action(producer):
        return None
    if _is_read_like(producer):
        return None
    if not _same_scope(producer, consumer):
        return None

    p_role = _flow_role(producer)
    c_role = _flow_role(consumer)
    p_hint = _path_role_hint(producer)
    if p_hint in ("create", "update"):
        p_role = p_hint
    if p_role not in ("create", "update"):
        return None
    if c_role == "create":
        return None
    if p_role == "update" and c_role == "update" and consumer.get("method") in ("PUT", "PATCH"):
        # 同一记录连续两次更新不构成流程
        return None

    entity = entity_from_path(producer.get("full_path", "")) or entity_from_path(consumer.get("full_path", ""))
    out_fields = collect_body_fields(producer, "response")
    if not out_fields or _is_wrapper_only_fields(out_fields):
        # 响应只有 code/msg/data 包装（AjaxResult/Map）时，用请求体 DTO 兜底
        out_fields = collect_body_fields(producer, "request")
    if not out_fields:
        return None

    # consumer 入参：path/query + 请求体（body 覆盖 POST /pay {orderId} 这类场景）
    in_fields: list[tuple[str, str, str]] = []  # (字段名, 类型, 来源)
    param_types = _param_type_map(consumer)
    for pname, ptype in param_types.items():
        if _is_identity_field(pname, entity):
            in_fields.append((pname, ptype, "param"))
    # GET/HEAD 没有请求体；把 query 对象误判成 body 会引入伪边
    if (consumer.get("method") or "").upper() not in ("GET", "HEAD"):
        for bname, btype in _body_field_type_map(consumer, "request").items():
            if _is_identity_field(bname, entity):
                in_fields.append((bname, btype, "body"))
    if not in_fields:
        return None

    out_types = _body_field_type_map(producer, "response")
    lifecycle = _consumer_is_lifecycle_end(consumer)
    best: dict | None = None
    for of in out_fields:
        of_type = out_types.get(normalize_field(of), "")
        for inf, in_type, in_source in in_fields:
            matched, conf, ev = fields_match(of, inf)
            if not matched:
                continue
            if not types_compatible(of_type, in_type):
                continue
            if lifecycle:
                conf = min(conf, 0.60)
            elif p_role == "update":
                conf = min(conf, 0.75)
            elif c_role not in ("read", "update", "delete"):
                # consumer 没有 DB 追踪（触发型/状态型接口）→ 不高于 medium
                conf = min(conf, 0.75)
            evidence = (
                f"{producer['id']}:{of} → {consumer['id']}:{inf} "
                f"({ev}; {p_role}→{'update' if c_role == 'delete' and not lifecycle else c_role}; "
                f"in={in_source}"
                + ("; lifecycle_pair" if lifecycle else "") + ")"
            )
            if best is None or conf > best["confidence"]:
                best = {
                    "confidence": round(conf, 2),
                    "evidence": evidence,
                    "producer_role": p_role,
                    "consumer_role": c_role,
                    "lifecycle_pair": lifecycle,
                    "matched_field": of,
                    "matched_param": inf,
                    "input_source": in_source,
                }
    return best


def _field_link(producer: dict, consumer: dict) -> tuple[bool, float, str]:
    """字段级依赖：producer 产出字段 → consumer 的资源标识入参。

    返回 (matched, confidence, evidence)。仅用于"无共享表因果"的补充推断，
    约束见 `_field_link_meta`（同实体、标识白名单、角色顺序、类型兼容）。
    """
    meta = _field_link_meta(producer, consumer)
    if not meta:
        return False, 0.0, ""
    return True, meta["confidence"], meta["evidence"]


def _conf_label(conf: float) -> str:
    if conf >= 0.95:
        return "high"
    if conf >= 0.70:
        return "medium"
    return "low"


def _wilson_lower_bound(successes: int, attempts: int, z: float = 1.96) -> float:
    """Wilson 成功率的置信下界（实现见 flow_rules，与 analyzer 共用）。"""
    return wilson_lower_bound(successes, attempts, z)


def _feedback_is_dependency_failure(edge: dict) -> bool:
    """反馈失败是否属于依赖提取类失败（只有这类失败才值得剪枝）。"""
    failures = edge.get("last_failures") or edge.get("failure_classes") or []
    if not failures:
        return True
    return any(str(f).startswith("dependency") for f in failures)


def _build_business_flow_chains(ifaces: list[dict],
                                param_flows: list[dict] | None = None,
                                flow_edges: list[dict] | None = None,
                                feedback: dict | None = None) -> list[dict]:
    """从接口列表推断业务流程链路。

    Args:
        ifaces: registry.interfaces
        param_flows: registry.param_flows（启发式，仅用于补充已确认链路的字段证据）
        flow_edges: 前端 then/conditional 链（已映射到 api_id），作为顺序证据注入
        feedback: 执行反馈（prune/promote），只有 Wilson 下界达标的边才生效

    返回: [{"name": "链路名称", "domain": "业务域", "steps": [iface, iface, ...], "cross_domain": bool}, ...]
    """
    from collections import defaultdict

    # Step 1: 按业务域分组
    by_domain: dict[str, list[dict]] = defaultdict(list)
    for i in ifaces:
        domain = _detect_business_domain(i.get("controller", "Unknown"), i.get("full_path", ""))
        by_domain[domain].append(i)

    chains: list[dict] = []

    # Step 2: 域内流程链 (同域, 同表因果)
    for domain, domain_ifaces in by_domain.items():
        # 先按共享表聚类
        clusters: list[set[str]] = []  # 每个 cluster 是一组接口 id
        table_to_interfaces: dict[str, list[dict]] = defaultdict(list)
        for i in domain_ifaces:
            for t in i.get("db", {}).get("tables_touched", []):
                table_to_interfaces[t.get("table", "")].append(i)

        # 每个共享表组内按语义排序 + 因果配对
        for table, tbl_ifaces in table_to_interfaces.items():
            # 过滤: 至少 2 个接口才形成链路
            if len(tbl_ifaces) < 2:
                continue

            # 按语义排序
            sorted_ifaces = sorted(tbl_ifaces, key=_interface_semantic_key)

            # 找起点 (INSERT)；导入/上传等动作接口不作为流程起点
            writers = [i for i in sorted_ifaces
                       if any(t.get("operation") in ("INSERT",)
                              for t in i.get("db", {}).get("tables_touched", []))
                       and not _is_action_interface(i)]
            all_writers = [i for i in sorted_ifaces
                           if any(t.get("operation") in ("INSERT", "UPDATE", "DELETE")
                                  for t in i.get("db", {}).get("tables_touched", []))]

            # 链路生成: 以每个 writer 为起点，找所有后续节点
            used_ids: set[str] = set()
            for start in writers[:3]:  # 最多 3 个起点 (避免爆炸)
                if start["id"] in used_ids:
                    continue
                chain = [start]
                used_ids.add(start["id"])
                used_roles = {_flow_role(start)}

                # BFS 扩展后续节点
                current = start
                for _ in range(len(sorted_ifaces)):  # 最多迭代 len 次
                    next_found = False
                    for candidate in sorted_ifaces:
                        if candidate["id"] in used_ids:
                            continue
                        role = _flow_role(candidate)
                        # 一条流程里 create/read/update/delete 各最多一次，避免"每个更新接口都串一遍"
                        if role != "other" and role in used_roles:
                            continue
                        shared = _shared_tables(current, candidate)
                        if not _can_follow(current, candidate, shared):
                            continue
                        chain.append(candidate)
                        used_ids.add(candidate["id"])
                        used_roles.add(role)
                        current = candidate
                        next_found = True
                        break
                    if not next_found:
                        break

                # 链路长度至少 2 才有意义
                if len(chain) >= 2:
                    chain_name = f"{'/'.join(table.split('_')[:2])} 流程"
                    base_conf = "high" if table in _primary_tables(start) else "medium"
                    if table.lower() in _HUB_TABLES:
                        # hub 表（sys_user/sys_dict…）被大量接口共享，作为锚点时降权
                        base_conf = "medium" if base_conf == "high" else "low"
                    chains.append({
                        "name": chain_name,
                        "domain": domain,
                        "steps": chain,
                        "tables": [table],
                        "cross_domain": False,
                        "confidence": base_conf,
                        "hub_table": table.lower() in _HUB_TABLES,
                        "evidence": f"同域表 {table} 的写→读/改/删",
                    })

    # Step 3: 跨域链路 (不同域但共享表) — 比如购物车 → 订单
    # 构建跨域的表关联
    cross_table_map: dict[str, list[dict]] = defaultdict(list)
    for i in ifaces:
        for t in i.get("db", {}).get("tables_touched", []):
            cross_table_map[t.get("table", "")].append(i)

    for table, tbl_ifaces in cross_table_map.items():
        # 按域分组
        domains_in_table: dict[str, list[dict]] = defaultdict(list)
        for i in tbl_ifaces:
            d = _detect_business_domain(i.get("controller", ""), i.get("full_path", ""))
            domains_in_table[d].append(i)

        if len(domains_in_table) < 2:
            continue  # 没有跨域

        # 找跨域链路: 域 A 在 table 上创建 → 域 B 查询同一实体
        # 只用 INSERT→READ，避免 UPDATE→READ 这类没有明确先后关系的误连
        all_write_ifaces = [i for i in tbl_ifaces
                            if any(t.get("operation") == "INSERT"
                                   and t.get("table") == table
                                   for t in i.get("db", {}).get("tables_touched", []))
                            and table in _primary_tables(i)]
        all_read_ifaces = [i for i in tbl_ifaces
                           if any(t.get("operation") == "READ"
                                  and t.get("table") == table
                                  for t in i.get("db", {}).get("tables_touched", []))
                           and (not _primary_tables(i) or table in _primary_tables(i))
                           and not _is_action_interface(i)]

        # 限幅: 每个 writer 最多配对 2 个不同 domain 的 reader，避免爆炸
        writer_paired_domains: dict[str, set[str]] = defaultdict(set)
        # 同一个 (表, 无向域对) 只保留一条跨域边，避免 A×B 与 B×A 双向重复
        seen_cross_pairs: set[tuple[str, str]] = set()
        # C5: 已存在的「相邻步骤对」集合，循环外预建并随新增同步。
        # 原实现用 `pair_key in "→".join(...)` 做子串匹配，等价语义是
        # 「某条链路里 writer 紧接 reader」，此处改为结构化判重，避免 O(链长) 拼接。
        existing_step_pairs: set[tuple[str, str]] = {
            (c["steps"][k]["id"], c["steps"][k + 1]["id"])
            for c in chains
            if len(c.get("steps", [])) >= 2
            for k in range(len(c["steps"]) - 1)
        }

        for writer in all_write_ifaces:
            writer_id = writer["id"]
            writer_domain = _detect_business_domain(writer.get("controller", ""), writer.get("full_path", ""))

            if len(writer_paired_domains[writer_id]) >= 2:
                continue

            for reader in all_read_ifaces:
                reader_id = reader["id"]
                if writer_id == reader_id:
                    continue

                reader_domain = _detect_business_domain(reader.get("controller", ""), reader.get("full_path", ""))
                if writer_domain == reader_domain:
                    continue

                # 读者路径必须能对上共享表实体词根，否则是 DB 追踪误报（如 profile 读到 sys_post）
                reader_tokens = {p.lower() for p in re.split(r"[^A-Za-z0-9]+", reader.get("full_path", "")) if p}
                entity_tokens = {p for p in table.lower().split("_")
                                 if p and p not in {"sys", "biz", "tbl", "tb", "base"}}
                if not (entity_tokens & reader_tokens):
                    continue

                # 限幅: 同 writer 最多 2 个不同 reader
                if len(writer_paired_domains[writer_id]) >= 2:
                    break
                if reader_id in writer_paired_domains[writer_id]:
                    continue

                domain_pair = tuple(sorted((writer_domain, reader_domain)))
                if (table, domain_pair) in seen_cross_pairs:
                    continue

                if (writer_id, reader_id) in existing_step_pairs:
                    continue

                cross = True
                chain_name = f"{writer_domain.split(' ')[0]} → {reader_domain.split(' ')[0]} ({table})"
                chains.append({
                    "name": chain_name,
                    "domain": f"{domain_pair[0]} × {domain_pair[1]}",
                    "steps": [writer, reader],
                    "tables": [table],
                    "cross_domain": cross,
                    "confidence": "medium",
                    "evidence": f"共享表 {table} 的写→读",
                })
                writer_paired_domains[writer_id].add(reader_id)
                seen_cross_pairs.add((table, domain_pair))
                existing_step_pairs.add((writer_id, reader_id))

    # Step 3.5: 业务通用的跨域链路推断（不依赖硬编码关键词） ────────
    # 策略 A: Entity 类型传播 — 接口 A 返回的 Entity/ID 被接口 B 的 body DTO 引用 → A→B
    # 策略 B: 动词语义链 — 同名词根（如 order）上，动词阶段 N 的接口 → 阶段 ≥ N+1 的接口
    # 策略 C: 路径同段（同域同前缀但不同 Controller）— 共享前缀 + 语义顺序 → A→B

    def _extract_verb(path: str) -> str:
        """从路径段中提取业务动词（精确 token 匹配，长词优先，结果确定）。

        分词策略见 `_path_tokens`：动词必须与某个 token 完全相等。
        修复历史问题：
          - 不再用子串包含匹配（`blacklist` 不会被误判成 `list`）；
          - 不再遍历无序集合（同一路径两次运行结果一致）；
          - 没有动词就返回空串，交给调用方跳过，而不是拿最后一段硬猜。
        """
        for segment in (path or "").split("/"):
            if not segment or segment.startswith("{"):
                continue
            tokens = _path_tokens(segment)
            if not tokens:
                continue
            for verb in _SEMANTIC_VERBS_ORDERED:
                if verb in tokens:
                    return verb
        return ""

    def _extract_noun_root(path: str) -> str:
        """提取路径中代表业务实体的名词根。

        规则：
          - /brand/list → "brand"  (单段 = 业务实体)
          - /brand/update/{id} → "brand"
          - /monitor/server → "monitor_server"  (两段都是路径段，拼起来区分 monitor/logininfor)
          - /monitor/logininfor → "monitor_logininfor"
          - /order/generateOrder → "order"
          - /cart/add → "cart"
        """
        import re as _re
        parts = [p for p in path.split("/") if p and not p.startswith("{")]
        if not parts:
            return ""
        # 取前两段，去掉数字后缀
        clean_parts = []
        for p in parts[:2]:
            p = _re.sub(r"\{[^}]+\}", "", p).lower()
            p = _re.sub(r"\d+$", "", p)
            # 去掉常见后缀
            p = _re.sub(r"(list|detail|item|items|info|infos|entity|form|dto|vo|req|res|simplelist|listall|selectlist|withattr|export|download|upload|policy|callback|count|tree|page)$", "", p)
            if p:
                clean_parts.append(p)

        if len(clean_parts) == 1:
            first = clean_parts[0]
        elif len(clean_parts) >= 2:
            # 第二段是典型业务动词/操作 → 只用第一段作名词根
            second_is_action = clean_parts[1] in {
                "add", "create", "submit", "save", "join", "register", "generate", "build",
                "update", "set", "bind", "link", "config", "apply", "confirm", "verify",
                "pay", "check", "execute", "ship", "deliver", "process", "handle", "send",
                "complete", "finish", "close", "settle", "receive",
                "cancel", "refund", "reverse", "abort", "rollback", "delete", "remove", "clear",
                "login", "logout", "auth", "token", "refresh", "password", "reset", "forgot",
                "get", "getproduct", "list", "detail", "show", "page", "query", "find", "search",
                "export", "download", "upload", "import", "callback", "promotion",
                "count", "checkout", "checkstatus", "paysuccess", "payfail", "callback",
                "change", "updatestatus", "updateverify", "updatehidden",
                "confirmorder", "confirmsession", "confirmcartorder",
            }
            if second_is_action:
                first = clean_parts[0]
            else:
                # 第二段是另一个名词（如 monitor/server, monitor/logininfor）→ 拼起来
                first = "_".join(clean_parts[:2])
        else:
            return ""

        # 复数简化
        if first.endswith("ies"):
            first = first[:-3] + "y"
        elif first.endswith("ves"):
            first = first[:-3] + "f"
        elif first.endswith("ses") or first.endswith("xes") or first.endswith("ches") or first.endswith("shes"):
            first = first[:-2]
        elif first.endswith("s") and len(first) > 4:
            first = first[:-1]
        return first

    def _is_meaningful_transition(stage_a: int | None, stage_b: int | None) -> bool:
        """判断两个动词阶段能否构成有意义的业务先后关系。

        允许: create(1)→update(2)→pay(3)→exec(4)→finish(5)；update(2)→cancel(6) 等。
        禁止: 查询(0) 作为前置；阶段不递增；跨度 >4；delete(7) 作前置；
              完成(≥5) 回到创建/更新(≤2)。
        """
        if stage_a is None or stage_b is None:
            return False
        # 起点必须是写/生命周期动作：列表页、详情页不能作为流程起点
        if stage_a < 1:
            return False
        if stage_b <= stage_a:
            return False
        # 跨度不超过 4，避免 create→delete 这类跳太远的配对
        if stage_b - stage_a > 4:
            return False
        # delete(7) 不能作为 source
        if stage_a == 7:
            return False
        # 完成(≥5) 不能回到创建/更新(≤2)
        if stage_a >= 5 and stage_b <= 2:
            return False
        return True

    def _verb_stage(verb: str) -> int | None:
        """动词 → 业务阶段编号；未知动词返回 None（不再用 HTTP 方法猜测）。"""
        if not verb:
            return None
        return _SEMANTIC_VERB_STAGES.get(verb.lower())

    def _semantic_pair_valid(src: dict, dst: dict) -> bool:
        """语义链最终守门：同实体词根 + 动词阶段合法 + 双方都不是动作接口。"""
        if src.get("id") == dst.get("id"):
            return False
        if _is_action_interface(src) or _is_action_interface(dst):
            return False
        noun_a = _extract_noun_root(src.get("full_path", ""))
        noun_b = _extract_noun_root(dst.get("full_path", ""))
        if not noun_a or noun_a != noun_b:
            return False
        return _is_meaningful_transition(
            _verb_stage(_extract_verb(src.get("full_path", ""))),
            _verb_stage(_extract_verb(dst.get("full_path", ""))),
        )

    def _semantic_entity_link(producer: dict, consumer: dict) -> tuple[bool, float, str]:
        """策略 A：producer 产出的资源 ID → consumer **请求体**里的 ID 字段。

        与 Step 3.6 `_field_link` 的分工：
          - 3.6 只看 consumer 的 path/query 参数，覆盖 GET /orders/{id}；
          - 本函数补 body 入参，覆盖 POST /pay {orderId} 这类场景；
          - 同实体允许字段名直接匹配；跨实体只接受 `<producer 实体>Id` 强命名。
        """
        if producer.get("id") == consumer.get("id"):
            return False, 0.0, ""
        if producer.get("method") not in ("POST", "PUT", "PATCH"):
            return False, 0.0, ""
        if consumer.get("method") not in ("POST", "PUT", "PATCH", "GET", "DELETE"):
            return False, 0.0, ""
        if _is_action_interface(producer) or _is_action_interface(consumer):
            return False, 0.0, ""
        if _is_terminal_action(producer) or _is_read_like(producer):
            return False, 0.0, ""

        out_fields = [f for f in collect_body_fields(producer, "response")
                      if _is_identity_field(f)]
        if not out_fields and _flow_role(producer) in ("create", "update"):
            out_fields = [f for f in collect_body_fields(producer, "request")
                          if _is_identity_field(f)]
        in_fields = [f for f in collect_body_fields(consumer, "request")
                     if _is_identity_field(f)]
        if not out_fields or not in_fields:
            return False, 0.0, ""

        p_entity = entity_from_path(producer.get("full_path", ""))
        c_entity = entity_from_path(consumer.get("full_path", ""))
        same_entity = bool(p_entity and is_same_entity(p_entity, c_entity))
        # producer 实体的"身份标识"别名：id / <entity>Id
        alias = {normalize_field("id")}
        if p_entity:
            alias.add(normalize_field(p_entity + "Id"))

        best = (0.0, "")
        for of in out_fields:
            for inf in in_fields:
                matched, conf, ev = fields_match(of, inf)
                if matched:
                    score, why = conf, ev
                elif normalize_field(of) in alias and normalize_field(inf) in alias:
                    # 响应只回 data.id，请求却用 orderId —— 同一资源标识
                    score, why = 0.80, "identity_alias"
                else:
                    continue
                # 跨实体时只接受 <producer 实体>Id，避免 status 之类的同名字段误连
                if not same_entity:
                    if not p_entity or normalize_field(inf) != normalize_field(p_entity + "Id"):
                        continue
                    score = min(score, 0.85)
                if score > best[0]:
                    best = (score, f"{producer['id']}:{of} → {consumer['id']}:{inf} ({why})")
        if best[0] <= 0:
            return False, 0.0, ""
        return True, best[0], best[1]

    def _pair_exists(src_id: str, dst_id: str) -> bool:
        """检查 pair 是否已在某个 chain 中。"""
        for c in chains:
            for i in range(len(c["steps"]) - 1):
                if c["steps"][i]["id"] == src_id and c["steps"][i + 1]["id"] == dst_id:
                    return True
        return False

    def _semantic_support(src: dict, dst: dict, basis: str) -> tuple[str, bool]:
        """语义链的证据支持度与冲突标记（#8 证据融合的最小实现）。

        返回 (support, conflict)：
          - support: shared_table（有共享表证据）/ field（字段传播）/ verb_only（仅动词）
          - conflict: 既有表因果链路里存在反方向边（dst→src），提示优先信任表因果
        """
        shared = bool(_shared_tables(src, dst))
        support = "shared_table" if shared else (
            "field" if basis == "semantic_entity" else "verb_only")
        for c in chains:
            if c.get("semantic"):
                continue
            steps = c.get("steps", [])
            for a, b in zip(steps, steps[1:]):
                if a["id"] == dst["id"] and b["id"] == src["id"]:
                    return support, True
        return support, False

    def _add_semantic_chain(src: dict, dst: dict, domain: str, cross: bool,
                            stage_a: int | None, stage_b: int | None):
        """添加一条动词语义链路（低置信，仅作候选，不参与主链路排序）。"""
        if _pair_exists(src["id"], dst["id"]) or src["id"] == dst["id"]:
            return
        noun = _extract_noun_root(src.get("full_path", "")) or "未知实体"
        support, conflict = _semantic_support(src, dst, "semantic_verb")
        chains.append({
            "name": f"🎯 {src['method']} {src.get('full_path', '')} → {dst['method']} {dst.get('full_path', '')}",
            "domain": domain,
            "steps": [src, dst],
            "tables": sorted(_shared_tables(src, dst)),
            "cross_domain": cross,
            "basis": "semantic_verb",
            "semantic": True,
            "confidence": "low",
            "support": support,
            "conflict": conflict,
            "evidence": f"路径动词阶段 {stage_a}→{stage_b}（实体 {noun}；低置信，需人工确认）",
        })

    # ── Step 3.5: 语义推断（默认关闭） ─────────────────────────────
    # 两条策略都标 semantic=True / confidence=low，并在 Step 4 末尾按开关统一过滤，
    # 不会混入高置信主链路；关闭时整段跳过，也不浪费计算。
    if ENABLE_SEMANTIC_FLOW_GUESS:
        # 策略 B: 动词语义链（同名词根，动词阶段严格递增）
        noun_groups: dict[str, list[dict]] = defaultdict(list)
        for i in ifaces:
            if _is_action_interface(i):
                continue
            nr = _extract_noun_root(i.get("full_path", ""))
            if nr and len(nr) > 1:  # 过滤掉太短的（如 "ci", "us"）
                noun_groups[nr].append(i)

        for noun, group_ifaces in noun_groups.items():
            if len(group_ifaces) < 2:
                continue
            # 只保留能识别出动词的接口；未知动词不猜测
            enriched: list[tuple[int, dict]] = []
            for i in group_ifaces:
                stage = _verb_stage(_extract_verb(i.get("full_path", "")))
                if stage is None:
                    continue
                enriched.append((stage, i))
            # 确定性排序：阶段 → 路径 → id
            enriched.sort(key=lambda x: (x[0], x[1].get("full_path", ""), x[1]["id"]))

            used_sem_pairs: set[tuple[str, str]] = set()
            for idx, (stage_a, iface_a) in enumerate(enriched):
                for stage_b, iface_b in enriched[idx + 1:]:
                    if not _is_meaningful_transition(stage_a, stage_b):
                        continue
                    pair = (iface_a["id"], iface_b["id"])
                    if pair in used_sem_pairs or _pair_exists(*pair):
                        continue
                    used_sem_pairs.add(pair)
                    domain_a = _detect_business_domain(iface_a.get("controller", ""), iface_a.get("full_path", ""))
                    domain_b = _detect_business_domain(iface_b.get("controller", ""), iface_b.get("full_path", ""))
                    cross = domain_a != domain_b
                    _add_semantic_chain(
                        iface_a, iface_b,
                        f"{domain_a} → {domain_b}" if cross else domain_a,
                        cross, stage_a, stage_b,
                    )
                    break  # 每个接口只连一个后继（避免爆炸）

        # 策略 A: Entity 类型传播
        # producer 产出的资源 ID（响应 DTO；或 create/update 的请求体）
        #   → consumer 请求体中的 ID 字段。
        # 与 Step 3.6 互补：3.6 只看 path/query，这里补 body 入参，
        # 并允许跨实体强命名（<producer 实体>Id）。
        sem_writers = [i for i in ifaces
                       if i.get("method") in ("POST", "PUT", "PATCH")
                       and not _is_action_interface(i)
                       and not _is_terminal_action(i)
                       and not _is_read_like(i)]
        sem_consumers = [i for i in ifaces
                         if i.get("method") in ("POST", "PUT", "PATCH", "GET", "DELETE")
                         and not _is_action_interface(i)]
        entity_added = 0
        for writer in sem_writers:
            paired = 0
            for consumer in sem_consumers:
                if paired >= 2 or entity_added >= 10:
                    break
                if _pair_exists(writer["id"], consumer["id"]):
                    continue
                ok, score, evidence = _semantic_entity_link(writer, consumer)
                if not ok:
                    continue
                domain_w = _detect_business_domain(writer.get("controller", ""), writer.get("full_path", ""))
                domain_c = _detect_business_domain(consumer.get("controller", ""), consumer.get("full_path", ""))
                entity = entity_from_path(writer.get("full_path", "")) or _path_prefix(writer["id"]) or "接口"
                support, conflict = _semantic_support(writer, consumer, "semantic_entity")
                chains.append({
                    "name": f"🧬 {entity} 实体传播",
                    "domain": f"{domain_w} → {domain_c}" if domain_w != domain_c else domain_w,
                    "steps": [writer, consumer],
                    "tables": sorted(_shared_tables(writer, consumer)),
                    "cross_domain": domain_w != domain_c,
                    "basis": "semantic_entity",
                    "semantic": True,
                    "confidence": "low",
                    "score": round(score, 2),
                    "support": support,
                    "conflict": conflict,
                    "evidence": f"实体字段传播（score={score:.2f}；低置信，需人工确认）: {evidence}",
                })
                paired += 1
                entity_added += 1
        if entity_added:
            log.info("  Step 3.5-A 实体字段传播: +%d 条语义链路", entity_added)

    # ── 策略 C: 跨域同路径前缀（不同 Controller 但相同路径前缀） ──
    # 比如 /member/xxx (UmsMemberController) 和 /order/xxx (OmsOrderController)
    # 虽然不同前缀，但同属"订单流程"语义群
    # 不做 mall 硬编码，而是用通用逻辑: 接口 A POST/创建类 且 A 有 UPDATE ops 写表 X
    #                                接口 B 任何方法 且 B 读表 X
    #                                但已在 Step 3 处理了，这里补充"动词不同但表相同"的场景

    # Step 3.6: 字段级参数依赖（共享表因果缺失时的补充推断）
    # 与 api-impact-analyzer 共用 flow_rules.fields_match，保证 api_flows 与 odg 判定一致。
    ifaces_by_id = {i["id"]: i for i in ifaces}
    covered_pairs: set[tuple[str, str]] = set()
    for c in chains:
        for a, b in zip(c["steps"], c["steps"][1:]):
            covered_pairs.add((a["id"], b["id"]))

    def _make_param_chain(w: dict, r: dict, meta: dict) -> dict:
        conf = meta["confidence"]
        chain = {
            "name": f"{_path_prefix(w['id']) or '接口'} 参数依赖",
            "domain": _detect_business_domain(w.get("controller", ""), w.get("full_path", "")),
            "steps": [w, r],
            "tables": [],
            "cross_domain": False,
            "basis": "param",
            "confidence": _conf_label(conf),
            "score": conf,
            "producer_role": meta["producer_role"],
            "consumer_role": meta["consumer_role"],
            "param_field": meta["matched_field"],
            "param": meta["matched_param"],
            "input_source": meta.get("input_source", ""),
            "evidence": f"字段级参数匹配: {meta['evidence']}",
        }
        if meta.get("lifecycle_pair"):
            chain["lifecycle_pair"] = True
        return chain

    param_added = 0
    entity_quota: dict[str, int] = defaultdict(int)
    PARAM_ENTITY_QUOTA = 3
    PARAM_GLOBAL_LIMIT = 60
    registry_links: dict[tuple[str, str], dict] = {}
    for pf in param_flows or []:
        fa = pf.get("from", {}).get("api", "")
        ta = pf.get("to", {}).get("api", "")
        if fa in ifaces_by_id and ta in ifaces_by_id:
            registry_links[(fa, ta)] = {
                "field": pf.get("from", {}).get("field", ""),
                "param": pf.get("to", {}).get("param", ""),
            }

    def _pair_chain(src_id: str, dst_id: str) -> dict | None:
        for c in chains:
            for a, b in zip(c["steps"], c["steps"][1:]):
                if a["id"] == src_id and b["id"] == dst_id:
                    return c
        return None

    def _attach_param_support(c: dict, meta: dict) -> None:
        """表因果链已覆盖的边：补字段级证据，高置信匹配时升为 high。"""
        text = meta["evidence"]
        if text in (c.get("param_links") or []):
            return
        c.setdefault("param_links", []).append(text)
        if c.get("evidence"):
            c["evidence"] += f"；字段级参数依赖: {text}"
        if meta["confidence"] >= 0.95:
            c["confidence"] = "high"

    # (a) registry.param_flows 不单独造链（其 field 候选是启发式，单独成链噪声大），
    #     只给已确认链路的相邻步骤补充"字段依赖"证据。
    for c in chains:
        for a, b in zip(c["steps"], c["steps"][1:]):
            link = registry_links.get((a["id"], b["id"]))
            if not link:
                continue
            entity = entity_from_path(b.get("full_path", ""))
            if not _is_identity_field(link["param"], entity):
                continue
            if not fields_match(_strip_wrapper(link["field"]), link["param"])[0]:
                continue
            text = f"{link['field']} → {link['param']} (registry.param_flows)"
            c.setdefault("param_links", []).append(text)
            if c.get("evidence"):
                c["evidence"] += f"；字段依赖: {text}"

    # (b) 同实体字段匹配补充（producer 产出字段 → consumer 资源标识入参）
    #     先收集候选再按实体排序取前 3，避免"按路径字典序"挤掉 create→read 详情查询。
    param_candidates: dict[str, list[tuple]] = defaultdict(list)
    for domain, domain_ifaces in by_domain.items():
        writers = sorted(
            [i for i in domain_ifaces
             if i.get("method") in ("POST", "PUT", "PATCH") and not _is_action_interface(i)],
            key=_interface_semantic_key)
        readers = sorted(
            [i for i in domain_ifaces
             if i.get("method") in ("GET", "PUT", "PATCH", "DELETE", "POST")
             and not _is_action_interface(i)],
            key=_interface_semantic_key)
        for w in writers:
            for r in readers:
                if (w["id"], r["id"]) in covered_pairs:
                    # 表因果链已覆盖：字段证据用于升权，不重复造链
                    meta = _field_link_meta(w, r)
                    if meta and meta["confidence"] >= 0.95:
                        existing = _pair_chain(w["id"], r["id"])
                        if existing is not None:
                            _attach_param_support(existing, meta)
                    continue
                meta = _field_link_meta(w, r)
                if not meta:
                    continue
                entity = (entity_from_path(r.get("full_path", ""))
                          or entity_from_path(w.get("full_path", "")) or "_unknown")
                # 排序键：置信度高优先 → GET/详情读优先 → 非生命周期优先 → 路径稳定
                consumer_rank = 0 if (r.get("method") == "GET" and not meta.get("lifecycle_pair")) else (
                    2 if meta.get("lifecycle_pair") else 1)
                sort_key = (-meta["confidence"], consumer_rank,
                            r.get("full_path", ""), w.get("full_path", ""))
                param_candidates[entity].append((sort_key, w, r, meta))

    for entity in sorted(param_candidates):
        for _, w, r, meta in sorted(param_candidates[entity], key=lambda x: x[0]):
            if param_added >= PARAM_GLOBAL_LIMIT:
                break
            if entity_quota[entity] >= PARAM_ENTITY_QUOTA:
                break
            chains.append(_make_param_chain(w, r, meta))
            covered_pairs.add((w["id"], r["id"]))
            entity_quota[entity] += 1
            param_added += 1

    if param_added:
        log.info("  Step 3.6 字段级参数依赖: +%d 条 param 链路", param_added)

    # Step 3.7: 前端顺序证据（then_chains / conditional_chains）注入
    # 证据已经在浏览器/前端代码里真实存在，只做"补齐 + 升权"，不覆盖表因果。
    ifaces_by_id = {i["id"]: i for i in ifaces}
    flow_edges = flow_edges or []

    def _bump_conf(label: str) -> str:
        return {"low": "medium", "medium": "high", "high": "high"}.get(label, label)

    frontend_added = 0
    for fe in flow_edges:
        src = ifaces_by_id.get(fe.get("from_api", ""))
        dst = ifaces_by_id.get(fe.get("to_api", ""))
        if not src or not dst or src["id"] == dst["id"]:
            continue
        chain_type = fe.get("chain_type", "then_chain")
        evidence_text = (
            f"前端 {chain_type} {fe.get('file', '')}:{fe.get('line', '')} "
            f"{src.get('method')} {src.get('full_path')} → {dst.get('method')} {dst.get('full_path')}"
        )
        existing = _pair_chain(src["id"], dst["id"])
        if existing is not None:
            existing.setdefault("frontend_support", []).append(evidence_text)
            existing["confidence"] = _bump_conf(existing.get("confidence", "medium"))
            if fe.get("condition_code"):
                existing.setdefault("frontend_conditions", []).append(str(fe["condition_code"]))
            continue
        # 反向边已存在 → 标冲突，不新建
        conflict = _pair_chain(dst["id"], src["id"]) is not None
        conf = "high" if chain_type == "then_chain" and float(fe.get("confidence", 0.9)) >= 0.9 else "medium"
        if conflict:
            conf = "low"
        chains.append({
            "name": f"{_path_prefix(src['id']) or '接口'} 前端调用顺序",
            "domain": _detect_business_domain(src.get("controller", ""), src.get("full_path", "")),
            "steps": [src, dst],
            "tables": sorted(_shared_tables(src, dst)),
            "cross_domain": _detect_business_domain(src.get("controller", ""), src.get("full_path", ""))
                            != _detect_business_domain(dst.get("controller", ""), dst.get("full_path", "")),
            "basis": "frontend",
            "confidence": conf,
            "conflict": conflict,
            "frontend_support": [evidence_text],
            "evidence": f"前端调用顺序证据: {evidence_text}",
        })
        frontend_added += 1
    if frontend_added:
        log.info("  Step 3.7 前端顺序证据: +%d 条前端链路", frontend_added)

    # Step 4: 排序 + 去重 + 截断
    # 优先级: 典型业务流程 > 跨域链路 > 前端顺序 > 字段级 > 语义推断
    def _chain_priority(c: dict) -> tuple:
        steps = c["steps"]
        full_path = steps[0].get("full_path", "") if steps else ""
        cross = c.get("cross_domain", False)

        # 1. 常见业务实体路径优先 (cart/order/member/pay/coupon/flash/home/brand/product)
        common_biz = bool(re.search(r"/(cart|order|member|pay|coupon|flash|home|subject|promotion|recommend|brand|product|return|delivery|login|auth|register)", full_path))
        biz_pri = 0 if common_biz else 1

        # 2. 证据强度：表因果 > 跨域 > 前端顺序 > 字段级 > 语义推断
        basis = c.get("basis")
        if basis == "frontend":
            cross_pri = 2
        elif basis == "param":
            cross_pri = 3
        elif c.get("semantic"):
            cross_pri = 4
        elif cross:
            cross_pri = 1
        else:
            cross_pri = 0

        # 3. hub 表降权（锚点集中时把管理后台 CRUD 排后）
        hub_pri = 1 if c.get("hub_table") else 0

        # 4. 链路长度 + 确定性 tie-break（同一产物两次生成顺序一致）
        seq = tuple(s["id"] for s in steps)
        return (biz_pri, cross_pri, hub_pri, -len(steps), seq)

    chains.sort(key=_chain_priority)

    # 去重: 如果两条链路有相同的 steps 序列 → 保留优先级更高的
    seen_seqs: set[tuple[str, ...]] = set()
    unique_chains: list[dict] = []
    for c in chains:
        seq = tuple(s["id"] for s in c["steps"])
        if seq not in seen_seqs:
            seen_seqs.add(seq)
            unique_chains.append(c)

    # 执行反馈：Wilson 下界达标的边才晋升，明确失败的边剪枝
    fb_promote: set[tuple[str, str]] = set()
    fb_prune: set[tuple[str, str]] = set()
    for e in (feedback or {}).get("edges", []) or []:
        frm, to = e.get("from", ""), e.get("to", "")
        if not frm or not to:
            continue
        attempts = int(e.get("attempts", e.get("appearances", 0)) or 0)
        sr = float(e.get("success_rate", 0.0) or 0.0)
        lb = e.get("wilson_lower_bound")
        if lb is None:
            lb = _wilson_lower_bound(int(round(sr * attempts)), attempts)
        lb = float(lb or 0.0)
        if attempts >= FEEDBACK_PROMOTE_MIN_ATTEMPTS and lb >= FEEDBACK_PROMOTE_MIN_LOWER_BOUND:
            fb_promote.add((frm, to))
        elif attempts >= FEEDBACK_PRUNE_MIN_ATTEMPTS and (
                lb < FEEDBACK_PRUNE_LOWER_BOUND
                or (sr < FEEDBACK_PRUNE_SUCCESS_RATE and _feedback_is_dependency_failure(e))):
            fb_prune.add((frm, to))

    for c in unique_chains:
        pairs = [(a["id"], b["id"]) for a, b in zip(c["steps"], c["steps"][1:])]
        if any(p in fb_promote for p in pairs):
            c["confidence"] = _bump_conf(c.get("confidence", "medium"))
            c["exec_verified"] = True
        if any(p in fb_prune for p in pairs):
            c["rejected_by_feedback"] = True

    unique_chains = [c for c in unique_chains if not c.get("rejected_by_feedback")]

    # 最终守门：每条链的相邻步骤都必须满足"主实体表写→读/改/删"因果，
    # 兜底剔除任何策略分支（如路径同段猜测）产生的伪链路
    def _chain_valid(c: dict) -> bool:
        steps = c.get("steps", [])
        if len(steps) < 2:
            return False
        basis = c.get("basis")
        if basis == "frontend":
            # 前端顺序证据在注入时已校验 api_id 与动作接口
            return True
        if basis == "param":
            return all(_field_link(a, b)[0] for a, b in zip(steps, steps[1:]))
        if basis == "semantic_entity":
            # 策略 A 的链路不走表因果，用自己的字段传播规则复检
            return all(_semantic_entity_link(a, b)[0] for a, b in zip(steps, steps[1:]))
        if c.get("semantic"):
            # 策略 B 的链路用同词根 + 阶段递增复检
            return all(_semantic_pair_valid(a, b) for a, b in zip(steps, steps[1:]))
        return all(_can_follow(a, b, _shared_tables(a, b))
                   for a, b in zip(steps, steps[1:]))

    unique_chains = [c for c in unique_chains if _chain_valid(c)]

    if not ENABLE_SEMANTIC_FLOW_GUESS:
        unique_chains = [c for c in unique_chains if not c.get("semantic")]
    else:
        for c in unique_chains:
            if c.get("semantic"):
                c.setdefault("confidence", "low")
                c.setdefault("evidence", "路径动词语义推断（低置信，需人工确认）")

    return unique_chains[:60]  # 最多返回 60 条链路


# ── 前端顺序证据 → api_id 映射 ──────────────────────────────────────

def _normalize_backend_path(path: str) -> str:
    """与 frontend_backend_matcher._normalize_backend_url 同口径。"""
    u = (path or "").strip().rstrip("/")
    u = re.sub(r"^https?://[^/]+", "", u)
    u = re.sub(r"/\$\{[^}]+\}", "/{param}", u)
    u = re.sub(r"/:[\w]+", "/{param}", u)
    u = re.sub(r"/<[^>]+>", "/{param}", u)
    u = re.sub(r"/\{[^}]+\}", "/{param}", u)
    return u.lower()


def _build_frontend_flow_edges(frontend_graph: dict | None,
                              match_result: dict | None,
                              interfaces: list[dict]) -> list[dict]:
    """把前端 then/conditional 链映射到后端 api_id。

    返回: [{from_api, to_api, chain_type, confidence, frontend, file, line, condition_code}]
    无法映射到后端接口的边直接丢弃（宁缺毋滥）。
    """
    if not frontend_graph or not match_result:
        return []

    path_to_id = {(i.get("method"), i.get("full_path")): i.get("id") for i in interfaces}
    # matcher 的 backend_path 是归一化后的（小写 + {param}），需要同口径索引
    for i in interfaces:
        path_to_id[(i.get("method"), _normalize_backend_path(i.get("full_path", "")))] = i.get("id")
    norm_to_backend: dict[tuple[str, str], tuple[str, str]] = {}
    for m in match_result.get("matched", []) or []:
        key = (m.get("frontend_method", ""), m.get("normalized_frontend", ""))
        norm_to_backend[key] = (m.get("backend_method", ""), m.get("backend_path", ""))

    def _resolve(method: str, url: str) -> str:
        backend = norm_to_backend.get((method, url))
        if backend:
            return path_to_id.get(backend, "")
        # matcher 只覆盖调用记录里的 URL；包装函数链可能没进 matched，直接按路径归一化兜底
        return path_to_id.get((method, _normalize_backend_path(url)), "")

    edges: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for chain_key in ("then_chains", "conditional_chains"):
        for e in frontend_graph.get(chain_key, []) or []:
            from_api = _resolve(e.get("from_method", ""), e.get("from_url", ""))
            to_api = _resolve(e.get("to_method", ""), e.get("to_url", ""))
            if not from_api or not to_api or from_api == to_api:
                continue
            chain_type = e.get("chain_type", chain_key)
            key = (from_api, to_api, chain_type)
            if key in seen:
                continue
            seen.add(key)
            edges.append({
                "from_api": from_api,
                "to_api": to_api,
                "chain_type": chain_type,
                "confidence": e.get("confidence", 0.9),
                "frontend": e.get("frontend", ""),
                "file": e.get("file", ""),
                "line": e.get("line", ""),
                "condition_code": e.get("condition_code", ""),
            })
    edges.sort(key=lambda x: (x["from_api"], x["to_api"], x["chain_type"]))
    return edges


# ── OpenAPI links 回填（内部证据，不承诺网关可移植） ────────────────

def _attach_openapi_links(registry: dict, chains: list[dict]) -> int:
    """基于字段级参数依赖链路，给 openapi.json 的 producer 响应补 links。

    只使用 basis=param 且非 lifecycle_pair 的边；links 仅作为内部证据
    （部分网关/文档工具会丢弃 links），不用于对外契约承诺。
    """
    openapi = registry.get("openapi")
    if not isinstance(openapi, dict) or not openapi.get("paths"):
        return 0
    paths = openapi["paths"]
    op_index: dict[tuple[str, str], str] = {}
    for path, methods in paths.items():
        for method, op in (methods or {}).items():
            if isinstance(op, dict) and op.get("operationId"):
                op_index[(method.upper(), path)] = op["operationId"]

    rf = registry.get("response_format") or {}
    data_field = rf.get("data_field") or ""
    added = 0
    per_op: dict[str, int] = {}
    for c in chains:
        if c.get("basis") != "param" or c.get("lifecycle_pair"):
            continue
        steps = c.get("steps", [])
        if len(steps) != 2:
            continue
        p, q = steps
        p_op = op_index.get((p.get("method", "").upper(), p.get("full_path", "")))
        q_op = op_index.get((q.get("method", "").upper(), q.get("full_path", "")))
        if not p_op or not q_op or per_op.get(p_op, 0) >= 2:
            continue
        field = c.get("param_field") or ""
        param = c.get("param") or ""
        if not field or not param:
            continue
        link_name = re.sub(r"[^A-Za-z0-9_]", "_", f"to_{q_op}")[:64]
        link: dict[str, Any] = {
            "operationId": q_op,
            "description": c.get("evidence", ""),
        }
        if data_field:
            link["parameters"] = {param: f"$response.body#/{data_field}/{_strip_wrapper(field)}"}
        resp = paths.get(p.get("full_path", ""), {}).get(p.get("method", "").lower(), {}).get("responses", {})
        ok = resp.get("200")
        if isinstance(ok, dict):
            ok.setdefault("links", {})[link_name] = link
            per_op[p_op] = per_op.get(p_op, 0) + 1
            added += 1
    if added:
        registry["openapi_links_count"] = added
    return added


# ── 业务场景自然语言描述生成 ──────────────────────────

def _generate_business_flow_narrative(chain: dict) -> str:
    """为一条业务链路生成自然语言的业务场景描述。

    输入: chain = {steps: [iface, ...], domain, cross_domain, semantic, tables}
    输出: 3-5 句中文描述，解释这条链路代表的典型用户操作序列。

    通用策略（无 mall/RuoYi 硬编码）:
      1. 提取每个步骤的 {动词, 业务实体, HTTP 方法, DB 操作}
      2. 动词 → 用户动作描述词典翻译（中英文动词 → 中文用户视角描述）
      3. 按业务阶段分组（查询→创建→更新→支付→执行→完成→撤销→删除）
      4. 跨域链路额外标注"跨域"说明
    """
    import re as _re

    steps = chain["steps"]
    cross = chain.get("cross_domain", False)

    # ── 词典: 动词 → 用户动作中文描述 ──
    VERB_USER_ACTION = {
        # 查询/浏览 (stage 0)
        "list": "列表查看", "simplelist": "列表查看", "listall": "列表查看",
        "selectlist": "下拉选择列表", "page": "分页列表查看",
        "detail": "详情查看", "show": "详情查看", "get": "获取详情",
        "query": "条件查询", "search": "搜索", "find": "查找",
        "withattr": "带属性列表查看", "listtree": "树形结构查看",
        "promotion": "查看推广活动", "quantity": "查看数量", "info": "查看信息",
        # 创建/加入/提交 (stage 1)
        "create": "新建", "add": "新增/加入", "submit": "提交",
        "save": "保存", "join": "加入", "register": "注册",
        "generate": "生成", "build": "构建",
        "confirmorder": "确认订单", "confirmsession": "确认交易会话",
        "confirmcartorder": "确认购物车下单",
        # 更新/设置 (stage 2)
        "update": "更新", "set": "设置", "bind": "绑定", "link": "关联",
        "config": "配置", "apply": "应用", "confirm": "确认", "verify": "验证",
        "verifystatus": "状态验证", "check": "检查", "reset": "重置",
        "alloc": "分配", "change": "变更",
        "updatehidden": "设置隐藏状态", "updatestatus": "更新状态",
        "updaterecommendstatus": "更新推荐状态", "updatepublishstatus": "更新发布状态",
        "updatenavstatus": "更新导航状态", "updateshowstatus": "更新显示状态",
        "updatefactorystatus": "更新厂家状态", "updatequantity": "更新数量",
        "updateattr": "更新属性", "updateinfo": "更新信息", "updateverify": "更新验证状态",
        # 支付 (stage 3)
        "pay": "发起支付", "paycallback": "接收支付回调", "paysuccess": "支付成功处理",
        "payfail": "支付失败处理", "checkpay": "查询支付状态", "checkstatus": "查询状态",
        # 执行/发货 (stage 4)
        "execute": "执行", "ship": "发货", "deliver": "发货",
        "delivery": "物流配送", "deliverylist": "查看物流列表",
        "process": "处理", "handle": "处理", "send": "发送", "dispatch": "调度",
        # 完成/结束 (stage 5)
        "complete": "完成", "finish": "完成", "close": "关闭/结束",
        "settle": "结算", "receive": "确认收货",
        "confirmreceive": "确认收货", "confirmreceiving": "确认收货中",
        # 撤销/退款 (stage 6)
        "cancel": "取消", "cancelorder": "取消订单", "canceluserorder": "用户取消订单",
        "canceltimeoutorder": "超时自动取消订单",
        "refund": "退款", "reverse": "冲正", "abort": "中止", "rollback": "回滚",
        # 删除 (stage 7)
        "delete": "删除", "remove": "移除", "clear": "清空",
        "deletebatch": "批量删除", "deletecategory": "删除分类", "deletecoupon": "删除优惠券",
        # 认证
        "login": "登录", "logout": "登出", "auth": "鉴权", "token": "获取令牌",
        "refresh": "刷新令牌", "password": "修改密码", "forgot": "找回密码",
        # 其他
        "export": "导出", "download": "下载", "upload": "上传", "import": "导入",
        "callback": "接收回调",
    }

    def _extract_business_entity(path: str) -> str:
        """从路径提取业务实体名。"""
        parts = [p for p in path.split("/") if p and not p.startswith("{")]
        if not parts:
            return "资源"
        # 取第一个业务段
        entity = _re.sub(r"\d+$", "", parts[0])
        # 去掉常见动词后缀
        verb_suffixes = ("list", "detail", "add", "update", "delete", "create",
                        "search", "page", "simplelist", "export", "download", "upload",
                        "status", "recommendstatus", "factorystatus", "showstatus")
        for v in verb_suffixes:
            if entity.endswith(v) and len(entity) > len(v) + 2:
                entity = entity[: -len(v)]
                break
        return entity or "资源"

    def _extract_verb(path: str) -> str:
        """从路径提取关键动词。"""
        VERBS_ALL = set(VERB_USER_ACTION.keys())
        parts = [p for p in path.split("/") if p]
        for p in parts:
            pc = _re.sub(r"\{[^}]+\}", "", p).lower()
            pc = _re.sub(r"\d+$", "", pc)
            if pc in VERBS_ALL:
                return pc
            for v in VERBS_ALL:
                if len(v) >= 4 and v in pc:
                    return v
        if parts:
            last = _re.sub(r"\{[^}]+\}", "", parts[-1]).lower()
            last = _re.sub(r"\d+$", "", last)
            return last
        return "操作"

    def _extract_stage(verb: str, method: str) -> int:
        """动词 → 业务阶段编号。"""
        VERBS_QUERY = {"list", "detail", "show", "get", "query", "search", "find", "simplelist", "listall", "selectlist", "page", "promotion", "quantity", "info", "withattr"}
        VERBS_CREATE = {"create", "add", "submit", "save", "join", "register", "generate", "build", "confirmorder", "confirmsession", "confirmcartorder"}
        VERBS_UPDATE = {"update", "set", "bind", "link", "config", "apply", "confirm", "verify", "verifystatus", "check", "reset", "change"}
        VERBS_PAY = {"pay", "paycallback", "paysuccess", "payfail", "checkpay", "checkstatus"}
        VERBS_EXEC = {"execute", "ship", "deliver", "delivery", "process", "handle", "send", "dispatch", "deliverylist"}
        VERBS_FINISH = {"complete", "finish", "close", "settle", "receive", "confirmreceive", "confirmreceiving"}
        VERBS_CANCEL = {"cancel", "refund", "reverse", "abort", "rollback", "cancelorder", "canceluserorder", "canceltimeoutorder"}
        VERBS_DELETE = {"delete", "remove", "clear", "deletebatch"}

        v = verb.lower()
        if v in VERBS_QUERY: return 0
        if v in VERBS_CREATE: return 1
        if v in VERBS_UPDATE: return 2
        if v in VERBS_PAY: return 3
        if v in VERBS_EXEC: return 4
        if v in VERBS_FINISH: return 5
        if v in VERBS_CANCEL: return 6
        if v in VERBS_DELETE: return 7
        if method == "GET": return 0
        if method == "POST": return 1
        if method in ("PUT", "PATCH"): return 2
        return 4

    # ── 构建链路的阶段序列 ──
    stage_labels = {
        0: "查询阶段", 1: "创建阶段", 2: "更新阶段",
        3: "支付阶段", 4: "执行/发货阶段", 5: "完成阶段",
        6: "撤销/取消阶段", 7: "删除阶段",
    }

    phases: list[tuple[int, list[str]]] = []
    for step in steps:
        path = step.get("full_path", step.get("path", ""))
        method = step.get("method", "GET")
        verb = _extract_verb(path)
        stage = _extract_stage(verb, method)
        action_desc = VERB_USER_ACTION.get(verb, f"{verb}({method})")
        entity = _extract_business_entity(path)
        phrase = f"{action_desc}{entity}"

        # 合并同阶段连续步骤
        if phases and phases[-1][0] == stage:
            phases[-1][1].append(phrase)
        else:
            phases.append((stage, [phrase]))

    # ── 组装描述 ──
    parts: list[str] = []

    # 开头: 链路类型
    first_entity = _extract_business_entity(steps[0].get("full_path", ""))
    last_entity = _extract_business_entity(steps[-1].get("full_path", ""))

    if cross:
        d_from = _detect_business_domain(steps[0].get("controller", ""), steps[0].get("full_path", ""))
        d_to = _detect_business_domain(steps[-1].get("controller", ""), steps[-1].get("full_path", ""))
        if d_from and d_to:
            parts.append(f"🔗 **跨域业务链路**：从 `{d_from}` 流转到 `{d_to}`")
        else:
            parts.append(
                f"🔗 **跨域业务链路**：从 `{first_entity}` 域流转到 `{last_entity}` 域"
            )
    else:
        if len(phases) >= 3:
            parts.append(
                f"📦 **完整业务流程**：围绕 `{first_entity}` 的端到端操作序列"
            )
        elif len(steps) >= 3:
            parts.append(
                f"📦 **业务操作序列**：`{first_entity}` 的多步连续操作"
            )
        else:
            parts.append(
                f"📦 **业务操作对**：`{first_entity}` 的两步关联操作"
            )

    # 主体: 阶段串联的自然语言
    phase_narrations = []
    for stage, actions in phases:
        stage_label = stage_labels.get(stage, f"阶段{stage}")
        if len(actions) == 1:
            phase_narrations.append(f"{actions[0]}")
        else:
            phase_narrations.append(" + ".join(actions))

    if len(phase_narrations) >= 2:
        # 用 → 串联主要阶段（避免太长）
        primary_chain = " → ".join(phase_narrations[:6])
        if len(phase_narrations) > 6:
            primary_chain += f" → ... ({len(phase_narrations) - 6} more)"
        parts.append(f"**业务序列**：{primary_chain}")
    elif phase_narrations:
        parts.append(f"**业务操作**：{phase_narrations[0]}")

    # 技术特征
    method_dist: dict[str, int] = {}
    for s in steps:
        m = s.get("method", "?")
        method_dist[m] = method_dist.get(m, 0) + 1
    method_str = ", ".join(f"{m}×{c}" for m, c in sorted(method_dist.items()))

    db_ops_dist: dict[str, int] = {}
    has_db = False
    for s in steps:
        for t in s.get("db", {}).get("tables_touched", []):
            op = t.get("operation", "?")
            db_ops_dist[op] = db_ops_dist.get(op, 0) + 1
            has_db = True
    db_str = ", ".join(f"{op}×{c}" for op, c in sorted(db_ops_dist.items()))

    parts.append(f"⚙️ HTTP [{method_str}]  " + (f"DB [{db_str}]" if db_str else "(无 DB 操作)"))

    # 证据说明
    if chain.get("tables"):
        tbls = ", ".join(f"`{t}`" for t in chain["tables"])
        parts.append(f"🧩 串联依据：接口共享 DB 表 {tbls}")
    elif chain.get("basis") == "param":
        parts.append("🔗 串联依据：字段级参数依赖（前序接口产出字段 → 后继接口入参）")
    elif chain.get("semantic"):
        parts.append("🎯 串联依据：动词语义阶段递增（不依赖 DB 追踪）")
    else:
        parts.append(f"🧩 串联依据：同域主实体表写→读因果（共享表 DB 事件）")

    # 合并成引用块
    narrative_md = "\n".join(f"> {p}" for p in parts) + "\n"
    return narrative_md


def _generate_business_flows(registry: dict,
                             chains: list[dict] | None = None) -> tuple[str, str]:
    """生成**服务内业务流程链路图** (替换原来单接口调用链的 api_flows)。

    与原 _generate_mermaid_flows 的区别:
      - 原图: 每个接口画 Controller→Service→Mapper→DB 内部调用链
      - 新图: 跨接口按业务语义串联成"商品查询→加购物车→下单→支付→发货"流程

    返回: (纯 Mermaid 文本 .mmd, 带 Mermaid 代码块的 Markdown 文本 .md)
    """
    from collections import defaultdict

    ifaces = registry.get("interfaces", [])
    if chains is None:
        chains = _build_business_flow_chains(
            ifaces,
            registry.get("param_flows", []),
            flow_edges=registry.get("frontend_flow_edges", []),
            feedback=registry.get("_feedback"),
        )

    # ── 生成 .mmd (整体 Mermaid) ────────────────
    mmd_lines: list[str] = [
        "%% 服务内业务流程链路图",
        "%% 按业务域分组，展示跨接口的业务调用顺序",
        "flowchart TD",
        "",
        "classDef domain fill:#e3f2fd,stroke:#1565c0,stroke-width:2px",
        "classDef cross   fill:#fff9c4,stroke:#f9a825,stroke-width:2px,stroke-dasharray:5 3",
        "classDef step    fill:#e8f5e9,stroke:#2e7d32,stroke-width:1px",
        "classDef insert  fill:#ffcdd2,stroke:#c62828,stroke-width:2px",
        "classDef update  fill:#fff3e0,stroke:#ef6c00,stroke-width:2px",
        "classDef delete  fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px",
        "classDef read    fill:#e1f5fe,stroke:#0277bd,stroke-width:1px",
        "",
    ]

    node_counter = [0]
    node_ids: dict[str, str] = {}
    declared_ids: set[str] = set()
    emitted_edges: set[tuple[str, str]] = set()

    def _get_node_id(iface_id: str) -> str:
        if iface_id not in node_ids:
            node_counter[0] += 1
            node_ids[iface_id] = f"API{node_counter[0]}"
        return node_ids[iface_id]

    # 按 domain 分组 subgraph
    by_domain = defaultdict(list)
    for c in chains:
        by_domain[c["domain"]].append(c)

    for domain, domain_chains in by_domain.items():
        safe_dom = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff]", "_", domain)[:20]
        mmd_lines.append(f'subgraph SG_{safe_dom}["{domain}"]')

        for ci, chain in enumerate(domain_chains):
            step_ids = []
            for step in chain["steps"]:
                sid = _get_node_id(step["id"])
                method = step.get("method", "?")
                fp = step.get("full_path", step.get("path", "?"))
                ctrl = step.get("controller", "?")
                label = f"{method} {fp}<br/>{ctrl}"
                step_ids.append(sid)

                if sid in declared_ids:
                    continue  # 同一接口只声明一次，避免重复节点/样式互相覆盖
                declared_ids.add(sid)
                mmd_lines.append(f'{sid}["{_mmd_escape(label)}"]')
                mmd_lines.append(f"class {sid} {_flow_style(step)}")

            # 串联 step_ids（全局去重，避免同一对边重复出现）
            for i in range(len(step_ids) - 1):
                pair = (step_ids[i], step_ids[i + 1])
                if pair in emitted_edges:
                    continue
                emitted_edges.add(pair)
                if chain.get("basis") == "frontend":
                    mmd_lines.append(f"{pair[0]} -.->|前端顺序| {pair[1]}")
                elif chain.get("basis") == "param":
                    mmd_lines.append(f"{pair[0]} -.->|字段依赖| {pair[1]}")
                elif chain.get("basis") == "semantic_entity":
                    mmd_lines.append(f"{pair[0]} -.->|实体传播| {pair[1]}")
                elif chain.get("semantic"):
                    mmd_lines.append(f"{pair[0]} -.->|语义推断| {pair[1]}")
                elif chain.get("cross_domain"):
                    mmd_lines.append(f"{pair[0]} -.->|跨表/跨域| {pair[1]}")
                else:
                    mmd_lines.append(f"{pair[0]} --> {pair[1]}")

        mmd_lines.append("end")
        mmd_lines.append("")

    mmd_text = "\n".join(mmd_lines)

    # ── 生成 .md (结构化文档 + 每个链路独立 Mermaid 代码块) ──
    md_lines: list[str] = []
    proj = registry.get("project", {})
    md_lines.append("# 服务内业务流程链路图\n")
    md_lines.append(f"- **项目**: `{proj.get('path', '?')}`")
    md_lines.append(f"- **DB**: {proj.get('db_type', '?')} / `{proj.get('db_name', '?')}`")
    md_lines.append(f"- **接口总数**: {len(ifaces)}")
    md_lines.append(f"- **识别到候选流程链路**: {len(chains)} 条\n")
    basis_counts: dict[str, int] = defaultdict(int)
    for c in chains:
        basis_counts[c.get("basis") or "table"] += 1
    basis_label = {"table": "表因果", "param": "字段级", "frontend": "前端顺序",
                   "semantic_entity": "实体传播", "semantic_verb": "语义推断"}
    md_lines.append("- **证据分布**: " + " / ".join(
        f"{basis_label.get(k, k)} {v}" for k, v in sorted(basis_counts.items())) + "\n")
    md_lines.append("> ⚠️ **准确性说明**: 下列链路由静态分析推断（同域/跨域表的写→读因果、"
                    "前端 then/条件分支顺序、同实体字段级参数依赖），"
                    "是“待人工确认的候选流程”，不等同于已确认的业务流程；"
                    "只读→只读（如 list→export）不会被连成链路。\n")

    md_lines.append("## 图例\n")
    md_lines.append("| 颜色 | 含义 |")
    md_lines.append("|------|------|")
    md_lines.append("| 🔴 红色 | 主实体表 INSERT（创建） |")
    md_lines.append("| 🟠 橙色 | 主实体表 UPDATE（更新） |")
    md_lines.append("| 🟣 紫色 | 主实体表 DELETE（删除） |")
    md_lines.append("| 🔵 蓝色 | READ（查询） |")
    md_lines.append("| ⚪ 绿色 | 无 DB 追踪的中间步骤 |")
    md_lines.append("| 虚线箭头 | 跨域写→读 / 字段级参数依赖 / 语义推断（低置信） |")
    md_lines.append("")
    md_lines.append("> **串联依据**: 同一主实体表的写事件 → 读/改/删（INSERT/UPDATE/DELETE → READ/UPDATE/DELETE）；"
                    "无共享表因果时，补充同域字段级参数依赖（前序产出字段 → 后继资源标识入参），"
                    "不再使用 HTTP 方法排序推断。")
    md_lines.append("")

    if not chains:
        md_lines.append("⚠️ 未识别到足够的业务流程链路（可能接口过少或 DB 追踪率低）\n")
        md_text = "\n".join(md_lines)
        return mmd_text, md_text

    # 先放整体图
    md_lines.append("## 全局视图\n")
    md_lines.append("```mermaid")
    md_lines.append(mmd_text)
    md_lines.append("```\n")

    # 按域分组详细链路
    md_lines.append("## 业务域详细流程\n")
    domain_groups: dict[str, list[dict]] = defaultdict(list)
    for c in chains:
        domain_groups[c["domain"]].append(c)

    for domain, d_chains in sorted(domain_groups.items()):
        md_lines.append(f"### {domain}\n")
        md_lines.append(f"共 {len(d_chains)} 条流程链路\n")

        for ci, chain in enumerate(d_chains, 1):
            cross_tag = " 🔗 *跨域*" if chain.get("cross_domain") else ""
            if chain.get("basis") == "frontend":
                semantic_tag = " 🖥️ *前端顺序*"
            elif chain.get("basis") == "semantic_entity":
                semantic_tag = " 🧬 *实体传播*"
            elif chain.get("semantic"):
                semantic_tag = " 🎯 *语义推断*"
            elif chain.get("lifecycle_pair"):
                semantic_tag = " ♻️ *生命周期对*"
            else:
                semantic_tag = ""
            conf = chain.get("confidence", "medium")
            conf_label = {"high": "高", "medium": "中", "low": "低"}.get(conf, conf)
            md_lines.append(f"#### 流程 {ci}: {chain['name']}{cross_tag}{semantic_tag}\n")
            if chain.get("evidence"):
                md_lines.append(f"> 置信度: **{conf_label}**；依据: {chain['evidence']}\n")
            if chain.get("exec_verified"):
                md_lines.append("> ✅ 已通过执行反馈验证（Wilson 下界 ≥ 0.6，attempts ≥ 5）\n")

            # 步骤表
            md_lines.append("| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |")
            md_lines.append("|------|------|------|------------|---------|----|")
            for si, step in enumerate(chain["steps"], 1):
                method = step.get("method", "?")
                fp = step.get("full_path", step.get("path", "?"))
                ctrl = step.get("controller", "?")
                db_ops = step.get("db", {}).get("tables_touched", [])
                ops_str = ", ".join(sorted({t.get("operation", "?") for t in db_ops}))
                tbls_str = ", ".join(sorted({t.get("table", "?") for t in db_ops}))
                md_lines.append(f"| {si} | `{method}` | `{fp}` | {ctrl} | {ops_str} | `{tbls_str}` |")
            md_lines.append("")

            # 业务场景描述（自然语言）
            md_lines.append(_generate_business_flow_narrative(chain))

            # 每条链路的独立 Mermaid 图
            md_lines.append("```mermaid")
            md_lines.append("flowchart LR")
            local_counter = [0]
            for si, step in enumerate(chain["steps"]):
                local_counter[0] += 1
                nid = f"Step{local_counter[0]}"
                method = step.get("method", "?")
                fp = step.get("full_path", step.get("path", "?"))
                label = f"{method} {fp}"
                md_lines.append(f'{nid}["{_mmd_escape(label)}"]')
                md_lines.append(f"class {nid} {_flow_style(step)}")
                if si > 0:
                    prev_nid = f"Step{local_counter[0]-1}"
                    if chain.get("basis") == "frontend":
                        md_lines.append(f"{prev_nid} -.->|前端顺序| {nid}")
                    elif chain.get("basis") == "param":
                        md_lines.append(f"{prev_nid} -.->|字段依赖| {nid}")
                    elif chain.get("basis") == "semantic_entity":
                        md_lines.append(f"{prev_nid} -.->|实体传播| {nid}")
                    elif chain.get("semantic"):
                        md_lines.append(f"{prev_nid} -.->|语义推断| {nid}")
                    elif chain.get("cross_domain"):
                        md_lines.append(f"{prev_nid} -.->|跨域| {nid}")
                    else:
                        md_lines.append(f"{prev_nid} --> {nid}")

            # 注入样式
            md_lines.append("")
            md_lines.append("classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px")
            md_lines.append("classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px")
            md_lines.append("classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px")
            md_lines.append("classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px")
            md_lines.append("```\n")

            # 共享表证据 / 语义推断 / 字段依赖说明
            if chain.get("basis") == "frontend":
                md_lines.append("> 🖥️ **推断依据**: 前端真实调用顺序（then 链 / 条件分支 / await 序列），"
                                "已映射到后端 api_id")
                if chain.get("frontend_support"):
                    for ev in chain["frontend_support"][:5]:
                        md_lines.append(f"> - {ev}")
                if chain.get("conflict"):
                    md_lines.append("> ⚠️ 与表因果方向相反，请优先信任表因果或探针验证")
                md_lines.append("")
            elif chain.get("basis") == "semantic_entity":
                md_lines.append("> 🧬 **推断依据**: 实体字段传播（前序接口产出的资源 ID → 后继接口请求体字段）；"
                                "语义推断，低置信，需人工或探针确认")
                if chain.get("tables"):
                    tbls = ", ".join(f"`{t}`" for t in chain["tables"])
                    md_lines.append(f"> 同时也共享表 {tbls}")
                if chain.get("conflict"):
                    md_lines.append("> ⚠️ 与既有表因果链路方向相反，请优先信任表因果")
                elif chain.get("support") == "shared_table":
                    md_lines.append("> ✅ 同时存在共享表证据，可作为升权依据")
                md_lines.append("")
            elif chain.get("semantic"):
                md_lines.append("> 🎯 **推断依据**: 路径动词语义匹配 (非 DB 追踪，基于典型业务流程模式；低置信，需人工确认)")
                if chain.get("tables"):
                    tbls = ", ".join(f"`{t}`" for t in chain["tables"])
                    md_lines.append(f"> 同时也共享表 {tbls}")
                if chain.get("conflict"):
                    md_lines.append("> ⚠️ 与既有表因果链路方向相反，请优先信任表因果")
                elif chain.get("support") == "shared_table":
                    md_lines.append("> ✅ 同时存在共享表证据，可作为升权依据")
                md_lines.append("")
            elif chain.get("basis") == "param":
                md_lines.append("> 🔗 **推断依据**: 字段级参数依赖（同实体 producer 产出字段 → consumer 入参），"
                                "与 analyzer ODG 的 param_match 使用同一套匹配规则")
                if chain.get("lifecycle_pair"):
                    md_lines.append("> ♻️ 该边属于「同一记录改/建完再删除」的生命周期对，"
                                    "不是典型业务先后，已降为低置信")
                md_lines.append("")
            elif chain.get("tables"):
                tbls = ", ".join(f"`{t}`" for t in chain["tables"])
                md_lines.append(f"> 🧩 推断依据: 接口共享表 {tbls}\n")

    md_text = "\n".join(md_lines)
    return mmd_text, md_text


def _generate_mermaid_flows(registry: dict) -> tuple[str, str]:
    """（保留旧版 — 单接口 Controller→Service→Mapper→DB 内部调用链）

    主要用于当新项目也需要看单个接口内部调用链时，Step 8 已切换到 _generate_business_flows。
    此函数重命名为 _generate_single_interface_flows 更准确，但为了兼容保留原名。

    返回: (纯 Mermaid 文本 .mmd, 带 Mermaid 代码块的 Markdown 文本 .md)
    """
    from collections import defaultdict

    ifaces = registry.get("interfaces", [])
    # 按 Controller 分组
    by_ctrl: dict[str, list[dict]] = defaultdict(list)
    for i in ifaces:
        by_ctrl[i.get("controller", "Unknown")].append(i)

    mmd_global_style = [
        "%% Mermaid API Flow Diagram",
        "%% 左侧为 HTTP 请求，右侧为 DB 表",
        "flowchart LR",
        "",
        "%% === 全局样式定义 ===",
        "classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px",
        "classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px",
        "classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px",
        "classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px",
        "classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px",
        "classDef static fill:#fafafa,stroke:#9e9e9e,color:#424242,stroke-width:1px,stroke-dasharray:5 5",
        "%% ---",
    ]

    mmd_parts: list[str] = [f"flowchart LR", ""]
    md_parts: list[str] = []
    idx = 0

    # Markdown 文档头
    proj = registry.get("project", {})
    md_parts.append(f"# API 调用流程图\n")
    md_parts.append(f"- **项目**: {proj.get('path', '?')}")
    md_parts.append(f"- **DB**: {proj.get('db_type', '?')} / `{proj.get('db_name', '?')}`")
    md_parts.append(f"- **接口总数**: {len(ifaces)}")
    md_parts.append(f"- **Controller 数**: {len(by_ctrl)}")
    md_parts.append(f"- **表数**: {len(registry.get('tables', []))}\n")

    # 图例
    md_parts.append("## 图例\n")
    md_parts.append("| 节点类型 | 颜色 | 含义 |")
    md_parts.append("|---------|------|------|")
    md_parts.append("| HTTP | 🔵 蓝色 | 接口入口（方法 + 路径） |")
    md_parts.append("| Controller | 🟠 橙色 | Spring MVC Controller |")
    md_parts.append("| Service | 🟢 绿色 | 业务服务层 |")
    md_parts.append("| Mapper | 🩷 粉色 | MyBatis / JPA 数据访问层 |")
    md_parts.append("| DB 表 | 🟣 紫色圆柱 | 数据库表 + 操作类型 |")
    md_parts.append("| 虚线箭头 | — - — | 静态分析推断（可信度低） |")
    md_parts.append("| 粗等号箭头 | ═══ | 从入参 Entity 推断 |")
    md_parts.append("| 灰色虚线 | — - — | 无 DB 操作（静态方法/第三方 API） |")
    md_parts.append("")

    for ctrl_name in sorted(by_ctrl.keys()):
        ctrl_ifaces = by_ctrl[ctrl_name]
        # Mermaid 不允许子图有空格和特殊字符
        safe_ctrl = re.sub(r"[^A-Za-z0-9_]", "_", ctrl_name)

        # .mmd 版本：一个大 flowchart，每个接口一个 subgraph
        mmd_parts.append(f"subgraph SG_{safe_ctrl}[\"{ctrl_name}  ({len(ctrl_ifaces)} 个接口)\"]")
        sub_idx = idx
        for iface in ctrl_ifaces:
            flow_lines, styles, sub_idx = _interface_to_mermaid(iface, sub_idx)
            mmd_parts.append(flow_lines)
        mmd_parts.append("end")
        mmd_parts.append("")
        idx = sub_idx

        # .md 版本：每个接口独立的 Mermaid 代码块（渲染清晰）
        md_parts.append(f"## {ctrl_name}\n")
        for iface in ctrl_ifaces:
            method = iface.get("method", "")
            path = iface.get("full_path", iface.get("path", ""))
            desc = iface.get("description", "")
            auth = iface.get("auth_required", True)
            db_ops = iface.get("db", {}).get("tables_touched", [])
            safe_title = f"{method}_{path.replace('/', '_')}"

            md_parts.append(f"### {method} `{path}`")
            if desc:
                md_parts.append(f"> {desc}  ")
            md_parts.append(f"- **Controller**: `{ctrl_name}`")
            md_parts.append(f"- **鉴权**: {'✅ 需要' if auth else '❌ 无需'}")
            if db_ops:
                md_parts.append(f"- **DB 操作**: {len(db_ops)} 个表")
                for op in db_ops:
                    via = op.get("via", "?")
                    evidence = op.get("evidence", "")
                    via_label = {"controller_service_trace": "AST 追踪",
                                 "xml_mapper": "XML 映射",
                                 "controller_param_trace": "入参推断",
                                 "path_inference": "URL 推断"}.get(via, via)
                    md_parts.append(f"  - `{op['table']}` **[{op['operation']}]** ({via_label})")
                    if evidence:
                        md_parts.append(f"    - `{evidence}`")
            else:
                md_parts.append("- **DB 操作**: 无（静态方法 / 第三方 API / 文件上传下载）")

            md_parts.append(f"")
            md_parts.append(f"```mermaid")
            md_parts.append(f"flowchart LR")
            flow_lines, styles, idx = _interface_to_mermaid(iface, idx)
            md_parts.append(flow_lines)
            md_parts.extend(styles)
            md_parts.append(f"```")
            md_parts.append(f"")

    # .mmd 文件末尾加全局样式
    mmd_final = "\n".join(mmd_global_style) + "\n" + "\n".join(mmd_parts) + "\n"

    return mmd_final, "\n".join(md_parts)


# ── Step 9: 接口间调用依赖图（跨服务 Feign HTTP） ─────────

def _generate_inter_service_flows(registry: dict) -> tuple[str, str]:
    """生成接口间调用依赖图（微服务架构下 Controller → FeignClient → 远程服务）。

    返回: (纯 Mermaid .mmd, 带代码块的 Markdown .md)
    """
    from collections import defaultdict

    ifaces = registry.get("interfaces", [])
    proj = registry.get("project", {})

    # ── 统计 ──
    all_remote_calls = []
    for i in ifaces:
        for rc in i.get("remote_calls", []):
            all_remote_calls.append((i, rc))

    if not all_remote_calls:
        return "flowchart LR\n    %% 无跨服务 Feign 调用\n", (
            f"# 接口间调用依赖图\n\n"
            f"- **项目**: {proj.get('path', '?')}\n"
            f"\n"
            f"> 本项目未发现 Spring Cloud OpenFeign / RestTemplate 跨服务调用。\n"
            f"  所有接口均为单体模式（Controller → Service → Mapper → DB）。\n"
        )

    # 按远程服务分组
    by_target: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    for iface, rc in all_remote_calls:
        target = rc.get("target_service", "unknown")
        by_target[target].append((iface, rc))

    # 全局统计
    total_calls = len(all_remote_calls)
    unique_callers = {f"{i['controller']}:{i['method']} {i['full_path']}" for i, _ in all_remote_calls}
    unique_feigns = {rc.get("feign_client", "") for _, rc in all_remote_calls}
    unique_targets = set(by_target.keys())

    # ── .mmd 文件：一个大 flowchart ──
    mmd_parts = [
        "%% Mermaid 接口间调用依赖图（跨服务 Feign HTTP）",
        f"%% 项目: {proj.get('path', '?')}",
        f"%% 统计: {len(unique_callers)} 调用方 → {len(unique_feigns)} FeignClient → {len(unique_targets)} 远程服务",
        "flowchart LR",
        "",
        "%% === 全局样式 ===",
        "classDef caller fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px",
        "classDef feign fill:#fff8e1,stroke:#ff8f00,color:#e65100,stroke-width:2px,stroke-dasharray:5 3",
        "classDef remote fill:#ffebee,stroke:#c62828,color:#b71c1c,stroke-width:2px",
        "classDef remote_feign fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px",
        "",
    ]

    # 节点编号
    node_idx = 0

    # 先画本地调用方 subgraph
    mmd_parts.append("subgraph Local[\"调用方 (当前项目)\"]")
    local_ctrl_ids: dict[str, str] = {}
    local_feign_ids: dict[str, str] = {}

    for iface, rc in all_remote_calls:
        caller_key = f"{iface['controller']}.{iface['method']} {iface['full_path']}"
        feign_key = rc.get("feign_client", "?")

        # Controller 节点（只画一次）
        if caller_key not in local_ctrl_ids:
            cid = f"LC{node_idx}"; node_idx += 1
            local_ctrl_ids[caller_key] = cid
            mmd_parts.append(f'{cid}["{_mmd_escape(iface["controller"])}<br/>{iface["method"]} {iface["full_path"]}"]')
            mmd_parts.append(f"class {cid} caller")

        # FeignClient 节点（只画一次）
        if feign_key not in local_feign_ids:
            fid = f"LF{node_idx}"; node_idx += 1
            local_feign_ids[feign_key] = fid
            mmd_parts.append(f'{fid}["{_mmd_escape(feign_key)}"]')
            mmd_parts.append(f"class {fid} feign")

        # 连线
        cid = local_ctrl_ids[caller_key]
        fid = local_feign_ids[feign_key]
        mmd_parts.append(f"{cid} -.->|Feign| {fid}")

    mmd_parts.append("end")
    mmd_parts.append("")

    # 画远程服务 subgraphs
    remote_feign_to_http: dict[str, str] = {}  # feign_client → remote_http_id

    for target, calls in by_target.items():
        safe_target = re.sub(r"[^A-Za-z0-9_]", "_", str(target))
        mmd_parts.append(f'subgraph RS_{safe_target}["远程服务: {target}"]')
        for iface, rc in calls:
            feign_key = rc.get("feign_client", "?")
            remote_p = rc.get("remote_path", "?")
            remote_m = rc.get("http_method", "GET")

            rid = f"R{node_idx}"; node_idx += 1
            remote_label = f"{remote_m} {remote_p}"
            mmd_parts.append(f'{rid}>|"{_mmd_escape(remote_label)}"|')
            mmd_parts.append(f"class {rid} remote")

            # 本地 FeignClient → 远程 HTTP
            if feign_key in local_feign_ids:
                mmd_parts.append(f"{local_feign_ids[feign_key]} -.->|HTTP| {rid}")
        mmd_parts.append("end")
        mmd_parts.append("")

    mmd_final = "\n".join(mmd_parts) + "\n"

    # ── .md 文件：每个远程服务独立代码块 + 汇总表 ──
    md_parts: list[str] = [
        "# 接口间调用依赖图（跨服务）\n",
        f"- **项目**: {proj.get('path', '?')}",
        f"- **接口总数**: {len(ifaces)}",
        f"- **发现跨服务调用**: {total_calls} 条",
        f"- **涉及调用方 Controller**: {len(unique_callers)}",
        f"- **涉及 FeignClient**: {len(unique_feigns)}",
        f"- **目标远程服务**: {len(unique_targets)}",
        "",
        "## 汇总表\n",
        "| 调用方 Controller | FeignClient | 远程 HTTP | 目标服务 |",
        "|-------------------|------------|----------|---------|",
    ]
    for iface, rc in all_remote_calls:
        md_parts.append(
            f"| `{iface['controller']}<br/>{iface['method']} {iface['full_path']}`"
            f" | `{rc.get('feign_client', '?')}.{rc.get('feign_method', '?')}`"
            f" | `{rc.get('http_method', 'GET')} {rc.get('remote_path', '?')}`"
            f" | `{rc.get('target_service', '?')}` |"
        )
    md_parts.append("")

    md_parts.append("## 图例\n")
    md_parts.append("| 颜色 | 节点 | 含义 |")
    md_parts.append("|------|------|------|")
    md_parts.append("| 🔵 蓝色 | 调用方 Controller | 当前项目的 Spring MVC 接口 |")
    md_parts.append("| 🟠 橙色虚线 | FeignClient | Spring Cloud OpenFeign 客户端接口 |")
    md_parts.append("| 🔴 红色 | 远程 HTTP 接口 | 目标微服务暴露的 REST API |")
    md_parts.append("| — - — | 虚线箭头 | Feign/HTTP 跨服务调用 |")
    md_parts.append("")

    # 每个远程服务一个独立 Mermaid 代码块
    md_parts.append("## 按远程服务分组的调用图\n")

    for target, calls in sorted(by_target.items()):
        safe_target = re.sub(r"[^A-Za-z0-9_]", "_", str(target))
        md_parts.append(f"### {target}\n")
        md_parts.append(f"共 **{len(calls)}** 条调用关系\n")

        md_parts.append("```mermaid")
        md_parts.append("flowchart LR")
        md_parts.append("classDef caller fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px")
        md_parts.append("classDef feign fill:#fff8e1,stroke:#ff8f00,color:#e65100,stroke-width:2px,stroke-dasharray:5 3")
        md_parts.append("classDef remote fill:#ffebee,stroke:#c62828,color:#b71c1c,stroke-width:2px")
        md_parts.append("")

        sub_idx = 0
        sub_local_ctrl: dict[str, str] = {}
        sub_local_feign: dict[str, str] = {}

        for iface, rc in calls:
            ckey = f"{iface['controller']}.{iface['method']} {iface['full_path']}"
            fkey = rc.get("feign_client", "?")
            rkey = f"{rc.get('http_method', 'GET')} {rc.get('remote_path', '?')}"

            if ckey not in sub_local_ctrl:
                cid = f"SC{sub_idx}"; sub_idx += 1
                sub_local_ctrl[ckey] = cid
                md_parts.append(f'{cid}["{_mmd_escape(iface["controller"])}<br/>{iface["method"]} {iface["full_path"]}"]')
                md_parts.append(f"class {cid} caller")

            if fkey not in sub_local_feign:
                fid = f"SF{sub_idx}"; sub_idx += 1
                sub_local_feign[fkey] = fid
                md_parts.append(f'{fid}["{_mmd_escape(fkey)}"]')
                md_parts.append(f"class {fid} feign")

            rid = f"SR{sub_idx}"; sub_idx += 1
            md_parts.append(f'{rid}>|"{_mmd_escape(rkey)}"|')
            md_parts.append(f"class {rid} remote")

            md_parts.append(f"{sub_local_ctrl[ckey]} -.->|Feign| {sub_local_feign[fkey]}")
            md_parts.append(f"{sub_local_feign[fkey]} -.->|HTTP| {rid}")

        md_parts.append("```")
        md_parts.append("")

    return mmd_final, "\n".join(md_parts)
