# api-scenario-modeler v0.4.0

`api_registry.json` → 正向场景 YAML（正常/异常断言用例自动生成）。

## 职责
- 生成主链路正向场景（CRUD 正常流）
- 异常断言场景（错误码、边界）
- 策略：`auto`（change_driven）/ `functional_binding`（functional）/ `odg_topology`（full）
- 步骤均携带 `_api_id` + `evidence_kind`（P1-1 契约）

## 用法
```bash
python scripts/modeler.py \
    --registry ./out/analyzer/enriched_registry.json \
    --odg ./out/analyzer/odg.json \
    --strategy odg_topology \
    --output ./out/modeler \
    [--change-context ./out/analyzer/change_context.json] \
    [--user-stories stories.yaml]
```

### 参数
| 参数 | 说明 |
|---|---|
| `--registry` | `enriched_registry.json`（必填） |
| `--odg` | `odg.json`（必填） |
| `--strategy` | `auto` / `functional_binding` / `odg_topology` |
| `--change-context` | `change_context.json`（change_driven 用） |
| `--user-stories` | 用户故事 yaml（functional 用） |

## 依赖
运行时依赖：`PyYAML`。

## 流程资产盘点与确认（flow_assets）
`flow_chains.yaml` 的「草稿 / 待确认 / 已发布」状态可通过 CLI 盘点，默认只读；
只有 `confirm` 子命令会写回 `flow_chains.yaml`（行级编辑，保留注释与格式）：

```bash
# 列出每条链状态与发布率（自动发现同目录/当前目录的 flow_plan.json）
python scripts/flow_assets.py list --chains flow_chains.yaml \
    [--plan pipeline_output/modeler/flow_plan.json] [--json]

# 统计摘要（JSON）
python scripts/flow_assets.py stats --chains flow_chains.yaml

# 人工确认某条链（写入 confirmed: true；--dry-run 只预览）
python scripts/flow_assets.py confirm order_cancel_flow --chains flow_chains.yaml
```

## 输出
- `scenarios/main/*.yaml`：正向场景（每接口一组）
- `scenario_summary.json`：生成统计
