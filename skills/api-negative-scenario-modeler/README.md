# api-negative-scenario-modeler v0.4.0

`api_registry.json` → 反向场景 YAML（错误/边界/鉴权/回归传播用例自动生成）。

## 职责
- 负向场景：参数错误、边界值、鉴权失败（401/403）
- 回归传播：ODG 调用链波及接口（caller_propagation）
- 异常映射：全局异常处理器 → 状态码
- 步骤均携带 `_api_id` + `evidence_kind`（P1-1 契约）

## 用法
```bash
python scripts/neg_modeler.py \
    --registry ./out/analyzer/enriched_registry.json \
    --odg ./out/analyzer/odg.json \
    --output ./out/neg_modeler \
    [--base-scenarios ./out/modeler] \
    [--change-context ./out/analyzer/change_context.json] \
    [--focus "**/UserController/**"]
```

### 参数
| 参数 | 说明 |
|---|---|
| `--registry` | `enriched_registry.json`（必填） |
| `--odg` | `odg.json`（必填） |
| `--base-scenarios` | modeler 已产出的正向场景目录 |
| `--change-context` | `change_context.json` |
| `--focus` | 聚焦接口 |

## 依赖
运行时依赖：`PyYAML`。

## 输出
- `scenarios/*.yaml`：负向/回归场景
- `injection_report.md`：异常注入报告
- `traceability_matrix.json/.md`：追踪矩阵
