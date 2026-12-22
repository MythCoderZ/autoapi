---
name: api-scenario-runner
description: |
  双模式 API 场景执行引擎：engine 直接跑 yaml（快速冒烟）/ codegen 生成 Java + TestNG 代码（纳入 CI）。
  v5 瘦身：SKILL.md 只保留核心定位 + 双模式 + Evidence Contract 规则，详细能力见子 patterns 文件。
inputs:
  - name: scenario_path
    required: true
    description: 单个 scenario yaml 或目录
  - name: runner_mode
    required: false
    description: "engine"（直接跑 yaml）/ "codegen"（生成 Java 测试代码）
  - name: framework
    required: false
    description: >
      codegen 模式专用。选择 Java 测试框架后端。
      可选值由 codegen/backends/*/backend.yaml 动态发现。
      当前内置：restassured_testng（默认）。
      替换公司规范只需新建 codegen/backends/<你的framework_id>/ 目录。
  - name: base_url
    required: true
    description: 被测服务基础 URL
  - name: db_config
    required: false
    description: DB 连接配置（仅当 scenario 有 db_asserts 时需要）
  - name: output_dir
    required: true
    description: 执行报告输出目录
  - name: layout
    required: false
    description: >
      codegen 模式专用。代码布局：layered=接口层+场景层单工程（默认）；
      flat=每场景内联请求（旧行为，产物与改造前逐字节一致）。
outputs:
  - path: execution_report.json
    description: 每个角色 × 每个场景 × 每次执行报告
  - path: coverage_report.json
    description: 接口维度覆盖率汇总（generated / passed / unverified 三态 + 未覆盖原因）。DB 断言结果不在本文件聚合，见 execution_report 的 db_results / data_evidence
  - path: execution_audit.json
    description: Evidence Contract 执行时审计
  - path: src/test/java/*Scenario.java（codegen 模式）
    description: Java + TestNG 测试类
  - path: src/test/java/api/*.java（codegen 模式 layered 布局）
    description: 接口层（Api.java 统一发送器 + <Module>Api.java 每接口一处定义）
version: "5.0"
---

# api-scenario-runner v5

## 定位

**scenario yaml → 执行** 的双模式引擎。engine 模式秒级冒烟，codegen 模式生成 Java + TestNG 纳入 CI。

## 双模式架构

| 模式 | 适用场景 | 技术栈 |
|------|---------|--------|
| **engine** | 本地冒烟、临时验证、CI 轻量阶段 | Python requests |
| **codegen** | 正式 CI pipeline | Java + 可插拔框架后端（默认 RestAssured + TestNG） |

> **functional 模式**：`scenarios/functional/*.yaml` 与 `scenarios/main/*.yaml` 格式完全一致，runner 不感知场景来源，直接按双模式架构执行

## Evidence Contract 规则（四色消费）

| 颜色 | runner 行为 |
|------|------------|
| ✅ `fact` | 作为断言条件、请求参数合法输入 |
| ⚠️ `inference` | 不作为断言条件（编排顺序参考）。失败 → 不自动修复 expected |
| 📋 `plan` | **跳过执行**，写入 execution_report "PLAN_ONLY" |
| 🔨 `execution` | runner 自己产生，所有执行记录标记此颜色 |

**安全边界**：永远不把 inference 的 expected 值当作真相。

## 执行流程

```
0. EC 审计（plan 跳过 / inference 标记）
1. Schema 校验
2. 启动前预检（auth_ref / ${var} / 安全红线）
3. setup：api_double_check + db_cleanup_before
4. prep 阶段：依赖准备链（register/login → create FK 资源）；失败则主链路 SKIPPED_PREP_FAILED
5. Role 迭代：steps 主链路（旧版 teardown 语义保留）
6. cleanup 阶段：反向依赖清理链（失败默认影响结论，见「数据与清洗门禁」）
7. teardown：db_cleanup_after（仅 DELETE/UPDATE + 必须 WHERE）
8. 每步：变量硬校验 → 请求 → assertions → extract(required) → db_asserts → Repair Agent
9. 产出 execution_report + execution_audit + coverage_report
```

**依赖链硬校验**：`${var}` 未解析时**不发送请求**，直接标记 `dependency_unresolved`；
必需 extract 失败标记 `dependency_extract_failed`。两者都属于"串联问题"，不应误判为接口 bug。

**数据与清洗门禁（R1/R2，验收口径 2）**：

- `db_asserts` 默认必须锚定本次链路：有效 `anchor`（上游 producer 主键/时间窗），或自定义 `query` 带 `query_params` / `${ctx:...}` 链路引用。未锚定属弱证据，按 fail closed 记 `unavailable`（不计入通过，step 降级 `not_verified`），并在 `preflight_lint.json` 报 `db_assert_missing_anchor` error。逃生口 `--allow-unanchored-db-asserts`（编排层同名参数）恢复旧弱证据口径。
- cleanup 步骤失败或 `db_cleanup_after` 执行失败（安全红线拒绝/执行异常）默认把「通过类」结论改判 `cleanup_failed`，`summary.cleanup_blocking=True`、`cleanup_failed_scenarios` 计入聚合报告，退出码非 0；已有业务缺陷结论不被掩盖。逃生口 `--allow-cleanup-failure` 降级为 advisory。仅 `skipped`（未配库/空 SQL）记 `summary.cleanup_skipped`，不误杀未配库项目。

**观察项门禁（N3，验收口径 1）**：场景结论 `passed_with_skips` / `observed_scenarios>0` 时，独立 runner 默认也返回 1 并写 `execution_audit.json.observation_blocked`，与编排层 `gate_decision` 同口径；`--allow-observations` 是两处共用的显式降级口（默认严格）。

## codegen 路径的步骤级报告

`codegen_runner.py` 现在会为每个场景额外生成 `<output>/reports/<scenario_id>_plan.json`
（含 `test_method → api_id` 映射，status=PLANNED）。用 Maven 跑完后回填真实结果：

```bash
python scripts/surefire_to_report.py \
  --plan <gen>/reports \
  --surefire <gen>/target/surefire-reports \
  --output <gen>/reports
```

产物 `<scenario_id>_report.json` 与 engine 的 execution_report 同构
（steps[].api_id/status/failure_classification），pipeline 的 `step_feedback` 可直接消费，
因此 codegen 路径不再让"反馈闭环"恒为空。pipeline 在 codegen 模式下也会自动扫描并回填
已存在的 `target/surefire-reports`。

## 能力索引（详见子文件）

| 能力 | 位置 |
|------|------|
| JSON Schema 校验 | `api-scenario-modeler/schemas/scenario_yaml.schema.json`（共享） |
| 变量池 + `${var}` | engine 内置 / codegen `resolveVars()` |
| 依赖验证 / 资源池 / 证据梯度 | `patterns/dependency-verification.md` |
| L5 边执行验证（opt-in） | `scripts/probe_edges.py`（三态写回 `odg_probed.json`） |
| 四种鉴权 | `patterns/auth-injection.md` |
| 两种 retry | `patterns/retry-semantics.md` |
| 断言类型矩阵 | `patterns/assertion-types.md` |
| Repair Agent | `patterns/error-matrix.md` |
| 启动前预检 | `patterns/security.md` |
| EC 审计规则 | `patterns/evidence-contract-audit.md` |
| Codegen 后端（可插拔） | `codegen/backends/*/backend.yaml` + `codegen/backends/*/templates/` |

## 模块索引

```
api-scenario-runner/
├── SKILL.md                              ← 本文件
├── schemas/
│   ├── execution_report.schema.json
│   └── coverage_report.schema.json
├── codegen/                              ← codegen 模式：可插拔 Java 框架后端
│   └── backends/
│       ├── restassured_testng/           ← 当前默认后端（active）
│       │   ├── backend.yaml               ← 框架元数据（framework_id / 依赖 / 入口模板映射）
│       │   └── templates/
│       │       ├── pom.xml.tpl
│       │       ├── testng.xml.tpl
│       │       ├── BaseTest.java.tpl
│       │       ├── AuthHelper.java.tpl
│       │       ├── DbHelper.java.tpl
│       │       ├── Api.java.tpl            ← 接口层统一 HTTP 发送器（layered 布局）
│       │       ├── api_class.java.tpl      ← 接口层 <Module>Api 类骨架（layered）
│       │       ├── api_method.java.tpl     ← 接口层单接口方法（layered）
│       │       ├── testng_scenario.java.tpl
│       │       └── testng_step.java.tpl
│       └── _java_backend_template/        ← 空白模板：复制此目录新建后端
│           └── backend.yaml.tpl
├── patterns/
│   ├── assertion-types.md
│   ├── auth-injection.md
│   ├── dependency-verification.md
│   ├── retry-semantics.md
│   ├── error-matrix.md
│   ├── security.md
│   └── evidence-contract-audit.md
├── scripts/
│   ├── engine_runner.py                  ← engine 模式（Python requests）执行引擎
│   ├── verify_artifacts.py               ← 产出物内容真实性门禁（降级/空断言/引用行号/必备字段/报告自洽/规则追溯）
│   └── schema_validator.py               ← scenario yaml JSON Schema 硬校验
└── examples/
    └── sample_execution_report.json
```

## 上下游协作

```
Impact-Analyzer ──► odg.json ──────────┐
Modeler ──► scenarios/*.yaml ──────────┤──► Runner ──► execution_report.json
Negative-Modeler ──► *_negative.yaml ──┘            ──► coverage_report.json
                                                     ──► execution_audit.json
```

## 版本演进

| 版本 | 核心变化 |
|------|----------|
| v1-v3 | HTTP 请求 → DB 断言 → 双模式 |
| v4 | Evidence Contract 四色消费 |
| **v5** | **SKILL.md 瘦身：核心规则留主文件，详细能力下沉 patterns/** |
| **v5.1** | **串联准确性：prep/cleanup 三段式执行、未解析变量预检、必需 extract 校验、Location/Header 提取、api_id 反馈闭环** |
| **v5.2** | **codegen 三段式落地（prep/steps/cleanup 用 dependsOnMethods 串行）+ L5 探针 `probe_edges.py`（verified/rejected/unverified 三态写回 ODG）** |
