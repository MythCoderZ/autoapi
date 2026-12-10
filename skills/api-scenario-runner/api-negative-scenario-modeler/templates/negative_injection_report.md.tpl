# 负向场景注入清单（Negative Injection Report）

> 由 api-negative-scenario-modeler 产出
> 时间: {{generated_at}}
> registry_hash: {{registry_hash}}
> odg_hash: {{odg_hash}}
> change_impact_hash: {{change_impact_hash}}

## 摘要

| 指标 | 数值 |
|------|------|
| 负向规则总数 | {{total_rules}} |
| ✅ 自动注入 (fact) | {{auto_injected_count}} |
| ⚠️ 建议注入 (inference) | {{suggested_count}} |
| ❌ 跳过 | {{skipped_count}} |
| 调用图回归链路 | {{regression_chains_count}} |
| 待澄清项 | {{clarifications_count}} |

## 一、自动注入清单（evidence_kind=fact）

{{#each auto_injected_rules}}
### {{@index}}. {{this.rule}} → {{this.interface_id}}

- **规则来源**: {{this.rule_source}}
- **接口**: {{this.interface.method}} {{this.interface.path}}
- **expected_status**: {{this.expected_status}}
- **产出文件**: `scenarios/negative/{{this.output_file}}`
{{/each}}

## 二、建议注入清单（evidence_kind=inference）

{{#each suggested_rules}}
### {{@index}}. {{this.rule}} → {{this.interface_id}}

- **置信度**: {{this.confidence}}
- **建议验证方式**: {{this.suggested_verification}}
- **产出文件**: `scenarios/negative/{{this.output_file}}`
{{/each}}

## 三、跳过清单 + 原因

{{#each skipped_rules}}
- **{{this.rule}} → {{this.interface_id}}**: {{this.skip_reason}}
{{/each}}

## 四、调用图传递影响回归链路

{{#each regression_chains}}
### 链路 {{@index}}: 变更接口 {{this.changed_interface}}

| 顺序 | 接口 | 边类型 | evidence_kind |
|------|------|--------|---------------|
{{#each this.chain}}
| {{@index}} | {{this.method}} {{this.path}} | {{this.edge_type}} | {{this.evidence_kind}} |
{{/each}}

- **产出文件**: `scenarios/regression/{{this.output_file}}`
- **最低测试维度**: {{this.minimum_test_dimensions}}
{{/each}}

## 五、待澄清项

{{#each clarifications}}
### CL-{{@index}}: {{this.title}}

- **来源 Skill**: {{this.source_skill}}
- **evidence_kind**: {{this.evidence_kind}}
- **问题**: {{this.question}}
- **建议操作**: {{this.suggestion}}
{{/each}}
