---
name: api-test-pipeline
description: |
  编排型 Skill（workflow.yaml kind=sequence）。
  将 5 个单一职责 Skill 串成完整流水线：
  detector → impact-analyzer → (modeler ‖ negative-modeler) → runner
  处理共享配置注入、并行组声明、跳过条件、checkpoint 指纹、handoff 交接。
inputs:
  - name: backend_path
    required: true
    description: Spring Boot 后端项目根目录
  - name: output_dir
    required: true
    description: 流水线所有产出的根目录
  - name: mode
    required: false
    default: engine
    description: runner 模式 engine/codegen
  - name: base_url
    required: false
    description: 被测服务基础 URL
  - name: git_diff_range
    required: false
    description: 增量变更分析（impact-analyzer 开启 diff_report）
  - name: skip_steps
    required: false
    description: 跳过哪些 step id，e.g. ['detect','impact']
version: "1.0"
---

# api-test-pipeline

## 定位

**单一入口点**。用户只需调用本 Skill（或读取 `workflow.yaml`），5 个底层 Skill 的执行顺序、并行关系、输入输出衔接、跳过条件全部由本文件声明。

## 执行图

```
detect ──► impact ──┬──► model ──────┬──► execute
                     └──► negmodel ───┘
```

- `detect` → `impact`：串行，skip 条件为已有 api_registry.json / odg.json
- `model` ‖ `negmodel`：**并行组 parallel_group=modeling**，共享 impact 产出
- `execute`：等 model 和 negmodel 都完成后再执行

## 共享配置注入

本 Skill 的 inputs 会**自动拆解**注入到底层 Skill：

| 本 Skill input | detector | impact-analyzer | modeler | negmodel | runner |
|---|---|---|---|---|---|
| backend_path | ✅ backend_path | ✅ repository_path | — | — | — |
| frontend_path | ✅ frontend_path | — | — | — | — |
| output_dir | ✅ output_dir | ✅ output_dir | ✅ output_dir | ✅ output_dir | ✅ output_dir |
| git_diff_range | — | ✅ git_diff_range | — | — | — |
| mode | — | — | — | — | ✅ mode |
| base_url | — | — | — | — | ✅ base_url |
| skip_steps | ✅ 跳过 detect | ✅ 跳过 impact | — | ✅ 跳过 negmodel | ✅ 跳过 execute |

## 跳过条件（断点续跑）

每个 step 都有 `skippable` + `skip_condition`：

| step | 默认 skippable | skip 触发 |
|---|---|---|
| detect | ✅ | input 里声明 或 output_dir/api_registry.json 存在且 fingerprint 未变 |
| impact | ✅ | input 里声明 或 output_dir/odg.json 存在且 fingerprint 未变 |
| model | ❌ | 不可跳过（正向主链路是所有后续的基础） |
| negmodel | ✅ | input 里声明 |
| execute | ✅ | input 里声明 或 mode 未设置 |

**fingerprint 字段**（checkpoint_policy）：`backend_path`, `frontend_path`, `pipeline_mode`, `git_diff_range`, `change_context_path`, `focus_files`, `user_stories`, `flow_chains`, `runner_mode`, `framework`，以及**代码版本**（`git rev-parse HEAD` + merge-base sha）。任一变化 → detect/impact 的产物失效，必须重跑（`invalidate_on_change`）；同一分支的新提交同样会让指纹变化，不会被 `--from-step` 复用。

## Failure 策略

| 场景 | 行为 |
|---|---|
| detect **失败** | `stop` → 整个流水线终止，因为 impact-analyzer 没有输入 |
| impact **失败** | `stop` → 主链路无法建模 |
| model 失败 | `continue_with_gap` → 即使主链路部分失败，仍可尝试负向建模 |
| negmodel 失败 | `continue_with_gap` → 继续跑 execute（如果有 main_scenarios 的话） |
| execute 失败 | `continue_with_gap` → 至少把已有场景跑一遍，不阻塞报告产出 |

## 阶段恢复（L3：`--from-step`）

`--from-step {detector, analyzer, modeler, neg-modeler, runner}` 从指定阶段恢复，**跳过其之前阶段并复用已有产物**；不传 = 全流程不变。

| `--from-step` | 换算的跳过标志 | 复用校验的产物 | 缺失退出码 |
|---|---|---|---|
| `analyzer` | `skip_detector` | `detector/api_registry.json` | 3 |
| `modeler` | `skip_detector` + `skip_analyzer` | `detector/api_registry.json`、`analyzer/odg.json`、`analyzer/enriched_registry.json` | 3 / 4 |
| `neg-modeler` | 上述 + `skip_modeler` | 上述 + `modeler/scenarios/*.yaml` | 6 |
| `runner` | 上述 + `skip_neg_modeler` | 上述 + `neg_modeler/scenarios/*.yaml` | 6 / 7 |

- 被跳过阶段若产物缺失则**明确报错退出，不静默复用**（detector→3、analyzer→4、modeler→6、neg-modeler→7）。
- 上游阶段复用受 checkpoint 指纹约束：`checkpoint.json` 的配置指纹与当前输入不一致时，忽略跳过标志并重新执行该阶段（`invalidate_on_change`）。
- 复用仍受 E1 产物新鲜度门禁约束（`odg/enriched` 不得早于 registry、场景不得早于 analyzer 产物）；可用 `--allow-stale` 降级为只告警。
- 本轮已重新生成的场景不做清单 digest 比对（只有「复用/跳过」的场景才按 digest 校验），因此「上游真实变更 + 下游已重建」的正常二次运行不会被误判为 stale。

## 门禁口径（绿灯可信）

| 触发 | 默认 | 逃生口 |
|---|---|---|
| 产出物门禁 error（占位符/无断言/引用失真/报告不自洽） | 阻断并返回 3 | `--no-strict-artifacts` 降级为告警 |
| 真实缺陷（`real_bug` / `defect_found` / `failed`） | 阻断 | 无（必须修复） |
| 观察项失败（`unknown` 分类：非 5xx 状态码不匹配、DB-only 失败等） | 计入 `gate_decision.blockers` | `--allow-observations` 降级为 advisory |
| `not_verified`（零有效断言/弱证据） | 只记 advisory | — |
| DB 断言未锚定本次链路（无 anchor/时间窗） | `unavailable` 弱证据 fail closed，不计入通过 | `--allow-unanchored-db-asserts` 降级 |
| cleanup / teardown 清洗失败 | 场景 `cleanup_failed`，计入 `failed_scenarios` 并阻断 | `--allow-cleanup-failure` 降级为 advisory |
| 模型质量红线一票否决项 | 默认阻断（modeler rc 3，11 项 P0 无 DB 断言已清零，无 DB 写证据场景降 P1） | `--no-strict-redlines` 降级为只产出报告 |

- DB 断言失败（HTTP 断言通过、落库数据与契约不一致）计入 `real_bug`，不再被降级为 `passed_with_skips`。
- 独立 runner 与编排层口径已统一：观察项场景（`passed_with_skips` / `observed_scenarios>0`）默认都阻断，runner 返回 1、门禁记 blocker。`--allow-observations` 是两处共用的显式降级口（编排层下发 runner 同名参数）。

### 可选增强参数（不传则行为完全不变）

| 参数 | 作用 |
|---|---|
| `--business-state-rules <yaml>` | 声明式业务状态机反例（如「已支付订单不可取消」），转成负向 step；文件不可读 → rc=3。格式示例见 `api-negative-scenario-modeler/patterns/business_state_rules.example.yaml`，具体规则由使用方按项目维护，不传则行为完全不变 |
| `--strict-functional-binding` | functional 模式拒绝 Layer3（ODG 邻居推断）绑定，改为澄清项 |
| `--pairwise-use-covertable` | pairwise 优先用 covertable 覆盖数组（需安装；未装自动回退自研实现） |
| `--allow-observations` | 观察项场景不阻断门禁与 runner 退出码（默认两处都阻断） |
| `--no-strict-artifacts` | 产出物门禁降级为告警（默认阻断） |
| `--no-strict-redlines` | 模型质量红线一票否决只记报告、不阻断（默认阻断） |
| `--flow-chains <yaml>` | 人工确认业务验收链（confirmed 链发布到 `scenarios/flow`）；链文件由使用方按项目提供，skills 不内置具体项目的链 |
- 清洗失败不会被「仅质量告警」降级：聚合报告的 `cleanup_failed_scenarios` 会让编排层保持阻断。


## 报告与人工闭环（L4 / L6）

| 能力 | 开关 | 默认 | 失败策略 | 产物 |
|---|---|---|---|---|
| L4 待人工确认队列 | `--no-review-queue` 关闭 | 开启 | 无感（不阻断流水线） | `<out>/engine/review_queue.{json,md}` |
| L6 单文件 HTML 报告 | `--html-report` 开启 | 关闭 | 无感 | `<out>/report.html` |

- L4 `step_review_queue`：只读聚合 draft 已知问题 / 业务知识候选 / 业务知识待确认 / 低置信诊断假设 / flaky 簇 / 生成数据取值待确认（场景 step 的 `data_provenance.need_review`）/ 生成数据缺失待补充（`unresolved_links`），**不自动决策**，把需要人确认的项集中呈现。
- L6 `step_html_report`：纯展示层，把 execution / coverage / trend / health / review_queue 渲染为自包含单文件 HTML（无 JS、无外链），缺失输入自动跳过。

## Evidence Contract 跨 Skill 传递

```
detector 产出
  evidence_kind = fact ──► impact-analyzer ──► modeler ──► scenario yaml 继承 fact
  evidence_kind = inference ──► 进入 modeler.clarifications.md  ──► runner 不作为断言条件
                     └──► negative-modeler ──► 负向/回归 yaml 继承 inference → 不自动修复
```

本 Skill 的 EC 规则：**永远不升级也不降级**下层 Skill 产出的 evidence_kind。只做传递和 checkpoint。

## 反馈闭环（runner → detector / analyzer）

- `step_feedback` 为每条边计算 `attempts / successes / success_rate / wilson_lower_bound`；
- analyzer 用「Wilson 下界 ≥0.6 且 attempts≥5」晋升、attempts≥3 且下界 <0.2 剪枝，
  不再用 3 次 2 成功的裸成功率；
- 下一次运行 detector 时自动带 `--feedback <out>/feedback/feedback.json`，
  剪枝明确失败的边、晋升已验证边；
- codegen 模式会先扫描 `*/target/surefire-reports`，把 Surefire XML 回填为步骤级
  `*_report.json`（api_id/status 与 engine 同构）后再进入 step_feedback。

## 与 5 个 Skill 的协作边界

| Skill | 本 Skill 对它做什么 | 本 Skill 对它不做什么 |
|---|---|---|
| api-interface-detector | 注入 backend_path/frontend_path/output_dir + 检查跳过条件 | 不决定扫描哪些接口 |
| api-impact-analyzer | 注入 registry_path + 检查 diff 是否需要开启 | 不决定 ODG 边怎么连 |
| api-scenario-modeler | 注入 registry/odg/diff 路径 + output_dir | 不决定场景步骤顺序 |
| api-negative-scenario-modeler | 注入 registry/odg/change_impact + output_dir | 不决定负向规则 |
| api-scenario-runner | 注入 mode/base_url/db_config + 收集 scenarios/*.yaml | 不决定断言怎么写 |

## 模块索引

```
api-test-pipeline/
├── SKILL.md           ← 本文件（人类可读流程说明）
└── workflow.yaml      ← 机器可执行编排定义
```

## 典型使用模式

### 模式 A：全量跑（新后端项目）

```
inputs:
  backend_path: "F:/project/backend-spring"
  output_dir:   "F:/project/UI/mid/API/out"
  mode:         "engine"
  base_url:     "http://localhost:8080"
```

### 模式 B：增量跑（Git commit 范围）

```
inputs:
  backend_path:    "F:/project/backend-spring"
  output_dir:      "F:/project/UI/mid/API/out"
  git_diff_range:  "HEAD~1..HEAD"
  mode:            "engine"
  base_url:        "http://localhost:8080"
```

impact-analyzer 会额外产出 `diff_report.json` 和 `change_impact.json`，modeler 做 Breaking Change 感知，negative-modeler 做变更传递影响回归链路。

### 模式 C：已有 api_registry.json，跳过 detect

```
inputs:
  backend_path: "F:/project/backend-spring"
  output_dir:   "F:/project/UI/mid/API/out"
  skip_steps:   ["detect"]          # 直接用 out/api_registry.json
  mode:         "engine"
  base_url:     "http://localhost:8080"
```

### 模式 D：只建模不执行

```
inputs:
  backend_path: "F:/project/backend-spring"
  output_dir:   "F:/project/UI/mid/API/out"
  skip_steps:   ["execute"]
```

## 版本演进

| 版本 | 核心变化 |
|---|---|
| **v1.0** | 首次引入：workflow.yaml 编排 5 Skill，共享配置注入，跳过条件，EC 传递 |
