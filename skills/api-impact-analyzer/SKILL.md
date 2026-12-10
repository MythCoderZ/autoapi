---
name: api-impact-analyzer
description: |
  从 api-interface-detector 的 api_registry.json 出发，独立完成 ODG 显式依赖图构建 +
  轻量级调用图融合 + N1~N8 负向场景规则匹配 + 增量变更影响分析。
  单一职责：给下游 modeler 准备"全景影响视图"，不做场景编排。
inputs:
  - name: registry_path
    required: true
    description: detector 产出的 api_registry.json（接口 + DB 映射 + 表结构 + 鉴权）
  - name: prev_registry
    required: false
    description: 上次扫描的 api_registry.json（增量 Drift 检测）
  - name: git_diff_range
    required: false
    description: "变更驱动 raw 模式: Git commit range（如 HEAD~3..HEAD）或 tag 范围。impact-analyzer 内部调用 collect_change_context.py 自动解析 diff → 结构化 change_context"
  - name: change_context_path
    required: false
    description: "变更驱动 structured 模式: analyze-change-test-scope 产出的 change_context.json（含 changed_symbols / api_references / changed_files / lightweight_call_graph）。提供则跳过内部 git diff 解析，直接用结构化上下文，扫描范围更精准"
  - name: repository_path
    required: false
    description: 仓库路径（collect_change_context.py / collect_repository_impact.py 执行 git 命令需要；默认 = detector 的 backend_path）
  - name: output_dir
    required: true
    description: 产出目录
outputs:
  - path: odg.json
    description: ODG 显式依赖图（含 lightweight_call_graph + evidence_audit）
  - path: diff_report.json
    description: 增量扫描时的 Breaking Change 报告
  - path: change_context.json
    description: "变更驱动上下文（changed_symbols + api_references + changed_files + lightweight_call_graph）。full 模式可选产（空壳）；change_driven 模式必产——下游 modeler/negative-modeler 的 focus_apis 自动从此推导"
  - path: enriched_registry.json
    description: 补充了 negative_scenarios 的 api_registry 副本（下游 modeler 直接消费）
version: "5.0"
---

# api-impact-analyzer

## 定位

**"接口怎么互相影响"的独立分析器**。detector 只知道"有哪些接口、操作了哪些表"，impact-analyzer 在此基础上构建：

1. **ODG 显式依赖图**（Operation-Dependency Graph）：接口间谁依赖谁、通过什么参数依赖、有没有环
2. **轻量级调用图**（collect_repository_impact.py）：跨 Controller/Service/Repository 的调用关系，每条边带 confidence
3. **N1~N8 负向场景规则匹配**：每个接口应该有哪些负向测试
4. **增量变更影响分析**：改了 A，哪些 B/C/D 会被波及 → 最低测试维度映射

## 核心工作流（6 步）

### Step 0：Evidence Contract 审计

继承 detector 的 `input_audit`。调用图边的 confidence 自动映射 evidence_kind：
- `confirmed_runtime_call` → fact
- `heuristic_edge` → inference
- `text_reference` / `inference` → inference

### Step 1：ODG 基础构建

从 api_registry.json 提取 DB FK、同表 write→read、param 占位符匹配、auth token 流程 → 显式边。

字段级匹配（n-gram + 同义词）统一复用 `api-interface-detector/scripts/flow_rules.py`，
与 detector 的 `api_flows` 判定保持同一套规则，避免两处实现漂移。

边类型：`db_write` / `db_read` / `db_write_read` / `param_match` / `fk_reference` / `auth_flow` / `auth_required`

### Step 2：轻量级调用图融合

运行 `scripts/collect_repository_impact.py`，产出跨符号调用关系。映射到 ODG 新边类型：
- `caller_propagation`：上游调用者 → 变更接口
- `shared_method`：共享方法 → 所有消费者
- 新节点类型：`external` / `setup` / `cleanup`

### Step 3：负向场景规则匹配

按 `patterns/api-negative-scenarios.md` 的 N1~N8 规则库，对每个接口匹配适用的负向规则，写入 `enriched_registry.interfaces[].negative_scenarios[]`。

### Step 4：增量变更分析（可选，change_driven 模式）

**输入优先级**（从高到低）：
1. `change_context_path`（structured）→ 直接复用 analyze-change-test-scope 的 changed_symbols + api_references + changed_files + lightweight_call_graph。跳过内部 git diff 解析，扫描范围最精准
2. `git_diff_range`（raw）→ 内部调用 `scripts/collect_change_context.py` + `scripts/collect_repository_impact.py` 自己解析 diff，产出结构化 change_context
3. 都没给 → 跳过，full 模式正常走；**functional 模式也走这里**——不传 git_diff_range/change_context_path，执行全量 ODG + 调用图 + N1~N8 负向规则

**产出链路**：
1. `change_context.json`（下游 detector 的 focus_files、modeler/negative-modeler 的 focus_apis 自动从此推导）
2. `patterns/change-to-test-heuristics.md` 映射变更信号 → 最低测试维度
3. `patterns/drift-dimensions.md` 评估 Breaking Change 严重级别 → diff_report.json
4. 调用图传递追踪：变更接口 → 所有 caller_propagation 上游 → 传递影响链

### Step 5：产出 + 自检

- odg.json 通过 `schemas/odg.schema.json` 校验
- enriched_registry.json 保留原 registry 所有字段 + 新增 negative_scenarios
- 自检：ODG 是否有环、拓扑排序是否完整、调用图边 confidence 分布是否合理

## 模块索引

```
api-impact-analyzer/
├── SKILL.md                              ← 本文件
├── schemas/
│   ├── odg.schema.json                   ← ODG JSON Schema
│   └── diff_report.schema.json           ← Drift/Diff JSON Schema
├── patterns/
│   ├── api-negative-scenarios.md         ← N1~N8 负向规则库
│   ├── change-to-test-heuristics.md      ← 变更信号→最低测试维度
│   └── drift-dimensions.md               ← Breaking Change 严重级别
└── scripts/
    ├── collect_change_context.py          ← Git 变更证据收集（只读）
    ├── collect_repository_impact.py       ← 轻量级调用图 + 传递影响计算
    └── detect_breaking_changes.py         ← Breaking Change 自动检测
```

## 与上下游协作

```
api_registry.json ──► api-impact-analyzer ──► odg.json
                                              ──► enriched_registry.json  ← modeler 核心输入
                                              ──► diff_report.json         ← modeler Breaking Change
                                              ──► change_context.json       ← negative-modeler 变更驱动
```

## 单一职责边界

- ✅ 做：ODG 构建、调用图、负向规则匹配、变更影响分析
- ❌ 不做：场景 yaml 编排（modeler 负责）、负向 step 注入（negative-modeler 负责）
