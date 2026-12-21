---
name: api-interface-detector
description: |
  后端（+ 可选前端）源码 → 接口 + DB 操作 + 表结构 + 鉴权规则 的完整知识库提取器。
  单一职责：从源码提取"事实层"产物，不做影响分析和场景编排。
  v5 瘦身：Step 6-8（ODG/调用图/负向规则/增量变更）独立为 api-impact-analyzer。
inputs:
  - name: backend_path
    required: true
    cli: --backend
    description: Spring Boot 后端项目根目录的绝对路径
  - name: frontend_path
    required: false
    cli: --frontend
    description: 可选的前端项目路径（axios/fetch 调用交叉验证，多个用逗号分隔）
  - name: gateway_path
    required: false
    cli: --gateway
    description: 可选 API Gateway 配置路径（Spring Cloud Gateway / Kong 等），用于路由匹配增强
  - name: focus_files
    required: false
    cli: --focus
    description: "变更驱动模式可选：定向扫描文件列表（glob 或绝对路径，逗号分隔）。提供则 Step 2 只扫描这些文件中的 Controller/Service/Entity，不扫全量。典型场景：pipeline_mode=change_driven 时，impact-analyzer 的 change_context.json 里 changed_files 自动回填到此字段。functional 模式下不传 focus_files（全量扫描，modeler 需要完整知识库挑选 API 子集）"
  - name: output_dir
    required: true
    cli: --output
    description: 产出知识库的目录
  - name: feedback
    required: false
    cli: --feedback
    description: 可选：runner/pipeline 产出的 feedback.json，用于 Wilson 下界剪枝/晋升链路
  - name: llm_confirm
    required: false
    cli: --llm-confirm
    description: 可选：启用 RBCTest OC Confirmation 阶段的 LLM 语义确认（未接入 LLM 时回退规则确认）
outputs:
  - path: api_registry.json
    description: 机器可读的结构化知识库（接口 + DB + 表 + 鉴权 + evidence_kind + input_audit + frontend_flow_edges）
  - path: api_knowledge_base.md
    description: 人类可读的全景知识库
  - path: openapi.json
    description: OpenAPI 3.0 标准 Spec（字段级参数边会回填内部 links 证据）
  - path: api_flows.md
    description: 候选业务流程链路（表因果 / 前端顺序 / 字段级参数依赖），带置信度与依据
  - path: frontend_flows.json
    description: 前端 then/条件分支/await 序列原始边 + 映射到后端 api_id 的边
version: "5.3"
---

# api-interface-detector v5（瘦身版）

## 定位

**源码 → 事实层知识库** 的万能提取器。只负责"有什么"——接口、DB 操作、表结构、鉴权规则。

**v5 瘦身**：ODG 构建、调用图、负向规则匹配、增量变更分析 → 独立 Skill `api-impact-analyzer`。

## 核心工作流（7 步）

### Step 0：Evidence Contract — 六类输入审计

扫描前审计 known/missing/conflicting/stale/out_of_scope/assumptions，写入 `api_registry.json.input_audit`。所有产物标记 `evidence_kind=fact`（或 `inference` 当 AI 推断时）。

### Step 1：DB 配置识别

扫描 application.yml/properties → DB 类型、库名、端口。

### Step 2：接口扫描（全量 or 定向）

- **全量模式**（默认）：扫描 `backend_path` 下所有 `*Controller.java`
- **定向模式**（`inputs.focus_files` 提供时）：只扫描 glob 匹配的文件。匹配逻辑：glob 相对 backend_path 解析 → 过滤出 `.java` 文件 → 在这些文件中匹配 `@RestController` / `@Controller` 注解。Service/Entity 扫描范围自动跟随 Controller 所在包的依赖（递归 import）

### Step 3：DB 操作推断

递归 Controller → Service → Repository → 推断每个接口操作的表 + INSERT/READ/UPDATE/DELETE。

### Step 4：表结构 + FK 链

扫描 Entity/DTO/VO → 表字段（PK/FK/nullable/unique）+ 跨表 FK 链。

### Step 5：鉴权 + Auto-login 发现

扫描 SecurityConfig + JwtAuthFilter → permitAll 规则 + 保护接口 + register/login 自动发现。

### Step 6：OpenAPI 3.0 Spec 生成

api_registry.json → OpenAPI 3.0 标准格式（path + method + requestBody + responses + securitySchemes）。

### Step 7：完整性自检 + 存疑点上报

按 `checklists/completeness-check.md` + `checklists/doubtful-points.md` 自检，存疑点进入 api_knowledge_base.md 末尾。

**前端可选增强**：若提供 frontend_path → 扫描 axios/fetch/apiClient 交叉验证（`patterns/frontend-scan-patterns.md`）。

## 模块索引

```
api-interface-detector/
├── SKILL.md
├── schemas/
│   └── api_registry.schema.json         ← api_registry.json 的 JSON Schema
├── patterns/
│   ├── java-annotations.md              ← Controller/Service/Entity 注解匹配
│   ├── repo-methods-to-ops.md           ← Repository 方法 → DB 操作映射
│   ├── constraints-extraction.md        ← @Size/@Min/@Max/@Pattern/@Email 约束提取
│   ├── frontend-scan-patterns.md        ← axios/fetch 前端扫描正则
│   └── security-patterns.md             ← SecurityConfig + JWT 自动发现
├── templates/
│   └── templates.md                     ← knowledge_base.md 输出模板
├── scripts/
│   ├── detector.py                      ← 主流程（源码 → api_registry.json）
│   ├── ast_scanner.py                   ← 轻量 AST / 结构扫描辅助
│   ├── tree_sitter_loader.py            ← tree-sitter 可选解析器加载（缺失降级正则）
│   ├── implicit_constraints.py          ← 隐式约束探测（软删除/乐观锁/唯一键/配置默认值/事务·定时·MQ）
│   ├── business_knowledge.py            ← 人工业务知识库合并
│   ├── flow_outputs.py                  ← api_flows.md / 链路产物输出
│   ├── flow_rules.py                    ← 字段级匹配规则（与 analyzer 共享）
│   ├── flow_metrics.py                  ← 链路统一指标 / 快照 / 重放回归
│   ├── frontend_detector.py             ← 前端 axios/fetch 调用扫描
│   └── frontend_backend_matcher.py      ← 前端调用 → 后端 api_id 映射
└── checklists/
    ├── completeness-check.md
    └── doubtful-points.md
```

## 与上下游协作

```
Detector ──► api_registry.json ──► api-impact-analyzer ──► odg.json + enriched_registry
         ──► openapi.json             │
                                      ▼
                              api-scenario-modeler（正向主链路）
                              api-negative-scenario-modeler（负向+回归）
                                      │
                                      ▼
                              api-scenario-runner
```

## 单一职责边界

- ✅ 做：接口扫描、DB 操作推断、表结构、鉴权发现、OpenAPI 生成
- ❌ 不做：ODG 构建、调用图、负向规则匹配、增量变更 → **api-impact-analyzer**

## 版本演进

| 版本 | 核心变化 |
|------|----------|
| v1-v3 | 功能迭代（基础 → ODG → Drift/Breaking Change） |
| v4 | Evidence Contract 四色 + 六类输入审计 |
| **v5** | **瘦身：Step 6-8 独立为 api-impact-analyzer** |
| **v5.1** | **api_flows 准确性：只保留主实体表写→读因果边、删除后不再串联、动作接口不串联、关闭路径动词语义猜测、Mermaid 节点/边去重、路径参数保留 `{}`** |
| **v5.2** | **字段级链路补充：新增 `scripts/flow_rules.py`（与 analyzer 共享的 n-gram + 同义词字段匹配，单一事实来源）；api_flows 在无共享表因果时按"同 Controller/同实体 + producer 产出字段 → consumer 资源标识入参"补充参数依赖链（限量、低优先级、虚线标注）；registry.param_flows 仅用于给已确认链路补字段证据** |
| **v5.3** | **链路证据闭环：① 字段级白名单（id/<entity>Id，排除 pid/parentId）与同实体约束、create→read/update 才高置信、update→delete 标 lifecycle_pair；② 前端 then/条件/await 序列映射 api_id 并落盘 `frontend_flows.json`，注入 api_flows（+0.1 置信，冲突标记）；③ `--feedback` 用 Wilson 下界剪枝/晋升；④ hub 表降权与确定性排序；⑤ 新增 `scripts/flow_metrics.py` 统一指标、快照与回归门禁** |

## 可选参数

| 参数 | 说明 |
|------|------|
| `--feedback feedback.json` | 回灌 runner 执行反馈：Wilson 下界 ≥0.6 且 attempts≥5 的边晋升，明确依赖失败的边剪枝 |
| `--frontend <path>` | 扫描前端 then/条件分支/await 序列，映射到后端 api_id 后作为顺序证据 |
| `--no-implicit-constraints` | 关闭隐式约束探测（默认开启）：软删除/乐观锁/唯一键/配置默认值/事务·定时·MQ，结果写 `registry.implicit_constraints` |
| `--request-constraints` | 把 `@Size/@Pattern/@Min/@Max` 等约束写入 `request.body_fields[].constraints`（默认关闭） |
| `--incremental` | 增量接口索引：复用输出目录下 api_registry.json 的 first_seen/last_seen，标注新增/变更/消失（不改变接口集合） |
| `--business-knowledge <path>` | 合并人工确认知识库；条目可选 `layer`（eligibility/ordering/runtime）与 `ordering.sort_detail` 8 列排序细则，不填时产物与历史完全一致 |

## 链路指标与回归

```bash
# 5 项目统一指标
python scripts/flow_metrics.py --root out/verify_doc --output out/flow_metrics.json
# 生成离线快照 fixture
python scripts/flow_metrics.py --snapshot <detector_out> --snapshot-out tests/fixtures/<project>/flow_snapshot.json
# 重放快照并与基线比较（链路数下降 >5% 退出码 3）
python scripts/flow_metrics.py --replay tests/fixtures/<project>/flow_snapshot.json \
  --baseline tests/fixtures/baseline/after_metrics.json --fail-on-regression 5
```

统计口径固定为：总链路数、按 basis（表因果/前端顺序/字段级）、按长度、平均长度、
2 步链路占比。对比“准确率”时必须用同一口径，不能只报 total。
