# modeling_notes.markdown.tpl — 建模说明文档

```markdown
# 场景建模说明 — {{project_name}}

> 建模时间：{{generated_at}}
> 输入：{{api_registry_path}} / {{odg_path}}
> 产出场景数：{{scenario_count}}
> Breaking Change 感知：{{diff_report_summary}}

---

## ⚠️ Breaking Change 摘要（若有 diff_report）

{{breaking_change_section}}

---

## 一、后端 API 全景

{{api_registry_summary_table}}

---

## 二、场景清单

| ID | 场景名 | Priority | 覆盖接口数 | 覆盖表数 |
|----|--------|----------|------------|----------|
{{scenarios_index_table}}

---

## 三、每个场景详细说明

### {{scenario_id}}

**目标**：{{scenario_goal}}
**Priority**：{{priority}}
**角色**：{{roles}}

**步骤列表**：
{{steps_flow_table}}

**变量流转 DAG**（Mermaid）：
```mermaid
graph LR
{{variable_flow_mermaid}}
```

**DB 断言点**：
{{db_asserts_list}}

---

## 四、ODG 拓扑覆盖

```mermaid
graph LR
{{odg_coverage_mermaid}}
```

**已覆盖节点**：{{covered_nodes}}
**未覆盖节点**：{{uncovered_nodes}}
**覆盖率**：{{coverage_percentage}}

---

## 五、存疑点清单

| # | 存疑点 | 影响 | 来源 |
|---|--------|------|------|
{{doubtful_points_from_detector}}

---

## 六、Runner 执行提示

- 基础 URL：{{base_url}}
- 数据库：{{db_connection}}
- 鉴权：{{auth_strategy_description}}
- 异步接口：{{async_interfaces_hint}}
```