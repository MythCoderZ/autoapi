# modeler 存疑点自动识别规则

modeler 在从 ODG + enriched_registry 推导 scenario yaml 时，按下列规则标记存疑点，
写入 `modeling_notes.md` 的「存疑点清单」章节和 `clarifications.md`。

与 `api-interface-detector/checklists/doubtful-points.md` 的区别：
detector 关注"源码扫描时发现的异常"，modeler 关注"从知识库推导场景时的不确定"。

## 识别规则表

| # | 触发条件 | 类别 | 推断影响 | 建议操作 |
|---|----------|------|----------|----------|
| 1 | ODG edges 中有 param_match 类型边但 param_flows 未给出 transform 规则 | 变量传递 | 变量值直接透传可能类型不匹配（如 int → string） | 用 `${var}` 原样引用 + 在 extract 时做 type cast |
| 2 | 接口标记 async=true 但 ODG 中无 polling 对边 | 异步建模 | 无法自动推断 poll_until 条件 | 人工补充轮询间隔 + 成功判断 jsonpath |
| 3 | 同一张表被多个接口写，但无显式先后顺序（ODG 拓扑不覆盖） | 写序竞争 | DB 断言可能因写入顺序不同而不稳定 | 人工在 depends_on 中声明执行序 |
| 4 | auth_required=true 但 auth_flow 无 login/register endpoint | 鉴权闭环断 | auto_login 无法自动构造 token | 人工提供 credentials 或用 static token |
| 5 | 接口无 exceptions[] 数组（detector 未提取），但 response 有多个 status_codes | 反例覆盖不足 | R6 反例场景自动生成会跳过此接口 | 人工补充常见异常（400/404/403） |
| 6 | cross_table_deps 类型=semantic（非 FK/JOIN），modeler 无法确定真实关联路径 | 语义依赖 | FK 链自动推断的 depends_on 可能缺边 | 人工验证 semantic 依赖是否为真 FK |
| 7 | ODG topological_order 中存在环（cycles 非空） | 循环依赖 | 场景主链路无法线性排列 | 人工挑 break_points，或拆成多条独立场景 |
| 8 | diff_report 新增字段无默认值策略（variables.strategy 未指定） | Breaking Change | 新增必填字段在场景中可能传 null | 用 strategy=random_string 或人工给 literal |
| 9 | pairwise 组合数 ≥ 全组合 80%（pairwise 节省效果差） | Pairwise 降级 | 仍会跑 Pairwise 但成本接近全组合 | 直接跑全组合更清晰 |
| 10 | impact-analyzer evidence_kind=inference 的 edge 被 modeler 用于决定步骤顺序 | 推断驱动 | 如果推断错误，场景主链路顺序就错了 | 在 modeling_notes 中用 ⚠️ 显式标记 |
| 11 | 同一 entity 在不同 ODG 节点中出现（可能是别名或拆分） | 实体分裂 | CRUD 模板生成可能漏接口 | 人工确认是否为同一 entity 的不同视图 |
| 12 | 接口 path 含 {id} 但 param_flows 中无上游来源 | 孤儿参数 | 变量池里没有 {id} 的来源，场景跑不通 | 人工补 setup step 或 variables.literal |

## 存疑点输出格式（modeling_notes.md）

```markdown
## 存疑点清单 ⚠️

| # | 类别 | 描述 | 影响 | 建议 | 涉及接口 |
|---|------|------|------|------|----------|
| 1 | 变量传递 | ODG edge param_match 未给 transform，POST /orders → GET /orders/{id} | id 透传可能类型不匹配 | 在 extract 加 transform=str | POST /orders, GET /orders/{id} |
| 4 | 鉴权闭环断 | auth_required=true 但无 login endpoint | auto_login 无法自动构造 | 人工提供 static token | GET /api/admin/users |
```
