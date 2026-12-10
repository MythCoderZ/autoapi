# 待澄清项清单（Clarifications）

> 本文档由 api-scenario-modeler 在建模过程中遇到 AI 无法自动推断、需要人工确认的问题时产出。
> 每条澄清项都附带来源证据和验证建议，不跳过、不假设。

---

## 六类输入审计摘要

| 类别 | 计数 | 说明 |
|------|------|------|
| known | {{known_count}} | 已明确的接口/字段/鉴权规则 |
| missing | {{missing_count}} | detector 无法扫描到的关键要素 |
| conflicting | {{conflicting_count}} | 多处声明不一致 |
| stale | {{stale_count}} | 与 diff_report 比对发现的过期依赖 |
| out_of_scope | {{out_of_scope_count}} | 本批次不覆盖的范围 |
| assumptions | {{assumptions_count}} | AI 推断但无直接代码证据的假设 |

---

## 澄清项

### CL-01 隐式接口依赖

- **问题**：以下接口对之间存在业务顺序依赖，但 ODG 和调用图均无法自动推断
- **来源**：{{source_path}} L{{line_number}}
- **当前假设**：{{assumption}}
- **验证建议**：
  - [ ] 代码审查：检查 {{service_class}} 的 `{{method_name}}` 方法体
  - [ ] 运行时验证：先调 POST /api/{{endpoint_a}} 再调 POST /api/{{endpoint_b}}，观察是否成功
- **风险等级**：高 / 中 / 低
- **当前处理**：跳过此边，不自动串联

### CL-02 共享方法调用歧义

- **问题**：公共方法 `{{method_name}}` 在仓库中有 {{count}} 个潜在调用者，无法确定哪些是运行时真实调用
- **调用图证据**：{{evidence_strength}}
- **验证建议**：
  - [ ] 跟踪 Spring `@Autowired` / `@Inject` 注入关系
  - [ ] 检查接口实现类数量（多态）
- **风险等级**：高 / 中 / 低

### CL-03 外部系统交互边界

- **问题**：接口 `{{method}} {{path}}` 调用了 `{{external_system}}`，但 detector 无法扫描外部仓库的契约
- **已知参数**：{{known_params}}
- **未知边界**：{{unknown_boundaries}}
- **验证建议**：
  - [ ] 补充外部 API 文档或 OpenAPI Spec
  - [ ] 在 scenario 中加入 `depends_on` 显式标记外部依赖
- **风险等级**：高 / 中 / 低

### CL-04 配置驱动行为

- **问题**：应用行为由 feature flag `{{flag_name}}` 或环境变量 `{{env_var}}` 决定，detector 无法判断默认值
- **配置文件位置**：{{config_path}}
- **检测到的引用**：{{references_count}} 处
- **验证建议**：
  - [ ] 确认默认值（看 application.yml 默认 profile）
  - [ ] 两种状态都做场景覆盖
- **风险等级**：高 / 中 / 低

### CL-05 数据库特殊行为

- **问题**：DB 操作 `{{operation}} {{table}}` 涉及特殊行为，detector 无法自动推断 DB 约束
- **典型例子**：触发器触发、存储过程调用、软删除标记、乐观锁版本号
- **来源证据**：{{evidence}}
- **验证建议**：
  - [ ] 读 Entity 注释或 Javadoc
  - [ ] 在 db_asserts 中增加"状态确认"查询
- **风险等级**：高 / 中 / 低

---

## 建议优先处理

> 按风险等级排序的 Top N 澄清项，处理后可显著提升场景覆盖质量。

| ID | 问题简述 | 风险 | 类型 |
|----|---------|------|------|
| {{top_clarifications}} | | | |

---

## 不做什么

- 不跳过待澄清项，全部列在这里
- 不把假设写成事实（Evidence Contract: inference ≠ fact）
- 不伪造代码证据
- 不阻塞建模流程（缺失项用 LIMITATIONS 标注，场景先按已知信息生成）
