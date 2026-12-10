# R1~R11 核心推导规则

api-scenario-modeler 在从知识库推导 scenario yaml 时，按下列规则执行。每条规则有：**触发条件 → 行动 → 产物字段**。

## R1：ODG 拓扑排序驱动步骤顺序

- **触发**：odg.json 的 topological_order 非空
- **行动**：场景主链路的 steps 顺序严格按 topological_order 排列
- **例外**：若某步需要跳过（如清理步骤放在最后），在 depends_on 中显式声明依赖关系，runner 会做拓扑校验

## R2：同表 FK 链自动推断场景节点

- **触发**：cross_table_deps 中存在 `from=projects.to_members, to=members, type=FK`
- **行动**：建模场景时，projects 相关 step 必须排在 members 相关 step 之前
- **产物**：step.depends_on 自动填充

## R3：param_flows 自动填充变量引用

- **触发**：param_flows 中有 `from.api=POST /register, from.field=data.id, to.api=GET /users/{id}, to.param=path.id`
- **行动**：
  1. 在 POST /register step 中添加 `extract: [{ name: "user_id", jsonpath: "$.data.id" }]`
  2. 在 GET /users/{id} step 的 path 中把 `{id}` 替换为 `${user_id}`
- **转换**：若 param_flows.transform="Bearer {value}"，则 auth_ref 自动拼接

## R4：CRUD 生命周期模板自动生成

- **触发**：同一个 Entity 对应完整的 Create + Read(单个) + Read(列表) + Update + Delete 接口组
- **行动**：套用 `templates/crud_scenario.yaml.tpl` 生成一个标准 CRUD 场景
- **命名**：`scenario_crud_{entity_snake_case}.yaml`

## R5：permitAll → authenticated 阶梯构造 auth 过渡

- **触发**：场景主链路中存在 auth_required=true 的接口，且 auth_flow 中有 login/register endpoint
- **行动**：
  1. 在场景 steps **开头**插入 auth 前置链：register → login（或 login-only）
  2. register step 后添加 `extract: [{ name: "user_id", jsonpath: "$.data.id" }]`
  3. login step 后添加 `extract: [{ name: "auto_token", jsonpath: "<token_path>" }]`
  4. token_path 来源：auth_flow.token_in_response（如 `"$.data.token"` 或 `"$.access_token"`）
  5. 后续所有 auth_required=true 的 step 自动追加 `auth_ref: auto_token`
  6. permitAll 的接口（如 GET /api/public/*）**不追加** auth_ref

- **auth_ref 注入模板**：
  ```yaml
  steps:
    - name: "register_user"
      method: POST
      path: /api/auth/register
      request:
        contentType: application/json
        body:
          username: "auto_user_${uuid}"
          email: "auto_${timestamp}@test.com"
          password: "Test@1234"
      extract:
        - name: "user_id"
          jsonpath: "$.data.id"

    - name: "login_get_token"
      method: POST
      path: /api/auth/login
      request:
        contentType: application/json
        body:
          username: "auto_user_${uuid}"
          password: "Test@1234"
      extract:
        - name: "auto_token"
          jsonpath: "$.data.token"
          transform: "Bearer {}"

    - name: "auth_required_step"
      method: GET
      path: /api/protected/users/${user_id}
      auth_ref: "auto_token"
  ```

- **多角色处理**：若 auth.rules 中有 hasRole 规则，需为每个角色生成独立 credentials：
  - `roles[0]`：普通用户角色，auth.strategy=auto_login
  - `roles[1]`：管理员角色，auth.strategy=static（提供 admin token）
  - 每个角色的 steps 各自独立执行

- **变体**：
  - **register 直接返回 token**：跳过 login step，直接在 register 的 extract 中取 token
  - **无 register endpoint**（只有 login）：直接插入 login step，credentials 来自 variables.default_credentials
  - **无任何 auth endpoint**：permitAll-only 场景，跳过整个 auth 前置链

- **存疑点**：若 auth_required=true 但 auth_flow 为空（detector 没识别到任何 auth 配置），
  在 modeling_notes.md 中标记 ⚠️，runner 执行时该 step 会报 401。

## R6：反例场景自动生成

- **触发**：接口有 `exceptions[]` 数组（从 detector 产出）
- **行动**：为每种异常生成一个反例 step，修改 request 参数触发异常，并在 assertions 中校验对应 HTTP 状态码
- **标注**：反例场景的 on_failure=continue（一个反例失败不应阻断其他反例）

## R7：异步接口标记 retry.poll_until

- **触发**：接口 async=true 且有 polling_api（ODG edges 中有 param_match/polling 类型边）
- **行动**：异步创建接口（如 POST /generate）添加 `retry.on_error_only=false` 和后续轮询接口（如 GET /job/{id}）组成 polling 对
- **模式**：创建 step → 轮询 step（带 poll_until.success_condition）

## R8：DB 写后自动追加 db_asserts

- **触发**：某 step 的接口 db.tables_touched 包含 operation=INSERT/UPDATE/DELETE
- **行动**：自动在 assertions 之后追加 db_asserts，校验操作后的 DB 终态
- **规则**：
  - INSERT → `db_asserts: [{ table: X, column: 'id', operator: 'exists', expect: '${extracted_id}' }]`
  - UPDATE → `db_asserts: [{ table: X, column: 'field', operator: 'eq', expect: '${new_value}' }]`
  - DELETE → `db_asserts: [{ table: X, column: 'id', operator: 'not_exists', expect: '${target_id}' }]`

## R9：Breaking Change 感知的场景修正

- **触发**：diff_report.json 中 breaking_changes 非空
- **行动**：
  1. 被移除的接口 → 从所有 scenario 的 steps 中剔除
  2. 新增的必填字段 → 在对应 step 的 request.body 中添加默认值或用 variables.strategy=random
  3. auth 规则变化 → 更新 auth_ref
- **产物**：modeling_notes.md 顶部插入 Breaking Change 摘要

## R10：Mermaid 拓扑图生成

- **触发**：任何场景生成完毕后
- **行动**：根据 scenario steps 间的 depends_on + param_flows，生成 Mermaid flowchart
- **产物**：modeling_notes.md 中嵌入 mermaid 图

## R11：覆盖率缺口报告

- **触发**：一组 scenario yaml 生成完毕后
- **行动**：
  1. 遍历 api_registry.json 中所有 interfaces
  2. 统计已被 scenario 覆盖的接口（至少一个 step 使用）
  3. 统计已被 scenario 覆盖的 DB 表（至少一个 db_asserts 或 db.tables_touched 命中）
  4. 输出覆盖率 + 缺口清单
- **产物**：coverage_gap_report.md

## R12：负向场景自动注入（已独立为 api-negative-scenario-modeler）

本 Skill 只做正向主链路。负向场景自动注入、调用图传递影响回归链路 → 见 `api-negative-scenario-modeler`。

## R14：Evidence Contract 继承

- **触发**：任何规则执行时
- **行动**：所有产物继承输入的 evidence_kind：
  - impact-analyzer evidence_kind=`fact` 的接口/表/字段 → modeler 自动使用，产物 evidence_kind=`fact`
  - impact-analyzer evidence_kind=`inference` 的推断 → modeler 使用但在 modeling_notes.md 和 clarifications.md 中显式标记
  - modeler 自己的 AI 推断（如"可能存在隐式依赖"）→ evidence_kind=`plan`

---

**规则冲突处理**：R1（拓扑排序）优先级最高，R3（param_flows）和 R5（auth 过渡）在 R1 确定顺序后注入，R8（db_asserts）在每个 step 生成后追加。R14 贯穿所有规则。