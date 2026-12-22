---
name: api-scenario-modeler
description: |
  从 api-impact-analyzer 的 enriched_registry.json + odg.json 出发，
  独立完成正向主链路场景编排（ODG 拓扑 + param_flows + auth 过渡 + CRUD 模板 + DB 断言）。
  单一职责：只做正向主链路，负向场景和变更回归 → api-negative-scenario-modeler。
inputs:
  - name: enriched_registry_path
    required: true
    description: impact-analyzer 产出的 enriched_registry.json
  - name: odg_path
    required: true
    description: impact-analyzer 产出的 odg.json
  - name: diff_report_path
    required: false
    description: impact-analyzer 产出的 diff_report.json（Breaking Change 感知）
  - name: change_context_path
    required: false
    description: "变更驱动自动推导源: impact-analyzer 产出的 change_context.json。若 provided 且 focus_apis 未显式指定，自动从 api_references 推导 focus_apis"
  - name: focus_apis
    required: false
    description: "change_driven 模式可选：定向建模接口列表（接口 id 列表或正则 glob）。提供则只建模匹配接口的 main/pairwise 场景，ODG 全量拓扑仍用于依赖排序。不传且 change_context_path 提供时，自动从 change_context.api_references 推导。都没给则全量建模（full 模式默认）"
  - name: user_stories
    required: false
    description: "functional 模式专用。功能案例描述文件路径（YAML/JSON）或内联列表。每个条目定义一个业务场景：{ id, title, steps: [{ action, entity, expectation }], priority }。modeler 据此从全量知识库挑选 API 组合成功能场景 yaml"
  - name: modeling_strategy
    required: false
    description: "modeler 内部建模策略: auto（默认，根据有无 user_stories / focus_apis 自动选择）/ odg_topology（纯 ODG 全量拓扑排序，对应 full 模式）/ functional_binding（按 user_stories 组合，对应 functional 模式）"
  - name: template_mode
    required: false
    description: "crud" / "all" / "custom"
  - name: output_dir
    required: true
    description: 产出目录
outputs:
  - path: scenarios/main/*.yaml
    description: 正向主链路场景 yaml（P0/P1/P2 分档，odg_topology 策略）
  - path: scenarios/pairwise/*.yaml
    description: 单接口多参数 Pairwise 成对组合覆盖场景
  - path: scenarios/functional/*.yaml
    description: 功能场景 yaml（按 user_stories 组合，functional_binding 策略专属产出）
  - path: scenarios/functional/_story_index.yaml
    description: story → 场景 → 命中层级/证据分布索引（`_` 前缀，runner 与合并层均跳过，不作为可执行场景）
  - path: modeling_notes.md
    description: 建模说明（Mermaid 拓扑图 + 变量流转 DAG + evidence 分布）
  - path: coverage_gap_report.md
    description: 覆盖率缺口报告
  - path: clarifications.md
    description: 待澄清项清单（Evidence Contract inference/missing/conflicting 集中列出）
version: "6.0"
---

# api-scenario-modeler v5（瘦身版）

## 定位

**知识库 → 正向主链路场景 YAML** 的编译器。只负责"正常业务流程怎么走通"——从 register/login 到 CRUD 生命周期，ODG 拓扑排序驱动步骤顺序。

**v5 瘦身**：负向场景自动注入（R12）+ 调用图传递影响回归（R13）→ 独立 Skill `api-negative-scenario-modeler`。

## 核心工作流（8 步）

### Step 0：Evidence Contract — 六类输入审计 + evidence_kind 消费

| detector/impact-analyzer evidence_kind | modeler 处理 |
|----------------------------------------|--------------|
| `fact` | ✅ 自动使用 |
| `inference` | ⚠️ 使用但标记 + 进入 clarifications.md |
| 缺失 | ❌ 进入 clarifications.md，标记为 assumption |

### Step 0.5：focus_apis 解析 + 过滤（change_driven 模式）

**focus_apis 推导优先级**：
1. 显式传入 `inputs.focus_apis` → 直接用
2. 显式传入 `inputs.change_context_path` 但没 focus_apis → 从 `change_context.api_references[]` 推导接口 id 列表
3. 都没传 → 全量建模（full 模式默认行为）

**过滤逻辑**：enriched_registry.interfaces[] 中，只有 id 匹配 focus_apis（正则 glob 或列表）的接口才进入 Step 1~8 的建模管道。**注意**：ODG 拓扑排序和 param_flows 依赖链仍然基于全量 enriched_registry——只过滤"要为哪些接口产出场景"，不过滤"这些接口依赖哪些前置接口"。被依赖但不在 focus_apis 里的接口 → 自动插入 setup steps（不产出独立 yaml）。

### Step 0.6：CRUD 模板自动生成

同一 Entity 有完整 5 法（Create + Read-Single + Read-List + Update + Delete）→ 套用 `templates/crud_scenario.yaml.tpl`。

### Step 0.7：modeling_strategy 自动选择 + user_stories 解析（functional 模式）

**建模策略推导优先级**（auto 模式下自动选择）：
1. 显式传入 `inputs.modeling_strategy` → 直接用
2. `inputs.user_stories` 有值 → 自动选 `functional_binding`
3. `inputs.focus_apis` 有值 → 选 `odg_topology`（只过滤产出接口）
4. 都没给 → 默认 `odg_topology`（full 模式）

**`functional_binding` 策略**：解析 `inputs.user_stories` → 每个 user_story 提取 `{ action, entity, expectation }` → 从 `enriched_registry.interfaces[]` 匹配相关 API → 构建功能场景专属 API 子集 → 基于 ODG 子拓扑 + `patterns/functional-scenario-binding.md` 的绑定规则编排成 `scenarios/functional/{story_id}.yaml`。**核心区别**：不是"全量 ODG 拓扑排序驱动所有接口"，而是"功能场景描述驱动挑选哪些接口、按什么顺序组合"。

详见 `patterns/functional-scenario-binding.md`。

### Step 1~3：场景编排（策略分支）

| Step | odg_topology 策略 | functional_binding 策略 |
|------|-------------------|------------------------|
| **1. 接口筛选** | 全量（或 focus_apis 过滤） | user_stories 三层匹配：Layer1 method+path → Layer2 annotation+DB 操作 → Layer3 ODG 邻居回退 |
| **2. 拓扑排序** | 按完整 `odg.topological_order` | 按 user_story 指定的业务顺序；ODG 只做子拓扑校验（顺序违反/补齐成环 → `clarifications.md`，不重排） |
| **3. param_flows + auth** | ODG 全量依赖链自动推断 | ODG 依赖闭包补齐为 prep steps（按拓扑序前置）；`actor=unauthenticated` 跳过 auth 注入 |

产出额外带 `strategy` / `source_story` / `bindings{story_steps, prep_added, unmatched_entities, odg_cycle_detected, order_violations, layer3_rejected, actor, auth_mode}`，并在 `scenarios/functional/_story_index.yaml` 汇总每条 story 的命中层级、证据分布与澄清状态。

- `--strict-functional-binding`：拒绝 Layer3（ODG 邻居推断，inference 级）绑定，改为澄清项，只保留 method+path / annotation+DB 操作两级确定性匹配。
- Pairwise：`covertable` 为可选增强（`pip install -e '.[pairwise]'`，启用参数 `--pairwise-use-covertable`）；未安装或调用形态不匹配时自动回退自研增量贪心实现，`algorithm` 字段标明实际使用的算法。

### Step 4：反例场景（R6）

接口 `exceptions[]` → 反例 step，on_failure=continue。

### Step 5：异步接口标记（R7）

`async=true` + polling 对 → `retry.poll_until`。

### Step 6：DB 断言追加（R8）

DB 写操作后自动追加 db_asserts（INSERT→exists, UPDATE→eq, DELETE→not_exists）。

### Step 7：Breaking Change 感知（R9）

消费 `--diff-report`（impact-analyzer 的 `diff_report.json`）：

- `removed[type=interface_removed]` 中的接口不再产出场景（已删除契约不再建模）；
- `breaking_changes` / `major_changes` 明细写入 `clarifications.md` 与 `modeling_notes.md`，交由人工确认影响；
- 字段级「新增必填字段补默认值」「auth 规则变化更新 auth_ref」属推断行为，不自动改写场景，统一进待澄清项。

未提供 `--diff-report` 时行为与历史保持一致（不做任何 Breaking Change 修正）。

### Step 8：产出 + 自检 + 待澄清项

- scenario yaml 通过 `schemas/scenario_yaml.schema.json` 校验
- `modeling_notes.md`（Mermaid 拓扑图 + evidence 分布 + 质量红线自检摘要）
- `coverage_gap_report.md`（未覆盖接口/表/边）
- `clarifications.md`（所有 inference/missing/conflicting/assumptions 集中列出）
- `quality_redlines.json`（7 类质量红线可执行自检；§1 用 `jsonschema` 对 `scenario_yaml.schema.json` 前置校验，失败属一票否决；§6 检查非幂等回滚/外部依赖前置检查/timeout_ms；默认严格，命中一票否决项返回 3；`--no-strict-redlines` 降级只出报告）
- `flow_data_constraints.json`（造数语义违规：枚举/状态前置被拒，唯一列弱证据需 data_precheck）

**场景定位（第 10.5 节）**：人工确认 `flow_chains.yaml`（`scenarios/flow`）= 业务验收主路径；
自动 ODG/CRUD/pairwise 场景 = 补充覆盖，不得冒充业务验收。定位写进 `modeling_notes.md`
与 `quality_redlines.json.scenario_roles`。链文件由使用方按项目提供，经 `--flow-chains <yaml>` 发布；
skills 不内置任何具体项目的业务验收链（靶场验证链见靶场项目自身目录）。
R12 自检放在 flow 阶段之后，`business_acceptance.ready` 才能识别已发布链。

**自动业务链（补充覆盖，默认开启）**：按 ODG `resource_nodes` 中 `evidence_kind=ddl`
的资源族，把同表 producer（如 orders 的 下单/支付/取消/退款）编进同一多步骤场景，
产出到 `scenarios/auto_chain/`，tags 含 `auto_business_chain`/`supplementary`。
跨步骤变量绑定来自 `registry.param_flows`（heuristic，仅用于绑定，不声明业务语义）；
只取 1 个 GET 详情消费者置链尾。`--no-auto-chain` 关闭。此产物定位为补充覆盖，
不冒充人工业务验收链（后者仍以 `scenarios/flow` 为主路径）。

**证据纪律（不编造）**：① `db_asserts.where` 里的 `${var}` 仅在 step 有 `consumes_context`
上游产出时补 `anchor`（`_attach_db_assert_anchors`），literal / `where:null` 保持 fail closed，
不伪造锚点；② 创建型 INSERT 断言（`where:null`）在三重 detector 证据齐备时补「本次响应主键自锚」
（`_attach_insert_db_assert_evidence`：本接口有 INSERT trace + 同表 UPDATE/DELETE 有主键 path_param
+ 响应 DTO 有对应字段 → 生成 `extract:$.data.<pk>` + `anchor.from_field`，变量名带表名前缀防撞），
证据不齐保持 fail closed；③ 自动链里 `param_flows` 无上游边的路径参数（如 pay/cancel 的 `${id}`）保留
literal 默认值，并在场景的 `evidence_gaps` 显式标注，供人工确认或种子数据替换；
④ 已注入的 `${ctx:...}` 引用内部的路径参数不会被二次替换为嵌套 ctx（非法引用）。

## 推导规则清单

| 规则 | 内容 | 状态 |
|------|------|------|
| R1 | ODG 拓扑排序驱动步骤顺序 | ✅ 本 Skill |
| R2 | 同表 FK 链自动推断 depends_on | ✅ 本 Skill |
| R3 | param_flows 自动填充变量引用 | ✅ 本 Skill |
| R4 | CRUD 生命周期模板自动生成 | ✅ 本 Skill |
| R5 | permitAll→authenticated 阶梯 auth 过渡 | ✅ 本 Skill |
| R6 | 反例场景自动生成 | ✅ 本 Skill |
| R7 | 异步接口 poll_until 标记 | ✅ 本 Skill |
| R8 | DB 写后 db_asserts 自动追加 | ✅ 本 Skill |
| R9 | Breaking Change 感知修正（剔除已移除接口；breaking/major 明细进 clarifications 与 modeling_notes，字段级自动改写需人工确认） | ✅ 本 Skill |
| R10 | Mermaid 拓扑图生成 | ✅ 本 Skill |
| R11 | 覆盖率缺口报告 | ✅ 本 Skill |
| R12 | 负向场景自动注入 | ❌ → api-negative-scenario-modeler |
| R13 | 调用图传递影响回归链路 | ❌ → api-negative-scenario-modeler |
| R14 | Evidence Contract 继承 | ✅ 本 Skill |
| R15 | 隐式约束修正删除后 DB 断言（逻辑删除表应为「行仍在、标记置位」，默认开启，`--no-implicit-rules` 关闭） | ✅ 本 Skill |
| R16 | 造数语义校验：枚举合法性/状态前置违规值不绑定 fixed，唯一列采样值标 `requires_precheck`；配置 `flow_db.yaml: state_constraints` | ✅ 本 Skill |
| R17 | 质量红线可执行自检（`quality-red-lines.md` 7 类清单 + 一票否决项）；§1 schema 前置校验（jsonschema）、§6 鲁棒性三项；默认严格阻断，`--no-strict-redlines` 降级；P0 无 DB 写证据场景降 P1 | ✅ 本 Skill |
| R18 | 自动业务链：按 ODG DDL 资源族把同表 producer 编成多步骤场景（`scenarios/auto_chain/`），补充覆盖，非业务验收；`--no-auto-chain` 关闭 | ✅ 本 Skill |

## 模块索引

```
api-scenario-modeler/
├── SKILL.md
├── schemas/
│   └── scenario_yaml.schema.json         ← scenario yaml 的 JSON Schema
├── templates/
│   ├── crud_scenario.yaml.tpl
│   ├── modeling_notes.markdown.tpl
│   ├── coverage_gap.markdown.tpl
│   ├── breaking_change.markdown.tpl
│   └── clarifications.md.tpl
├── patterns/
│   ├── deduction-rules.md                ← R1~R11 + R14
│   ├── dependency-preparation.md         ← prep/FK/param_flows/cleanup
│   ├── pairwise-composition.md            ← Pairwise 成对组合
│   ├── functional-scenario-binding.md     ← 🆕 user_stories → API 子集匹配 + 组合规则（v6 新增）
│   ├── bad-cases.md
│   ├── quality-red-lines.md
│   └── doubtful-points.md
├── scripts/
│   ├── pairwise.py                       ← Pairwise 算法实现
│   └── quality_redlines.py                ← R17 质量红线自检 / 场景定位
└── examples/
    └── example_scenario.yaml
```

## 与上下游协作

```
Detector ──► api_registry.json ──┐
                                  │
Impact-Analyzer ──► odg.json ─────┤──► api-scenario-modeler ──► scenario_*.yaml
Impact-Analyzer ──► enriched_registry ──┘                      ──► clarifications.md
Impact-Analyzer ──► diff_report.json ───┐
                                        │
Impact-Analyzer ──► change_impact.json ──┼──► api-negative-scenario-modeler ──► *_negative.yaml
                                        │                                    ──► *_regression.yaml
                                        ▼
                                api-scenario-runner
```

## 单一职责边界

- ✅ 做：正向主链路场景编排、CRUD 模板、DB 断言、待澄清项
- ❌ 不做：负向场景注入、调用图回归链路 → **api-negative-scenario-modeler**

## 版本演进

| 版本 | 核心变化 |
|------|----------|
| v1-v3 | 基础 → ODG 驱动 → Breaking Change |
| v4 | Evidence Contract 四色消费 |
| v5 | 瘦身：R12/R13 独立为 api-negative-scenario-modeler |
| **v6** | **新增 functional 模式：user_stories → API 子集组合 → scenarios/functional/*.yaml；odg_topology vs functional_binding 双策略分支** |
