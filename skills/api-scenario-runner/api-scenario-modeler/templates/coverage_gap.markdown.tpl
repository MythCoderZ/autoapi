# coverage_gap.markdown.tpl — 覆盖率缺口报告

```markdown
# 覆盖率缺口报告 — {{project_name}}

> 报告时间：{{generated_at}}
> 场景总数：{{scenario_count}}
> API 总数：{{total_interfaces}}
> DB 表总数：{{total_tables}}

---

## 一、总体覆盖率

| 维度 | 已覆盖 | 总计 | 覆盖率 |
|------|--------|------|--------|
| 接口（ODG 节点） | {{covered_interfaces}} | {{total_interfaces}} | {{interface_coverage}} |
| DB 表 | {{covered_tables}} | {{total_tables}} | {{table_coverage}} |
| HTTP Method | {{covered_methods}} | {{total_methods}} | {{method_coverage}} |

---

## 二、未覆盖接口清单

| 接口 | Controller | DB 写操作 | 优先级建议 | 建议场景 |
|------|-----------|-----------|------------|----------|
{{uncovered_interfaces_table}}

---

## 三、未覆盖 DB 表清单

| 表名 | Entity | FK 来源 | 影响接口数 | 建议 |
|------|--------|---------|------------|------|
{{uncovered_tables_table}}

---

## 四、ODG 未覆盖边

| 边 from | 边 to | 依赖类型 | 建议场景补充 |
|---------|-------|----------|-------------|
{{uncovered_edges_table}}

---

## 五、CRUD 缺口

{{crud_gaps_section}}

---

## 六、反例缺口

{{exception_gaps_section}}
```