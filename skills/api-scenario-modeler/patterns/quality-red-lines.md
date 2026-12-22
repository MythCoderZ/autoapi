# 质量红线自检表

modeler 完成场景建模后，在产出前必须按下列清单自检。任何一项不通过必须修复后再交给 runner。

## 1. 契约合规（JSON Schema 校验）

- [x] scenario yaml 通过 `schemas/scenario_yaml.schema.json` 严格校验 —— modeler 产出前由 `quality_redlines.py` 用 `jsonschema` 前置执行，失败记 `schema_validation_failed` 一票否决（runner 侧仍二次校验）
- [ ] 所有 variables 名称符合 `^[a-zA-Z_][a-zA-Z0-9_]*$`
- [ ] 所有 ${var} 引用都有对应的 extract 或 variables 定义
- [ ] path 中无残留 `{param}` 占位符（应替换为 `${var}`）
- [ ] priority 取值为 P0/P1/P2/P3 之一
- [ ] on_failure 取值为 abort/continue

## 2. 依赖图合规（ODG 对账）

- [ ] steps 顺序无环（拓扑合法）
- [ ] 所有 depends_on 指向场景内已有的 step 名称
- [ ] ODG 中存在的边（DB FK、param 依赖）在 scenario 中有体现
- [ ] 场景覆盖的接口数 ≥ ODG 节点数 × 70%（P0 场景要求更高）

## 3. 断言完整性

- [ ] 每个 step 至少有 status_code 断言
- [ ] 每个业务关键 step（Create/Update/Delete）有 db_asserts
- [ ] response body 中的业务关键字段有 jsonpath 断言（不是只有 status_code）
- [ ] 反例 step 断言对应错误码（400/401/403/404/409）
- [ ] 异步接口有 retry 配置（poll_until 或常规轮询）

## 4. 变量流转正确性

- [ ] 所有 extract 的 jsonpath 语法正确
- [ ] 后续 step 不引用尚未 extract 的变量（按 step 顺序检查）
- [ ] auth_ref 变量在使用前已注入
- [ ] variables 中 strategy 为 timestamp/uuid/random 的变量不依赖外部值

## 5. 安全合规

- [ ] 无硬编码的 production 密码或真实 token
- [ ] register/login 使用 variables.strategy=random/faker 生成测试账号
- [ ] teardown 中包含清理测试数据的步骤或 db_cleanup_after
- [ ] 场景不包含 destructive 操作（如 DROP TABLE / TRUNCATE）

## 6. 执行鲁棒性

- [x] 非幂等操作（POST/PUT/DELETE）在 teardown 中可回滚 —— `non_idempotent_no_rollback`（warning；仅 registry 证有 DB 写证据的业务步骤，prep 不算；无回滚记 warning）
- [x] 外部依赖（其他服务 / 文件系统 / MQ）在 setup 中有前置检查 —— `external_dependency_no_precheck`（warning；依据接口 `remote_calls`）
- [x] 场景最大步骤数 ≤ 50（超过建议拆分）—— `too_many_steps`
- [x] 每个 step 有合理的 timeout_ms —— `timeout_ms_unreasonable`（warning；未声明走 schema 默认 30000ms 不告警，仅显式声明且超出 [1000, 300000] 才报）

> 自检实现见 `scripts/quality_redlines.py`。§1 契约校验中的 JSON Schema 校验已在
> modeler 产出前用 `jsonschema`（与 runner 同一份 schema）前置执行，失败记
> `schema_validation_failed` 一票否决；原「path 残留 {param}」检查已排除 `${var}`
> 合法引用，避免误报。warning 按 registry DB 写证据能力收敛，纯读/无落库接口
> 不要求 db_asserts/teardown。

## 7. 输出完整性

- [ ] ✅ scenario yaml 文件
- [ ] ✅ modeling_notes.md（含 Mermaid 拓扑图 + 存疑点 + 变量流转 DAG）
- [ ] ✅ 同一批次场景的 coverage_gap_report.md
- [ ] ✅ 若 prev 有 diff_report → Breaking Change 摘要已插入 modeling_notes.md 顶部

---

**一票否决项**：
- JSON Schema 校验失败 → 绝对不能交给 runner
- 变量引用断裂 → runner 启动即会报错
- db_asserts.table 使用 Entity 名而非 DB 表名 → runner 无法执行
- P0 场景无 DB 断言 → 直接降为 P1 + 必须补充