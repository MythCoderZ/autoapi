# API 自动化测试流水线（源码级 · 零手写用例）

自动完成接口检测 → 影响分析 → 场景建模（正向/负向）→ 测试执行/代码生成 → 覆盖率报告，**无需手写任何测试用例**。生成产物可直接编译为 Java TestNG 工程，供 CI 执行。

## 架构

```
detector ──→ impact-analyzer ──┬──→ modeler ──────────┐
(源码→接口知识库)   (调用图/影响分析)  │     └──→ neg_modeler ───────┼──→ runner ──→ reports
                              │                          │     (engine 执行 / codegen 生成)
                              └──────────────────────────┘
         ▲
analyze-change-test-scope ──► change_context.json ──► impact-analyzer（change_driven 定向）
(Git 变更影响分析，开源引入)
```


| 子项目                          | 职责                                                                                                                    | 版本  |
| ------------------------------- | ----------------------------------------------------------------------------------------------------------------------- | ----- |
| `api-interface-detector`        | Spring Boot 源码 →`api_registry.json` 接口知识库（Controller/Service/Repository、Entity、鉴权、约束提取、OpenAPI 3.0） | 0.5.0 |
| `api-impact-analyzer`           | 接口变更影响分析（ODG 调用图、breaking 判定、N1~N8 负向规则匹配、前端调用链交叉验证）                                   | 0.4.0 |
| `api-scenario-modeler`          | `enriched_registry.json` + `odg.json` → 正向场景 YAML（主链路/异常/Pairwise/functional）                               | 0.4.0 |
| `api-negative-scenario-modeler` | `enriched_registry.json` + `odg.json` → 负向/回归场景 YAML（N1~N8 错误/边界/鉴权/回归传播）                            | 0.4.0 |
| `api-scenario-runner`           | 场景执行（engine 模式，Python requests）+ Java TestNG 代码生成（codegen 模式）                                          | 0.6.0 |
| `api-test-pipeline`             | 全链路编排（detector → analyzer → modeler ‖ neg_modeler → runner）+ 依赖就绪`bootstrap.py`                          | 0.5.0 |
| `analyze-change-test-scope`     | Git 变更影响分析（开源引入，`change_context.json` 供 change_driven 定向）                                               | —    |
| `project/mid-test-app`          | Spring Boot 被测示例应用 +`docker-compose` MySQL + 流水线产物示例                                                       | —    |

> 各子项目均为独立 Python 包，版本号对齐各自 `pyproject.toml`。

## 依赖管理与安装

各子项目的运行时依赖声明在各自 `pyproject.toml`（下界约束）；CI/可复现环境用 `api-test-pipeline/constraints.txt` 锁定已验证版本（`pip install -c constraints.txt ...`）。统一校验/自动安装入口为 `api-test-pipeline/bootstrap.py`（P0-B：缺失依赖**默认自动安装**，安装失败才报错；CI/生产可用 `--no-auto-install` 关闭静默安装）。

```bash
# 核心（所有子项目通用）
pip install PyYAML

# 执行器模式（发起 HTTP / schema 断言）
pip install requests jsonschema

# 可选：tree-sitter 快速词法扫描（缺失时降级为正则扫描）
pip install tree-sitter tree-sitter-java

# 可选：DB 断言（按被测项目实际使用，至少装其一）
pip install PyMySQL psycopg2-binary
```

或统一走编排层的环境就绪校验：

```bash
cd api-test-pipeline
python bootstrap.py --http --db --optional tree_sitter tree_sitter_java   # 缺失自动安装
python bootstrap.py --http --no-auto-install                              # CI/生产：仅校验并报错
```

## 快速开始

### 1. 全链路编排（推荐）

```bash
cd api-test-pipeline
python scripts/orchestrator.py \
    --pipeline change_driven \
    --repo-path F:\git\my-backend \
    --branch feature/x \
    --runner engine \
    --base-url http://localhost:8080 \
    --output ./pipeline_output
```

常用参数：

- `--pipeline`：`change_driven` / `functional` / `full`
- `--runner`：`engine`（Python requests 冒烟执行）/ `codegen`（生成 Java TestNG 工程）
- `--focus`：定向 glob（逗号分隔）。change_driven 下**只收窄变更影响选择**（过滤参与分析的 changed_files），registry 仍全量扫描，保证 Service-only 变更的间接影响传播不断裂；其他模式透传 detector 缩小扫描范围。
- `--frontend`：前端项目路径（逗号分隔），做 axios/fetch 调用链交叉验证（P1-2）
- `--user-stories`：functional 模式的功能案例描述文件
- `--codegen-framework`：codegen 后端（默认 `restassured_testng`，可插拔）
- `--skip-detector` / `--skip-analyzer`：复用上次产物跳过前置阶段
- `--allow-checkout`：允许切换分支（默认只读校验，CI 不在流水线内 checkout/pull）
- `--no-auto-install`：缺失依赖不自动 `pip install`（CI/生产推荐）
- `--git-diff-policy`：变更范围不可用时的策略，`fail`（默认，fail closed）/ `allow_full`
- `--flow-chains` / `--flow-data` / `--samples` / `--flow-db` / `--trial-env`：流程资产接入
- `--flow-publish`：`draft`（默认）/ `auto`；`confirmed: true` 的人工链始终发布进主回归

### 2. 单独运行某个阶段

```bash
# 接口检测
python api-interface-detector/scripts/detector.py --backend F:\git\my-backend --output ./out/detector

# 影响分析
python api-impact-analyzer/scripts/analyzer.py --registry ./out/detector/api_registry.json --output ./out/analyzer

# 场景生成（正向 + 负向）
python api-scenario-modeler/scripts/modeler.py --registry ./out/analyzer/enriched_registry.json --odg ./out/analyzer/odg.json --output ./out/modeler
python api-negative-scenario-modeler/scripts/neg_modeler.py --registry ./out/analyzer/enriched_registry.json --odg ./out/analyzer/odg.json --output ./out/neg_modeler

# 执行（engine）
python api-scenario-runner/scripts/engine_runner.py ./out/modeler/scenarios ./out/neg_modeler/scenarios --base-url http://localhost:8080 --output ./out/engine

# 生成 Java TestNG 工程（codegen）
python api-scenario-runner/scripts/codegen_runner.py --scenario ./out/modeler/scenarios --framework restassured_testng --output ./out/codegen
# 产物分「接口层 + 场景层」：api/Api.java 统一发送器 + api/*Api.java 每接口一处定义，
# 场景类只做变量/断言/提取/DB 校验，HTTP 细节收敛到接口层（--layout flat 可回退旧内联布局）
```

## 各 Skill 触发方式

> **如何触发**：直接对 Agent 用自然语言描述需求即可，无需关心底层脚本。Agent 会读取各子项目 `SKILL.md` 的 `description` 做语义匹配，命中对应 skill 后自动按 `inputs` 声明收集参数并执行。下面按 skill 说明"怎么说能命中 + 必须提供哪些信息"。

### 各 Skill 的自然语言触发描述与所需参数

> **必填**参数缺失时 skill 无法正常加载，需在描述中明确给出；**可选**参数不提及则走默认行为。

#### 1. 接口检测 `api-interface-detector`

**怎么描述触发**：让 Agent 从后端源码提取接口知识库。

> 例："把这个 Spring Boot 项目的接口、数据库操作、表结构和鉴权规则都提取出来" / "扫描这个仓库的接口，顺便结合前端代码做调用链交叉验证"


| 参数            | 必填 | 说明                                                                                 |
| --------------- | ---- | ------------------------------------------------------------------------------------ |
| `backend_path`  | 是   | Spring Boot 后端项目根目录路径                                                       |
| `output_dir`    | 是   | 知识库产物输出目录                                                                   |
| `frontend_path` | 否   | 前端项目路径，提供后做 axios/fetch 调用链交叉验证                                    |
| `focus_files`   | 否   | 变更驱动模式：定向扫描的文件 glob/路径列表，只扫这些文件的 Controller/Service/Entity |

> **注意**：`functional` 模式下不要传 `focus_files`——全量扫描，modeler 需要完整知识库挑选 API 子集。

#### 2. 影响分析 / 调用图 `api-impact-analyzer`

**怎么描述触发**：基于接口知识库构建调用图和影响范围。

> 例："从刚才的接口知识库构建调用依赖图，并分析这次变更影响了哪些接口" / "对接口做增量对比，找出破坏性变更"


| 参数                  | 必填 | 说明                                                                                       |
| --------------------- | ---- | ------------------------------------------------------------------------------------------ |
| `registry_path`       | 是   | 上一步 detector 产出的`api_registry.json` 路径                                             |
| `output_dir`          | 是   | 产物输出目录                                                                               |
| `prev_registry`       | 否   | 上次扫描的 registry，提供后做增量 Drift/Breaking Change 检测                               |
| `git_diff_range`      | 否   | 变更驱动 raw 模式：Git commit range（如`HEAD~3..HEAD`），内部自动解析 diff                 |
| `change_context_path` | 否   | 变更驱动 structured 模式：`change_context.json` 路径，提供后跳过 git diff 解析，扫描更精准 |
| `repository_path`     | 否   | 仓库路径，执行 git 命令需要；默认 = detector 的 backend_path                               |

#### 3. 正向场景建模 `api-scenario-modeler`

**怎么描述触发**：生成正常业务链路的测试场景。

> 例："基于调用图生成正向主链路测试场景" / "根据这些用户故事生成对应的功能测试场景" / "把这个接口组按 CRUD 五步法生成场景"


| 参数                     | 必填 | 说明                                                                                                                          |
| ------------------------ | ---- | ----------------------------------------------------------------------------------------------------------------------------- |
| `enriched_registry_path` | 是   | impact-analyzer 产出的 enriched_registry.json                                                                                 |
| `odg_path`               | 是   | impact-analyzer 产出的 odg.json                                                                                               |
| `output_dir`             | 是   | 场景 yaml 输出目录                                                                                                            |
| `user_stories`           | 否   | **functional 模式**：用户故事文件（YAML/JSON）或内联列表，每条含 `{id, title, steps:[{action,entity,expectation}], priority}` |
| `focus_apis`             | 否   | **change_driven 模式**：定向建模接口 id 列表或 glob；不传且有 change_context 时自动推导                                       |
| `modeling_strategy`      | 否   | `auto`（默认，按有无 user_stories/focus_apis 自动选）/ `odg_topology`（full 模式）/ `functional_binding`（functional 模式）   |
| `diff_report_path`       | 否   | impact-analyzer 的 diff_report.json，Breaking Change 感知                                                                     |
| `change_context_path`    | 否   | 变更驱动推导源                                                                                                                |
| `template_mode`          | 否   | `crud` / `all` / `custom`                                                                                                     |

#### 4. 负向场景注入 `api-negative-scenario-modeler`

**怎么描述触发**：生成异常/非法输入的测试场景。

> 例："给这些接口生成负向测试场景" / "按调用图补上变更回归链路" / "把非法输入、未授权、依赖缺失这些异常案例都覆盖上"


| 参数                     | 必填 | 说明                                                           |
| ------------------------ | ---- | -------------------------------------------------------------- |
| `enriched_registry_path` | 是   | 含 negative_scenarios 的 enriched_registry.json                |
| `odg_path`               | 是   | 含 lightweight_call_graph 的 odg.json                          |
| `output_dir`             | 是   | 场景输出目录                                                   |
| `base_scenarios_dir`     | 否   | 已有正向场景目录，负向 step 注入到其末尾                       |
| `focus_apis`             | 否   | 变更驱动：定向注入接口列表；不传且有 change_context 时自动推导 |
| `change_context_path`    | 否   | 变更驱动推导源，lightweight_call_graph 可补充调用图            |

#### 5. 场景执行 `api-scenario-runner`

**怎么描述触发**：跑场景或直接生成可纳入 CI 的测试代码。

> 例："用这些场景对服务做冒烟执行" / "把这些场景生成成 Java TestNG 测试代码，纳入 CI" / "生成符合我们公司规范的测试工程"


| 参数            | 必填 | 说明                                                                                                                                                                                    |
| --------------- | ---- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `scenario_path` | 是   | 场景 yaml 文件路径或目录                                                                                                                                                                |
| `base_url`      | 是   | 被测服务基础 URL                                                                                                                                                                        |
| `output_dir`    | 是   | 执行报告/生成代码输出目录                                                                                                                                                               |
| `runner_mode`   | 否   | `engine`（直接跑 yaml，快速冒烟）/ `codegen`（生成 Java 测试代码）                                                                                                                      |
| `framework`     | 否   | codegen 专用：Java 框架后端 id，由`codegen/backends/*/backend.yaml` 动态发现；当前内置 `restassured_testng`。**要套用公司规范时，新建 `codegen/backends/<你的framework_id>/` 目录即可** |
| `db_config`     | 否   | DB 连接配置，仅当场景含 db_asserts 时需要                                                                                                                                               |

#### 6. 变更范围分析 `analyze-change-test-scope`

**怎么描述触发**：让 Agent 分析一次 Git 变更影响哪些接口。

> 例："分析这次提交影响了哪些接口" / "对比 main 和 feature/x 的变更，输出影响范围" / "这个 PR 需要测哪些接口"

> 本 skill 的 SKILL.md 未用 `inputs:` 声明参数，而是以自然语言约定方式触发。Agent 会从你的描述中提取以下信息：


| 信息     | 必填 | 说明                                                                                     |
| -------- | ---- | ---------------------------------------------------------------------------------------- |
| 仓库路径 | 是   | Git 仓库所在位置                                                                         |
| 变更来源 | 否   | 默认分析已暂存+未暂存的变更；可指定"已暂存变更"/"某个 commit"/"某范围"/"PR"              |
| 需求文档 | 否   | 提供后走**需求对齐模式**（对照需求与实现找缺失/冲突/多余）；不提供则走**仅变更分析模式** |

#### 7. 一键全链路 `api-test-pipeline`

**怎么描述触发**：让 Agent 走完整流水线。这是**唯一单一入口点**——只需描述需求和后端路径，其余参数由流水线自动拆解注入到 5 个底层 skill。

> 例："对这个分支做变更驱动的接口测试" / "按用户故事生成并执行测试" / "对全仓库做接口测试回归"


| 参数             | 必填 | 说明                                                                       |
| ---------------- | ---- | -------------------------------------------------------------------------- |
| `backend_path`   | 是   | Spring Boot 后端项目根目录（自动注入 detector/impact 的`repository_path`） |
| `output_dir`     | 是   | 流水线所有产出的根目录（自动注入全部 5 个 skill）                          |
| `mode`           | 否   | `engine`（默认，Python 冒烟）/ `codegen`（生成 Java 工程）                 |
| `frontend_path`  | 否   | 前端项目路径（注入 detector 做调用链交叉验证）                             |
| `base_url`       | 否   | 被测服务基础 URL（注入 runner）                                            |
| `git_diff_range` | 否   | Git commit range，开启 impact-analyzer 的增量 diff_report                  |
| `skip_steps`     | 否   | 跳过哪些 step，如`['detect','impact']`；断点续跑用                         |
| `user_stories`   | 否   | functional 模式的用户故事文件                                              |

> **注入关系**：`output_dir` 同时注入 5 个 skill；`backend_path` 注入 detector 和 impact 的 `repository_path`；`mode`/`base_url` 注入 runner。详见 [api-test-pipeline/SKILL.md](file:///f:/project/UI/mid/API/api-test-pipeline/SKILL.md)。

### 触发速查（一句话怎么问）


| 你的需求                      | 对 Agent 这样描述                                               |
| ----------------------------- | --------------------------------------------------------------- |
| 有 Git 变更、只想测受影响接口 | "对这个分支的变更做接口测试，只测受影响的接口"                  |
| 有用户故事、生成功能级场景    | "按这些用户故事生成并执行测试"                                  |
| 全量回归                      | "对这个仓库做全量接口测试"                                      |
| 只看变更影响范围              | "分析这次变更影响了哪些接口"                                    |
| 只要 Java 测试代码            | "把这些场景生成 Java TestNG 测试工程"                           |
| 套用公司测试规范              | "用`<你的framework_id>` 后端生成代码"（需先建好 backends 目录） |

## 流水线模式


| 模式            | 触发          | 流程                                                                                                                     |
| --------------- | ------------- | ------------------------------------------------------------------------------------------------------------------------ |
| `change_driven` | git 分支/diff | git diff → detector（定向 focus_files）→ analyzer（structured change_context）→ modeler(auto) + neg_modeler → runner |
| `functional`    | 用户故事      | user_stories → detector（全量）→ analyzer → modeler(functional_binding) + neg_modeler → runner                       |
| `full`          | 仓库          | detector（全量）→ analyzer → modeler(odg_topology) + neg_modeler → runner                                             |

## 核心机制详解（各阶段案例/场景怎么来的）

> 按流水线顺序回答"案例从哪来、怎么生成"。每个子阶段对应一个重点 skill，均标注实现位置。

### 1. 接口知识库：源码 → 接口（api-interface-detector）

检测器从 **Spring Boot 源码**识别接口，核心是 [java-annotations.md](file:///f:/project/UI/mid/API/api-interface-detector/patterns/java-annotations.md) 的注解规则库，按 `Controller → Service → Repository → Entity` 顺序递归下钻，7 步工作流：

1. **Step 0**：Evidence Contract 输入审计（known/missing/conflicting/stale 六类）
2. **Step 1**：扫描 `application.yml` → DB 类型/库名/端口
3. **Step 2 接口扫描**：匹配 `@RestController/@Controller` 类 + `@XxxMapping` 方法，path = 类级 `@RequestMapping` + 方法级拼接（归一化去双斜杠）；`focus_files` 定向时只扫匹配的 Controller，Service/Entity 递归 import 跟随
4. **Step 3 DB 操作推断**：Controller → Service → Repository 调用链，按 [repo-methods-to-ops.md](file:///f:/project/UI/mid/API/api-interface-detector/patterns/repo-methods-to-ops.md) 把方法名 DSL 映射为 INSERT/READ/UPDATE/DELETE（`findBy*`→READ、`save()`→INSERT、`deleteBy*`→DELETE、`@Modifying @Query`→按 SQL 关键字）
5. **Step 4 表结构 + FK**：`@Entity/@Table/@Column/@JoinColumn/@OneToMany` → 列定义 + `cross_table_deps` FK 链
6. **Step 5 鉴权**：`SecurityConfig + JwtAuthFilter` → permitAll 规则 + 受保护接口 + login/register 自动发现
7. **Step 6 OpenAPI**：registry → OpenAPI 3.0 spec；**Step 7**：完整性自检 + 存疑点上报

**输入来源识别**：`@RequestBody`→body_fields、`@PathVariable`→path_params、`@RequestParam`→query_params、`@RequestHeader/@CookieValue`→header/cookie；`@NotNull/@Size/@Min/@Pattern/@Email`→约束与必填。产出 `api_registry.json`（含 `interfaces[]`、`db.tables_touched`、`cross_table_deps`、`auth_flow`、`param_flows`）。

### 2. 接口调用图（ODG）：怎么构建（api-impact-analyzer）

调用图即 **Operation-Dependency Graph**，由 [analyzer.py](file:///f:/project/UI/mid/API/api-impact-analyzer/scripts/analyzer.py#L149) 的 `build_odg()` 构建。它不分析方法内部调用栈，而是**在接口粒度上**依据"谁的数据流向谁"推断依赖边，四类来源按优先级叠加：


| 边类型                | 来源                                              | 证据等级       | 构建方式                                                                                                                                                                                    |
| --------------------- | ------------------------------------------------- | -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `auth_required`       | detector 的`auth_flow`（login/register endpoint） | fact           | 对每个`auth_required=true` 接口，从 login 建一条指向它的边；register→login 再补一条 `auth_flow` 边                                                                                         |
| `param_match`         | `enriched_registry.param_flows`（字段名精确对应） | inference      | 上游 response 字段名 == 下游 request 参数名，直接连线（confidence 0.7）                                                                                                                     |
| `param_match`（补边） | P1-1 n-gram + 同义词规则引擎                      | inference/fact | 写接口(POST/PUT/DELETE) × 读接口(GET) 两两匹配，要求字段类型兼容 + 同义词/前缀相似命中，且**限定在同一 domain 或同一 controller 内**（防跨域误连），并排除 `parentId/pid` 等父节点引用字段 |
| `param_inferred`      | P2-1 语义兜底                                     | inference      | 仅当前两类都没命中时，同表/同 entity 的 producer→consumer 语义推断补边                                                                                                                     |

构建完后做 **拓扑排序**（Kahn 算法，`topological_order`），若成环则 `has_cycle=true`（后续由 modeler 走循环依赖处理）。产出 `odg.json`，字段：`nodes` / `edges{from,to,type,param,confidence,evidence_kind,source}` / `topological_order` / `has_cycle`。

> 关键：ODG 描述的是**接口间数据依赖**（谁需要谁的返回值/前置数据），不是 Java 方法调用图。这是它区别于普通代码调用图的核心。

### 3. 正向场景：主链路案例怎么来的（api-scenario-modeler）

正向场景 = 每个业务接口的正常调用路径。由 `api-scenario-modeler` 基于 ODG 依赖链生成，核心在 [deduction-rules.md](file:///f:/project/UI/mid/API/api-scenario-modeler/patterns/deduction-rules.md) 的 R1~R11 与 [dependency-preparation.md](file:///f:/project/UI/mid/API/api-scenario-modeler/patterns/dependency-preparation.md)。场景采用**三段式**结构：


| 段                | strategy             | 生成逻辑                                                   |
| ----------------- | -------------------- | ---------------------------------------------------------- |
| `prep`            | `dependency_chain`   | 从目标接口的 FK 字段递归向上解析 create 链，按拓扑排序插入 |
| `steps`（主链路） | —                   | 直接映射 ODG`topological_order`（R1），步骤顺序严格一致    |
| `cleanup`         | `reverse_dependency` | prep 链的**逆序**——先删子表记录，再删父表记录            |

**正向案例四大来源**（对应四个子目录）：


| 场景类型      | 来源                                                                                                                                                                            | 触发条件                                          | 输出目录                |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------- | ----------------------- |
| 主链路        | ODG topological_order 直接映射                                                                                                                                                  | 每个有独立依赖链的接口组                          | `scenarios/main/`       |
| Pairwise 组合 | 单接口 ≥2 个可枚举参数 →[pairwise-composition.md](file:///f:/project/UI/mid/API/api-scenario-modeler/patterns/pairwise-composition.md) 贪心算法生成最小覆盖集                 | `enum_values`/`@Size`/`@Min-Max`/boolean 可枚举值 | `scenarios/pairwise/`   |
| Functional    | 用户故事 → 接口绑定 →[functional-scenario-binding.md](file:///f:/project/UI/mid/API/api-scenario-modeler/patterns/functional-scenario-binding.md)                             | `--user-stories` 提供                             | `scenarios/functional/` |
| CRUD 模板     | 同一 Entity 有完整 Create+Read(单/列表)+Update+Delete → 套[crud_scenario.yaml.tpl](file:///f:/project/UI/mid/API/api-scenario-modeler/templates/crud_scenario.yaml.tpl) 五步法 | 生命周期完整                                      | `scenarios/main/`       |

**串联核心规则**：

- **R1 拓扑驱动顺序**：主链路 steps 严格按 `topological_order` 排列；需跳过的步骤（如 cleanup）在 `depends_on` 显式声明，runner 做拓扑校验。
- **R2 FK 链**：同表 FK 依赖（`cross_table_deps`）自动填充 `depends_on`，如 `projects.to_members` 必须在 `members` 之前。
- **R3 变量引用**：`param_flows` 有 `from.field=data.id → to.param=path.id` 时，自动在生产者 step 加 `extract: [{name:user_id, jsonpath:$.data.id}]`，并在消费者 path 中把 `{id}` 替换为 `${user_id}`；`transform="Bearer {value}"` 则自动拼 `auth_ref`。
- **R5 auth 阶梯**：主链路含 `auth_required=true` 接口时，在**最前面**插入 auth 前置链 register→login，login 后 `extract` token，后续所有受保护 step 自动追加 `auth_ref`；permitAll 接口不加。多角色时按角色生成独立 credentials。
- **R7 异步轮询**：`async=true` 且有 polling 边 → 创建 step + 轮询 step（`retry.poll_until`）组成轮询对。
- **R8 db_asserts**：接口 `tables_touched` 含 INSERT/UPDATE/DELETE 时，自动追加 DB 终态断言（exists/eq/not_exists）。
- **请求体填充**：字段值由 Java 注解约束自动生成（`@NotBlank`→唯一随机串、`@Email`→合法邮箱、`@Min/@Max`→区间随机、`@Pattern`→正则匹配 + 兜底），变量池内置 `timestamp/rand4/uuid` 策略，敏感字段（password/phone/bankCard）自动脱敏——见 [dependency-preparation.md](file:///f:/project/UI/mid/API/api-scenario-modeler/patterns/dependency-preparation.md) §4。
- **依赖证据梯度**：建模前先给依赖边分级——L1 OpenAPI links（fact）→ L2 Location 头 → L3 param_flows → L4 DB FK → L5 同表/同词 n-gram。**L5 边不得直接进主链路**，先进 probe 队列，探针 2xx 才升级 `verified`（confidence 0.9），连续两次同 4xx 判 `rejected` 不生成场景。
- **循环依赖**：`resolve_dependencies(A)` 遇 A→B→A 时递归停止、标记 `cyclic_dependency=true`、写入 `clarifications.md`，runner 用 SCC（强连通分量）检测后循环内按任一顺序尝试。
- **反例红线**：[bad-cases.md](file:///f:/project/UI/mid/API/api-scenario-modeler/patterns/bad-cases.md) 列出 6 类禁止出现的坏案例（硬编码 ID、token 写死、无 extract 用变量、步骤乱序、只断状态码不断 body 等），生成时强校验。

### 4. 异常/负向案例：怎么来的（api-negative-scenario-modeler）

负向案例验证"服务端应拒绝非法输入"。来源是 [api-negative-scenarios.md](file:///f:/project/UI/mid/API/api-impact-analyzer/patterns/api-negative-scenarios.md) 的 **N1~N8 规则库**，由 detector 对每个接口评估后产出的 `negative_scenarios[]`，negative-modeler 按规则注入为负向 step（R12）。规则库按输入形态门控（N2 仅鉴权接口、N3 仅带 FK、N7 仅有约束字段、N8 仅有 body），避免对公开/无参接口生成不可能成立的断言。

**八大类负向案例来源**：


| 类别            | 案例                                                                           | 触发条件                                                  |
| --------------- | ------------------------------------------------------------------------------ | --------------------------------------------------------- |
| N1 非法输入     | 缺字段/null/错类型/边界值/注入 payload                                         | `required=true`、`nullable=false`、`@Size/@Min/@Max` 存在 |
| N2 未授权       | anonymous→401、role 不足→403、跨租户→403、过期 token→401                   | `auth_required=true`、`hasRole`、`expiration_ms`          |
| N3 依赖失败     | FK 不存在、空引用、unique 重复→409                                            | FK 引用、`db_write_read` 边、`unique=true`                |
| N4 重复/并发    | 幂等重复、并发更新乐观锁                                                       | 写操作接口                                                |
| N5 服务边界     | 路径穿越、限流 429、大 payload 413、超时 504                                   | 文件/路径参数、高频接口                                   |
| N6 等价类划分   | 每字段按类型+约束推导有效/无效等价类，每类 ≥1 条                              | String/数值/枚举/数组字段                                 |
| N7 边界值精细化 | 两值法（min-1/max+1/溢出/空串/非法日期）                                       | 有约束字段                                                |
| N8 类型系统滥用 | JSON 层传入与 Java 类型不匹配（`"123"`给 int、`null`给 @NotBlank、`[]`给对象） | 有 body 字段                                              |

**注入流程**（[SKILL.md](file:///f:/project/UI/mid/API/api-negative-scenario-modeler/SKILL.md) 4 步）：

- **Step 0**：Evidence Contract 审计——`fact` 的负向规则自动注入、`inference` 注入但标"待确认"、`text_reference/inference` 仅列出不构建。
- **Step 0.1**：`focus_apis` 聚焦（change_driven 只对变更接口注入；functional 全量）。
- **Step 1（R12）**：对每个正向 step S 注入负向 step——`neg_{{rule}}_{{interface}}`，`request.body=param_override`、`expected_status=rule.expected_status`、`on_failure=continue`、`evidence_kind=rule.evidence_kind`；N2 类 priority=P0，其余 P1。三种产出模式：独立文件/合并正向场景末尾/仅清单。
- **Step 2（R13）回归链路**：对变更接口 A，从 `odg.lightweight_call_graph` 找 `caller_propagation`（caller=A→B 是 A 上游）和 `shared_method`（A 是共享方法，所有 caller 回归），构建 `caller_B 正向→负向→…→直接测 A` 回归链。

产出：`scenarios/negative/*.yaml`（N1~N8）、`scenarios/regression/*.yaml`（R13 回归）、`negative_injection_report.md`。

### 5. 执行与断言：场景怎么跑起来（api-scenario-runner）

**engine 模式**（[step_executor.py](file:///f:/project/UI/mid/API/api-scenario-runner/scripts/engine/step_executor.py#L228)）：`execute_step()` 先做变量池 `VariablesPool` 替换（`${var}` → 已 extract 的值），发起 HTTP，按 `assertions` 逐项断言（status_code / jsonpath / schema / header / db_asserts），`extract` 结果回写变量池供后续 step 使用；失败时 `_classify_failure()` 区分 `real_bug` / `test_fragile` / `auth_missing` / `param_invalid` / `env_drift`（按 HTTP 状态码 + body 关键字 + 断言类型），据此决定是否走**自愈**（`refresh_auth` / `reseed_data` / `wait_for_upstream`）后重试，自愈成功标记 `SELF_HEALED`。负向推断步骤单独处理：业务码非成功即达成目的，不据此判被测服务缺陷。

**codegen 模式**：场景 YAML → Java TestNG 工程（`restassured_testng` 后端可插拔），含 `SelfHealHelper.java.tpl` 实现同样的自愈逻辑，`mvn test` 可跑。

### 6. 变更驱动：为什么测这些（analyze-change-test-scope + impact-analyzer）

`change_driven` 模式先由 `analyze-change-test-scope` 做 Git diff 影响分析，产出 `change_context.json`（changed_files / api_references / changed_tables / breaking_changes）。impact-analyzer 据此：

- **定向**：只扫描变更涉及的 Controller（focus_files），按 [change-to-test-heuristics.md](file:///f:/project/UI/mid/API/api-impact-analyzer/patterns/change-to-test-heuristics.md) 的 H1~H11 信号映射为待测 step（H1 契约变化→兼容验证、H2 Service 变更→调用链正反路径、H3 Entity→迁移验证、H4 Security→四角色、H11 状态机→非法迁移+幂等）。
- **breaking 判定**：移除接口/新增必填字段/auth 规则变化 → R9 自动修正场景。
- **场景编排顺序**：Security/setup → 变更接口正向 → 负向 → 上游 caller 回归（按调用图 depth 升序）→ DB schema 迁移 → cleanup。

### 7. 其他重点机制速览


| 机制                  | 一句话实现                                                                                                                                  | 位置                                                                                                                                                                                                     |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Evidence Contract     | 每个 step 必填`_api_id` + `evidence_kind`，四色：fact（实测）/ inference（源码推断）/ plan（建议）/ execution（执行观测）                   | modeler 全链路贯穿                                                                                                                                                                                       |
| 失败分类              | 按 HTTP 状态码 + body 关键字 + 断言类型归类，负向推断步骤单独处理（业务码非成功即达成目的）                                                 | [step_executor.py](file:///f:/project/UI/mid/API/api-scenario-runner/scripts/engine/step_executor.py#L48) `_classify_failure`                                                                            |
| 自愈                  | 失败后按配置`refresh_auth`/`reseed_data`/`wait_for_upstream` 重试，成功标 `SELF_HEALED`                                                     | `engine/self_heal.py`、`SelfHealHelper.java.tpl`                                                                                                                                                         |
| 反馈闭环              | `step_feedback` 计 attempts/success_rate/**Wilson 下界**；下界≥0.6 且 attempts≥5 晋升、下界<0.2 且 attempts≥3 剪枝，回灌 `--feedback`    | runner → detector/analyzer                                                                                                                                                                              |
| 变量注入              | `VariablesPool` 全局池 + `${var}` 正则替换，支持 `ctx:API:字段` 格式按最后冒号切分                                                          | `engine/variable_pool.py`                                                                                                                                                                                |
| 覆盖率                | 从`api_registry.json` 的 `interfaces` 总数作基准，统计被 ≥1 step 覆盖的接口/DB 表，输出缺口清单                                            | modeler R11                                                                                                                                                                                              |
| 数据构造三档（N25）   | `fixtures[]` 分档：A 构造（生成策略）/ B 真实（只读 SQL）/ C 可复用（预置值）；未解析 required fixture → 消费 step 标 `dependency_skipped` | [fixtures.py](file:///f:/project/UI/mid/API/api-scenario-runner/scripts/engine/fixtures.py)                                                                                                              |
| 步骤 DAG（N26）       | `steps[].depends_on` 显式前置依赖，上游未通过则下游级联跳过（`dependency_skipped`，不计缺陷），报告输出 `dependency_graph`                  | [engine_runner.py](file:///f:/project/UI/mid/API/api-scenario-runner/scripts/engine_runner.py)                                                                                                           |
| 结论可信度三问（N27） | 报告`confidence`：`verified_what` / `actually_executed`（skipped 不算执行）/ `reviewable`（证据链）                                         | [confidence.py](file:///f:/project/UI/mid/API/api-scenario-runner/scripts/engine/confidence.py)                                                                                                          |
| 增量覆盖率（N28）     | `coverage_report.incremental` 相对基线未覆盖集的新增覆盖率 + `normalization` 口径说明，`--coverage-baseline` 启用                           | [engine_runner.py](file:///f:/project/UI/mid/API/api-scenario-runner/scripts/engine_runner.py)                                                                                                           |
| 先桩后真（N20）       | `--hermetic-check` 实连前做结构自检（method/path/body/断言字段），失败不实连、退出码 3                                                      | [hermetic.py](file:///f:/project/UI/mid/API/api-scenario-runner/scripts/engine/hermetic.py)                                                                                                              |
| 已知问题（N5/N12）    | draft→published 两态登记，命中 published 的失败归`known_issue`（不计缺陷）                                                                 | [failure_tracker.py](file:///f:/project/UI/mid/API/api-scenario-runner/scripts/engine/failure_tracker.py) / [known_issues.py](file:///f:/project/UI/mid/API/api-scenario-runner/scripts/known_issues.py) |
| 结论回执（N16）       | 步骤`verification_status` + 场景 `verification_receipt`；零有效断言场景判 `not_verified`                                                    | [engine_runner.py](file:///f:/project/UI/mid/API/api-scenario-runner/scripts/engine_runner.py)                                                                                                           |
| 风险分驱动回归（N18） | 上一轮`predict_report.focused_interfaces` 并入 `change_context.api_references`，高风险接口优先生成回归                                      | [orchestrator.py](file:///f:/project/UI/mid/API/api-test-pipeline/scripts/orchestrator.py)                                                                                                               |
| LLM 两层成本账（N22） | `--llm-usage` → 报告 `llm_usage`（聚合）/ `llm_detail`（明细），演进 `cost_budget` 消费该账                                                | [telemetry.py](file:///f:/project/UI/mid/API/api-scenario-runner/scripts/engine/telemetry.py)                                                                                                            |
| 产物新鲜度门禁（E1）  | 下游消费上游产物前校验 mtime，过期严格中止（`--allow-stale` 降级），产出 `artifact_freshness.json`                                          | [orchestrator.py](file:///f:/project/UI/mid/API/api-test-pipeline/scripts/orchestrator.py)                                                                                                               |
| 属性探索（N15）       | 可选独立步骤：边界值/Hypothesis 生成回归变体，断言降级为可接受状态集合                                                                      | [property_explore.py](file:///f:/project/UI/mid/API/api-scenario-runner/scripts/property_explore.py)                                                                                                     |

## 核心概念

### Evidence Contract（证据契约）

每个场景步骤必须标注证据来源（`evidence_kind`），四色模型：

- `fact`：已证实（真实调用/断言通过）
- `inference`：推断（源码调用图推断，未实测）
- `plan`：计划建议（待实现）
- `execution`：执行观测

P1-1 起，`_api_id` 与 `evidence_kind` 为 `steps.items` **必填**（schema 强制校验）。

### 案例失败自愈（Self-Heal）

生成代码在 CI 中首次失败**不一定代表真实缺陷**（数据依赖、环境抖动、鉴权过期等）。runner 已内置自愈能力：失败时按配置执行 `refresh_auth` / `reseed_data` / `wait_for_upstream` 后重试，自愈后通过标记为 `SELF_HEALED`（计入成功率、单独统计）。其中 `reseed_data` 在 Python 执行器会真实重放 `setup.db_cleanup_before` 与 `prep.steps`（Java 侧生成 prep 重放 lambda）；`wait_for_upstream` 会真实轮询 `self_heal.upstream_url`（未配置时回退 base_url）；无可重放内容时明确标记 unsupported 并中断，不会假装成功。实现位于：

- codegen：`api-scenario-runner/codegen/backends/restassured_testng/templates/SelfHealHelper.java.tpl`
- engine：`api-scenario-runner/scripts/engine/self_heal.py`

配置块（scenario yaml 新增 `self_heal`）与统计口径详见 [aoi-verify-20261117/生产就绪评估与改进建议.md](aoi-verify-20261117/生产就绪评估与改进建议.md) 第三章。

### 场景 YAML 契约

```yaml
scenario_id: address_crud
description: 地址 CRUD 正向链路
priority: P1
steps:
  - name: 创建地址
    method: POST
    path: /api/address
    _api_id: "POST /api/address"       # 必填（P1-1）
    evidence_kind: fact                 # 必填（P1-1）
    request:
      headers: {Content-Type: application/json}
      body: {name: "张三"}
    assertions:
      status_code: 200
```

## 各阶段产物


| 阶段            | 关键产物                                                                                                                                                |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| detector        | `api_registry.json`、`openapi.json`、`api_knowledge_base.md`、`api_flows.md`、`detector_report.json`                                                    |
| analyzer        | `enriched_registry.json`、`odg.json`、`diff_report.json`、`change_context.json`（change_driven）                                                        |
| modeler         | `scenarios/main/*.yaml`、`scenarios/pairwise/*.yaml`、`scenarios/functional/*.yaml`、`modeling_notes.md`、`coverage_gap_report.md`、`clarifications.md` |
| neg_modeler     | `scenarios/negative/*.yaml`、`scenarios/regression/*.yaml`、`negative_injection_report.md`、`traceability_matrix.json/.md`                              |
| runner(engine)  | `execution_report.json`、`coverage_report.json`、`execution_audit.json`                                                                                 |
| runner(codegen) | `pom.xml`、`testng.xml`、`src/test/java/*.java`、接口层 `src/test/java/*/api/*.java`（可 `mvn test`）                                                   |

门禁与审计补充：

- `pipeline_summary.json` / `gate_decision.json`：机器可读的通过/阻断结论与全部触发原因（`defect_found`、`not_verified`、结构失败、零执行等均会阻断）。
- `change_context.json.impact_propagation.scan_status`：`not_applicable` / `no_impact` / `complete` / `partial` / `degraded`；仅 `partial` / `degraded` 标记 `indirect_degraded`。
- `change_context.json` 同时回写 `lightweight_call_graph`、`git_base_sha` / `git_head_sha`，便于复现与审计；当前接口选择粒度为 `class_level`。
- 执行报告中的 query/body/response/extract 统一脱敏，敏感字段仅保留长度与 sha256 指纹；路径参数未解析时步骤标 `blocked`，不再用默认值兜底。

## 反馈闭环（runner → detector / analyzer）

- `step_feedback` 为每条边计算 `attempts / successes / success_rate / wilson_lower_bound`；
- analyzer 用「Wilson 下界 ≥0.6 且 attempts≥5」晋升、attempts≥3 且下界 <0.2 剪枝；
- 下一次运行 detector 时自动带 `--feedback <out>/feedback/feedback.json`，剪枝明确失败的边、晋升已验证边；
- codegen 模式会先扫描 `*/target/surefire-reports`，把 Surefire XML 回填为步骤级 `*_report.json` 后再进入 step_feedback。
