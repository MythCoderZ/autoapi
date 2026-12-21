---
name: api-negative-scenario-modeler
description: |
  从 api-impact-analyzer 的 odg.json + enriched_registry.json 出发，
  独立完成负向场景自动注入 + 调用图传递影响回归链路构建。
  单一职责：补齐 modeler 正向场景的"负向覆盖"和"变更回归"。
inputs:
  - name: enriched_registry_path
    required: true
    description: impact-analyzer 产出的 enriched_registry.json（含 negative_scenarios）
  - name: odg_path
    required: true
    description: impact-analyzer 产出的 odg.json（含 lightweight_call_graph）
  - name: change_context_path
    required: false
    description: "变更驱动自动推导源: impact-analyzer 产出的 change_context.json。若 provided 且 focus_apis 未显式指定，自动从 api_references 推导 focus_apis；lightweight_call_graph 可补充 odg 自身的调用图"
  - name: focus_apis
    required: false
    description: "变更驱动模式可选：定向注入接口列表（接口 id 列表或正则 glob）。提供则只匹配接口注入负向场景 + 构建它们的调用图传递回归链路。不传且 change_context_path 提供时，自动从 change_context.api_references 推导。都没给则全量（full 模式默认）"
  - name: output_dir
    required: true
    description: 产出目录
outputs:
  - path: scenarios/negative/*.yaml
    description: 独立负向场景 yaml（scenario_id 前缀 neg_）
  - path: scenarios/regression/*.yaml
    description: 调用图传递影响的回归场景 yaml（scenario_id 前缀 regression_）
  - path: negative_injection_report.md
    description: 负向场景注入清单（哪些规则被注入、哪些被跳过、为什么）
version: "5.0"
---

# api-negative-scenario-modeler

## 定位

**"正向场景还缺什么"的自动补全器**。modeler 负责正向主链路，本 Skill 独立负责：

1. **负向场景自动注入**（R12）：从 detector 的 negative_scenarios 规则 → 自动生成负向 step
2. **调用图传递影响回归链路**（R13）：改了 A → 上游 caller B/C 的回归 step 自动构建
3. **风险→场景映射**：`risk-to-scenario-rules.md` 把变更信号翻译成具体 scenario step

## 核心工作流（4 步）

### Step 0：Evidence Contract 审计

- impact-analyzer evidence_kind=`fact` 的 negative_scenarios → **自动注入**
- `inference` 的 → 注入但标记 + 进入负向注入报告的"待确认"区
- 调用图 confidence=`confirmed_runtime_call` 的 caller_propagation → **自动构建回归 step**
- `heuristic_edge` → 构建但标记 inference
- `text_reference/inference` → 仅列出，不自动构建

### Step 0.1：focus_apis 解析 + 调用图聚焦（change_driven 模式）

**focus_apis 推导优先级**：同 modeler——显式 `inputs.focus_apis` → `inputs.change_context_path.api_references` → 全量。

**聚焦行为**：
- **负向注入**：只对 focus_apis 匹配的接口注入 negative_scenarios，跳过不在范围内的接口
- **回归链路**：从 change_context.json（若提供）合并 lightweight_call_graph → 只构建以 focus_apis 为起点的 caller_propagation 回归链
- **全量 fallback**：change_context_path 未提供时，使用 odg.json 自带的 lightweight_call_graph

> **functional 模式**：不传 focus_apis → 走全量负向注入 + 全量回归链路。functional/*.yaml 里的每个 API 都需要 N1~N10 覆盖（N9 Content-Type、N10 必选头由注入规则补齐）

### Step 1：负向场景注入（R12）

对每个正向接口 step S，按以下条件注入负向 step：

```
触发条件：S.on_failure != "abort" 或场景级 on_failure="continue"
注入模板：
  name: "neg_{{rule.rule}}_{{interface.id}}"
  method: {{rule.method_override || interface.method}}
  path: {{interface.path}}
  request.body: {{rule.param_override}}
  assertions.status_code: {{rule.expected_status}}
  on_failure: continue
  evidence_kind: {{rule.evidence_kind}}
  priority: N2 未授权类 → P0；其他 → P1
```

三种产出模式：
- **独立文件模式（当前实现）**：每个接口一组负向 step → `scenarios/negative/scenario_negative_{entity}.yaml`
- **注入模式（未实现）**：合并到 modeler 已产出的正向场景末尾。当前不读取 `--base-scenarios`，负向用例只以独立文件产出，避免与正向场景重复执行
- **仅清单模式**：只出 negative_injection_report.md，不生成 yaml（人工确认后再注入）

### Step 2：调用图回归链路构建（R13）

对变更接口 A，自动识别 odg.lightweight_call_graph.edges 中：
- `caller_propagation`（caller=A，callee=B → B 是 A 的上游）
- `shared_method`（callee=A → A 是共享方法，所有 caller 都要回归）

构建回归链路：`caller_B_正向 → caller_B_负向 → ... → 直接测 A`

### Step 3：产出 + 报告

- 所有 scenario yaml 通过 `schemas/scenario_yaml.schema.json` 校验（复用 modeler 的 schema）
- `negative_injection_report.md` 列出：注入的规则、跳过的规则、待确认的规则、调用图回归链路
- 复用 modeler 的 `clarifications.md` 格式，所有 inference 类型集中列出

## 模块索引

```
api-negative-scenario-modeler/
├── SKILL.md                              ← 本文件
├── patterns/
│   └── risk-to-scenario-rules.md         ← 变更信号 → 场景注入规则
└── templates/
    ├── negative_scenario.yaml.tpl        ← 独立负向场景模板
    └── negative_injection_report.md.tpl  ← 负向注入清单模板
```

> Schema 校验复用 `api-scenario-modeler/schemas/scenario_yaml.schema.json`。

## 与上下游协作

```
enriched_registry.json (negative_scenarios) ──┐
odg.json (lightweight_call_graph) ───────────┤
change_impact.json ──────────────────────────┼──► api-negative-scenario-modeler
                                                   │
                                                   ▼
                                          scenarios/negative/*.yaml
                                          scenarios/regression/*.yaml
                                          negative_injection_report.md
                                                   │
                                                   ▼
                                          api-scenario-runner
```

## 单一职责边界

- ✅ 做：负向场景注入、调用图回归链路、风险→场景映射
- ❌ 不做：接口扫描（detector）、ODG 构建（impact-analyzer）、正向主链路（modeler）
