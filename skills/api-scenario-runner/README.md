# api-scenario-runner v0.6.0

场景 YAML 执行（engine 模式）+ Java TestNG 代码生成（codegen 模式）。

## 职责
- **engine**：Python `requests` 冒烟执行，产出 `execution_report.json` / `coverage_report.json`
- **codegen**：场景 YAML → 可编译 Java TestNG 工程（`pom.xml` + `testng.xml` + `*Scenario.java` + `*Step.java` + `BaseTest.java` + `AuthHelper.java` + `DbHelper.java` + 接口层 `api/*.java`）
- 后端可插拔（`codegen/backends/restassured_testng/`）

## 用法
```bash
# engine 执行
python scripts/engine_runner.py ./out/modeler/scenarios ./out/neg_modeler/scenarios \
    --base-url http://localhost:8080 --output ./out/engine \
    [--db-config ./db.yaml] [--registry ./out/detector/api_registry.json]

# codegen 生成（默认 layered：接口层 + 场景层，单工程共享接口层）
python scripts/codegen_runner.py --scenario ./out/modeler/scenarios \
    --framework restassured_testng --output ./out/codegen \
    --package com.example.api --group-id com.example --artifact-id api-tests \
    [--layout layered]

# codegen 生成（flat：与旧版逐字节一致，每场景内联请求）
python scripts/codegen_runner.py --scenario ./out/modeler/scenarios \
    --framework restassured_testng --output ./out/codegen \
    --package com.example.api --group-id com.example --artifact-id api-tests \
    --layout flat
```

### 参数
| 参数 | 说明 |
|---|---|
| `--base-url` | 被测服务地址 |
| `--db-config` | DB 配置 yaml（可选，缺失时 DB 断言降级） |
| `--registry` | `api_registry.json`（schema 断言对账） |
| `--coverage-baseline` | N28 增量覆盖率基线（上一轮 `coverage_report.json`） |
| `--rerun-failed` | L1 只重跑上一轮 `execution_report.json` 中失败的场景；上一轮通过场景以 `stale` 结转合并 |
| `--hermetic-check` | N20 先桩后真：实连前做用例结构自检，未通过则跳过该场景 |
| `--hermetic-stubs` | N20 桩响应 JSON（`{step_name: {code, body}}`），提供时额外比对断言值 |
| `--state-path` | 失败治理状态文件（N2 状态机 + N5/N12 已知问题共存） |
| `--llm-usage` | N22 LLM 调用明细 JSON（`[{call_id,purpose,input_tokens,output_tokens,latency_ms}]`） |
| `--llm-price-input` / `--llm-price-output` | N22 token 单价（每 1K，默认 0 不虚增成本） |
| `--framework` | 代码生成后端（`restassured_testng`） |
| `--layout` | codegen 代码布局：`layered`=接口层+场景层单工程（默认）/ `flat`=每场景内联请求（旧行为） |
| `--output` | 输出目录 |

## 先桩后真（N20 接入规范）

新接口按「结构自检 → 实连验证」两步接入，避免"用例结构错"被误判为业务缺陷：

```bash
# 1. 结构自检（不实连）：断言字段可解析、path/method/body 形状合法
python scripts/engine_runner.py ./scenarios --base-url http://localhost:8080 \
    --output ./out/engine --hermetic-check [--hermetic-stubs ./stubs.json]

# 2. 桩绿后再实连（去掉 --hermetic-check 正常执行）
```

- 断言契约以 runner 的 `assertions` dict 为准（`status_code` / `jsonpath[]` / `header[]` / `schema`），历史 list 写法同样兼容。
- 未提供 `--hermetic-stubs` 时只做结构自检，不拿缺省 200 否定合法的 201/204 期望；提供桩响应时才比对状态码/JSONPath 命中。
- 自检失败按"用例结构问题"处理：不实连、退出码 3，结果写入 `execution_audit.json` 与 `execution_report.json` 的 `hermetic`。

## 已知问题知识库（N5/N12）

先 draft 登记、人工确认后 published；命中 published 的失败在 runner 中直接归 `known_issue`（观察项，不计缺陷）。管理入口：

```bash
python scripts/known_issues.py --state ./out/engine/failure_state.json \
    add --api-id "GET /api/orders/{param}" --category real_bug --description "分页越界" [--publish]
python scripts/known_issues.py --state ./out/engine/failure_state.json publish KI-xxxxxxxx
python scripts/known_issues.py --state ./out/engine/failure_state.json list [--include-draft]
```

报告 `known_issues` 只输出 published；draft 不参与匹配、不外泄。

## LLM 两层成本账（N22）

- `--llm-usage` 载入上游调用明细，报告输出 `llm_usage`（聚合：calls/tokens/成本/by_purpose）与 `llm_detail`（逐次调用），两账分离。
- 演进闭环（`--evolution`）的 `cost_budget` 会把本账 `estimated_cost` 作为初始成本计入停轮条件4。
- 未提供明细时两字段为空，不虚标成本。

## 属性探索（N15，可选独立步骤）

```bash
python scripts/property_explore.py --scenarios ./out/modeler/scenarios \
    --output ./out/modeler/scenarios/regression/property --max-variants 3
```

- 零依赖边界值（0 / -1 / 超大值 / 空串等）；安装 Hypothesis 后可加 `--use-hypothesis`。
- 变体标 `scenario_type: regression` + `property_variant`，断言降级为可接受状态码集合、`evidence_kind: inference`，失败只记推断告警。
- 默认只变异 GET/HEAD（`--include-writes` 才处理写接口），并跳过已带 `property_variant` 标记的场景。

## 结论回执态（N16）
- 每个 step 输出 `verification_status`：`verified` / `not_verified`（真实执行但零有效断言）/ `not_executed`。
- 场景输出 `verification_receipt`；当所有执行步骤都无有效断言时，`final_status` 为 `not_verified`（既非通过也非失败），防止"无断言即通过"的假绿灯。

## 场景执行增强（N25~N28）

- **N25 数据构造三档**：场景 `fixtures[]` 显式分档 —— `A` 构造数据（`strategy` 生成，现用现弃）/ `B` 真实数据（`query` 只读 SELECT）/ `C` 可复用数据（`value` 预置）；执行前统一求值写入变量池。required fixture 未解析时，消费该变量的 step 标 `dependency_skipped`，不计缺陷。执行明细见报告 `fixtures`。
- **N26 步骤 DAG**：`steps[].depends_on` 声明前置 step；上游未通过（failed/skipped/blocked/error/plan）时下游级联跳过并标 `dependency_skipped`，见报告 `dependency_graph`。
- **N27 结论可信度三问**：报告新增 `confidence` —— `verified_what`（接口/步骤/断言）、`actually_executed`（skipped/blocked/error/plan 不算执行）、`reviewable`（证据链可复核）；全场景无真实执行时不再给出 passed。
- **N28 增量覆盖率**：`coverage_report.json` 新增 `normalization`（分子分母口径）与 `incremental`（相对基线未覆盖集的新增覆盖率），随 `--coverage-baseline` 启用。

## 结转与可信度（L1 / L2）

### L1 失败重跑的 stale 结转
```bash
python scripts/engine_runner.py ./scenarios --base-url http://localhost:8080 \
    --output ./out/engine --rerun-failed ./out/engine/execution_report.json
```
- 上一轮**通过**的场景被合并进本轮报告，但标 `stale: true` + `carried_from`（来源报告名 + generated_at），不计入本轮 `current` 通过率；本轮真实执行的场景标 `stale: false`。
- 报告 `rerun_merged` 扩展为 `rerun_scenarios` / `carried_scenarios` / `merged_total` / `current_pass_rate` / `carried_pass_rate`，顶层新增 `stale_scenario_count`，避免「用旧通过凑高本轮通过率」的假绿灯。
- 不传 `--rerun-failed` 时行为与旧版字节级一致（无 stale 标记、无合并）。

### L2 配置内容指纹与趋势漂移
- `execution_report` 新增 `config_fingerprint`（scenarios 目录 / registry 文件 / known_issues published 集合 / business_knowledge 的 sha256 前 16 位），快照 `config.fingerprints` 同步留档；任一哈希失败降级为 `null`，不影响主报告。
- 指纹同时记录运行环境：`base_url`、`python_version`、`tool_version`（SKILL.md 版本）、`git_head`；跨环境/跨版本运行不再被误判为质量波动。
- 趋势聚合报告（`report_aggregator.py`）新增 `config_drift`：相邻两轮指纹不一致即 `detected: true`，并列出变更字段，提示「两轮数据不可直接比较」。
- 自愈动作 `reseed_data` 在 Java 后端与 Python 一致标记为 `unsupported` 并中断自愈，避免把「未真正重置数据」误报为已自愈。

## 待人工确认队列（L4）
```bash
python scripts/review_queue.py \
    --execution-report ./out/engine/execution_report.json \
    --failure-state ./out/engine/failure_state.json \
    --diagnosis-report ./out/engine/diagnosis_report.json \
    --business-knowledge ./out/detector/business_knowledge.json \
    --output ./out/engine [--low-confidence 0.6] [--no-markdown]
```
- 只读聚合 5 类待人工确认项：`known_issue_draft`（draft 已知问题）/ `business_knowledge_candidate`（机器候选业务知识）/ `business_knowledge_pending`（业务知识待确认）/ `diagnosis_low_confidence`（低于 `--low-confidence` 的诊断假设）/ `flaky_cluster`（flaky_watch / quarantined 簇）。
- 输出 `review_queue.json` + `review_queue.md`，**不自动决策**，只把需要人看的项集中呈现。
- orchestrator 默认开启（`--no-review-queue` 关闭），失败无感，不阻断流水线。

## 单文件 HTML 报告（L6）
```bash
python scripts/html_report.py --input-dir ./out [--runner-dir ./out/engine] [--output ./out/report.html]
```
- 把 execution / coverage / trend / health / review_queue 渲染为**自包含单文件 HTML**（内联 CSS，无 JS、无外链），缺失的输入自动跳过；含 stale / rerun_merged 横幅。
- orchestrator 仅在 `--html-report` 显式开启时生成，纯展示层，失败无感。

## 依赖
engine 模式：`PyYAML`、`requests`、`jsonschema`。
可选：`PyMySQL` / `psycopg2-binary`（DB 断言）。
codegen 模式：`PyYAML`。

## 输出（engine）
- `execution_report.json`：逐步骤执行报告
- `coverage_report.json`：接口覆盖率

## 输出（codegen）
- `pom.xml` + `testng.xml` + Java 源码（可 `mvn test` 直接编译执行）
- `src/test/java/**/api/Api.java`：接口层统一 HTTP 发送器（layered 布局，唯一构建 `RequestSpecification` 的地方）
- `src/test/java/**/api/*Api.java`：每接口一处定义（layered 布局，按 `/api/` 下模块分组）
- `reports/<scenario_id>_plan.json`：步骤级计划（`test_method → api_id` 映射，status=PLANNED）
