# breaking_change.markdown.tpl — Breaking Change 影响分析

```markdown
# Breaking Change 影响分析

> diff_report 来源：{{prev_registry}} → {{current_registry}}
> 对比时间：{{generated_at}}

---

## 🔴 Breaking Changes（{{breaking_count}} 条）

| # | 类型 | 接口 | 影响字段 | 影响 | 处理建议 |
|---|------|------|----------|------|----------|
{{breaking_table}}

---

## 🟧 Major Changes（{{major_count}} 条）

| # | 类型 | 接口 | 说明 |
|---|------|------|------|
{{major_table}}

---

## 场景受影响分析

| 场景 ID | 受影响 steps | 需要修改 | 优先级 |
|---------|-------------|----------|--------|
{{impacted_scenarios_table}}

---

## 自动化修正脚本建议

{{auto_fix_suggestions}}
```