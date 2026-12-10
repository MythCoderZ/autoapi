# 依赖验证（Dependency Verification）— 让"流程串联"从推断变成证据

> 目标：降低跨接口串联的误连、断链、假失败。核心原则来自开源社区与近两年研究：
> **依赖是假设，不是事实；只有被真实执行验证过的边，才允许进入主链路。**
>
> 参考实现：Schemathesis stateful（OpenAPI Links + Location 学习 + 资源池）、
> RESTler（producer-consumer 依赖推断）、APIPilot（LLM 推断的依赖必须经执行验证）、
> Arazzo（跨接口 workflow 的 successCriteria/outputs）、Karate `call/callonce`（凭证与种子数据复用）。

---

## 1. 证据梯度：依赖边按来源分级

同一对接口的边，来源不同，可信度差异巨大。modeler 生成 prep/steps 时必须按下列顺序取证，**高等级证据存在时不允许被低等级覆盖**。

| 等级 | 来源 | 判定方式 | 置信度 | evidence_kind |
|------|------|----------|--------|---------------|
| L1 | OpenAPI `links` / `operationId` / Arazzo `outputs` | `$response.body#/id`、`$response.header.Location#regex` 显式声明 | 0.95 | fact |
| L2 | `Location` 响应头 | POST 201 的 `Location: /users/123` 反推 GET/PUT/DELETE | 0.90 | fact（执行后） |
| L3 | `param_flows`（字段名 + 类型 + 同 controller 精确匹配） | 生产字段名与消费参数名完全对应 | 0.75 | inference |
| L4 | DB FK / `cross_table_deps` | DDL 外键、同表写读共现 | 0.70 | inference |
| L5 | 同表/同 entity/同 domain 的 n-gram + 同义词启发 | 仅名字相似 | 0.60 | inference → 必须探针验证 |

**规则 D1**：L5 边不得直接进入主链路 steps，只能先进入 `probe` 队列。
**规则 D2**：同一个 `(from, to)` 已存在 L1/L2 边时，L3~L5 边丢弃（去重，不合并）。
**规则 D3**：L1/L2 边若在执行期连续两次失败，降级为 L3 并写入 `clarifications`。

---

## 2. 执行验证循环（probe → promote/prune）

```
候选边（L3~L5）
   │
   ├─ 1. probe：按生产者接口构造最小合法请求（含最小 prep 链）
   │        → 提取目标字段 → 注入消费者接口
   │
   ├─ 2. 判定：
   │        2xx / 业务成功码           → promote：边升级为 verified，confidence → 0.9
   │        400/404/409 且重复出现     → prune：边标记 rejected，不进入场景
   │        401/403                   → 不判定（先修 auth，再重探）
   │        5xx                       → 标记 flaky_probe，重试 1 次后跳过
   │
   └─ 3. 持久化：verified / rejected / unverified 三态写回 odg.json
```

**规则 D4**：`prune` 的边必须记录失败响应体摘要与注入的变量值（脱敏），供人工复核，禁止静默删除。
**规则 D5**：probe 产生的数据必须走 cleanup（见 §5），probe 不污染后续场景。

---

## 3. 资源池（Resource Pool）：白名单 + 黑名单

参考 Schemathesis 的 shared resource pool 与 APIPilot 的 contextual resource pool。

| 池 | 写入时机 | 作用 |
|----|----------|------|
| 白名单 `valid_values` | 生产者返回 2xx 且提取成功 | 后续场景优先复用真实 ID，避免随机 ID 造成 404 |
| 黑名单 `invalid_values` | 同一值注入后连续 2 次 4xx | 阻止错误映射继续扩散（例如把 `short_id` 注入 `id`） |
| 映射失效表 `rejected_edges` | 边被 prune | modeler 下次不再生成该依赖 |

落地字段（execution_report）：

```json
{
  "consumed_vars": {"project_id": "create_project", "token": "login"},
  "failure_classification": {"category": "dependency_unresolved", "confidence": 0.95},
  "extract_results": [{"name": "project_id", "source": "body", "extracted": true, "producer": "create_project"}]
}
```

`api_id` + `consumed_vars` 是 runner → analyzer 反馈闭环的最小事实单元：
analyzer 的 `_merge_feedback` 依赖 `(from, to)` 成功率，而只有拿到"消费变量由谁产出"才能把失败归因到边，而不是归因到"整个场景失败"。

---

## 4. Least-commitment：能读就不写

串联准确性不只取决于"边对不对"，还取决于"前置链是否必要"。参考 APIPilot 的反例：`GET /projects` 已能产出可用 `id` 时，不应该强制先 `POST /projects`。

| 优先级 | 取 ID 方式 | 优点 | 代价 |
|--------|-----------|------|------|
| 1 | OpenAPI `links` / Location 头直接给 | 零额外请求 | 依赖服务实现规范 |
| 2 | 只读列表/详情接口（GET） | 无副作用、可重复、失败可重试 | 需要已存在数据 |
| 3 | create 接口（POST） | 数据可控 | 有副作用、需要 cleanup、受业务规则限制 |
| 4 | DB seed（fixture） | 完全可控 | 与真实业务路径偏离，可能绕过校验 |

**规则 D6**：同一资源同时存在"读路径"和"写路径"时，主链路优先读路径；写路径只用于验证写接口本身。
**规则 D7**：主链路只保留拓扑上的必要边；workflow 采用 top-k 覆盖（每个目标接口取 k 条最短可达链），不做全序强制排序，避免一条脆弱前置拖垮整条链。

---

## 5. 数据隔离与清理

| 手段 | 适用 | 说明 |
|------|------|------|
| 唯一化标识 | 所有 create 接口 | `email/username/name` 带 `${timestamp}_${rand4}`，避免唯一索引冲突 |
| prep / cleanup 三段式 | 跨表链路 | prep 正向建链，cleanup 反向删（子表 → 父表） |
| setup/teardown SQL | 可直连测试库 | 仅允许 `DELETE/UPDATE` 且必须带 `WHERE`；变量未解析时跳过而不是误删 |
| 幂等键 | 支付/下单等高危写接口 | 同一 `Idempotency-Key` 重放不应产生第二条记录 |
| 事务回滚 | 单服务、可共享事务 | 不适用于跨服务场景；不能替代 cleanup |

---

## 6. 异步/最终一致链路的串联契约

对 `202 Accepted`、消息驱动、异步任务，串联准确性取决于"轮询契约"是否写清楚：

```
trigger:     POST /generate → 202 + jobId
observation: GET /jobs/{jobId}
predicate:   status == "DONE" and resultUrl != null
deadline:    ≤ 60s（超过即失败，不做无限 sleep）
```

**规则 D8**：异步 step 必须声明四元组，禁止固定 `sleep`；轮询失败要区分"未到时间"（继续等）与"状态为 FAILED"（立即失败）。
**规则 D9**：异步链路的最终断言必须落在"读路径"上（查询接口或 DB 终态），不能只断言 202。

---

## 7. runner 落地清单（v5.2）

| 能力 | 实现位置 | 行为 |
|------|----------|------|
| prep/cleanup 三段式 | `engine_runner.py::_run_phase_steps` | prep 失败 → 主链路 `SKIPPED_PREP_FAILED`，场景 failed；cleanup 失败只记录 |
| 未解析变量硬校验 | `step_executor.py` | `${var}` 残留 → 不发请求，`dependency_unresolved` |
| 必需 extract 校验 | `extractor.py` + `step_executor.py` | `required: true`（默认）提取失败 → step failed |
| 响应头提取 | `extractor.py` | `header: Location` + `regex: /users/(.+)` |
| 变量来源归因 | `variable_pool.py` | `consumed_vars` / `extract_results.producer` |
| 反馈闭环 | `api_id` 写入 step report | `api-test-pipeline` 的 `step_feedback` 可正确统计边成功率 |
| 清理 SQL 安全 | `db_helper.py::execute_cleanup` | 仅 DELETE/UPDATE + WHERE + 变量完整 |
| **L5 探针验证** | `scripts/probe_edges.py` | 对候选边执行"生产者→提取 id→注入消费者"，产出 verified / rejected / unverified 三态 |
| **codegen prep/cleanup** | `codegen_runner.py` + `testng_step.java.tpl` | prep/cleanup 渲染为 `@Test(dependsOnMethods=...)`，与主链路串成 `prep → steps → cleanup` 顺序链 |

**probe 用法**（可选，需可访问的测试环境）：

```bash
python api-scenario-runner/scripts/probe_edges.py \
  --odg out/analyzer/odg.json --registry out/detector/api_registry.json \
  --base-url http://127.0.0.1:8080 --output out/probe \
  [--max-edges 20] [--types param_inferred,param_match,db_write,fk_reference] \
  [--seed seed.json] [--auth-token "$TOKEN"] \
  [--cleanup-sql "DELETE FROM t WHERE id=\${__probe_id}"] [--dry-run]
```

产出 `probe_report.json`（逐边结论 + 失败原因）与 `odg_probed.json`（verified 边
`confidence=0.9 / evidence_kind=fact`；rejected/unverified 只标注不改级）。

**codegen 模式说明**：`prep` / `cleanup` 已映射为带阶段前缀的 `@Test` 方法，
通过 `dependsOnMethods` 形成 `prep_* → steps → cleanup_*` 的确定顺序；
cleanup 方法带 `alwaysRun = true`，主链路失败时仍会尝试反向清理。

---

## 8. 与开源工具的对应关系（可直接复用/对标）

| 工具/规范 | 可借鉴点 | 我们的落点 |
|-----------|----------|-----------|
| Schemathesis stateful | schema 自动推断 + Location 学习 + OpenAPI Links + 资源池 | L1/L2 证据、资源池 |
| RESTler | producer-consumer 推断 + 执行后校验 | probe 循环 |
| APIPilot | 依赖当假设、执行验证、响应驱动修剪 | §2 三态 + 黑名单 |
| Arazzo | workflow `outputs` / `successCriteria` / `dependsOn` | scenario yaml 的 `extract` / `expected_status` / `cleanup` |
| Karate | `callonce` 复用登录与种子数据 | prep 链与凭证缓存 |
| Specmatic / Pact | 契约先行、provider state | 后续：契约漂移检测接入 analyzer |
