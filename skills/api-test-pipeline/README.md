# api-test-pipeline v0.5.0

全链路编排：detector → impact-analyzer → modeler → neg_modeler → runner → reports。

## 流水线模式
| 模式 | 触发 | 流程 |
|---|---|---|
| `change_driven` | git 分支/ diff | git diff → detector → analyzer → modeler(auto) + neg_modeler → runner |
| `functional` | 用户故事 | user_stories → detector → analyzer → modeler(functional_binding) + neg_modeler → runner |
| `full` | 仓库 | detector → analyzer → modeler(odg_topology) + neg_modeler → runner |

## 用法
```bash
python scripts/orchestrator.py \
    --pipeline change_driven \
    --repo-path F:\git\my-backend \
    --branch feature/x \
    --runner engine \
    --base-url http://localhost:8080 \
    --output ./pipeline_output
```

### 参数
| 参数 | 说明 |
|---|---|
| `--pipeline` | `change_driven` / `functional` / `full` |
| `--repo-path` | 后端仓库路径（必填） |
| `--branch` / `--git-diff` | change_driven 变更来源 |
| `--user-stories` | functional 用户故事 |
| `--runner` | `engine` / `codegen` |
| `--focus` | 定向扫描 glob（透传 detector，P1-2） |
| `--frontend` | 前端路径（透传 detector 交叉验证，P1-2） |
| `--skip-detector` / `--skip-analyzer` | 复用上次产物 |

## 依赖
运行时依赖：`PyYAML`。
可选：`requests`、`jsonschema`（engine 执行阶段）。

### 依赖锁（CI）
`constraints.txt` 固定了已回归通过的依赖版本。CI 安装时用 `-c` 约束，避免上游新版本引入非预期行为：

```bash
python -m pip install -c skills/api-test-pipeline/constraints.txt \
    PyYAML jsonschema requests Jinja2 pytest tree-sitter tree-sitter-java
```
升级依赖时同步更新 `constraints.txt` 并重跑 `python -m pytest skills/api-test-pipeline/tests -q`。

## 输出
- `pipeline_summary.json`：各阶段 OK/FAIL 汇总
- `detector/`、`analyzer/`、`modeler/`、`neg_modeler/`、`engine|codegen/`
- `feedback/feedback.json`：Runner→Analyzer 闭环（边成功率、Wilson 下界）
