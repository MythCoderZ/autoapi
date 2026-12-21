# api-impact-analyzer v0.4.0

接口变更影响分析（ODG 调用图 + breaking 判定 + 前端调用链交叉验证）。

## 职责
- 构建 ODG（Operational Dependency Graph）调用图
- 变更驱动（`--git-diff`）识别 breaking / 波及范围
- 前端调用链（axios/fetch）交叉验证
- 可选：GitHub PR 安全工作区准备 + 变更测试范围报告（Mode A/B，P0/P1/P2 分级）
- 输出 `enriched_registry.json`、`odg.json`、`change_context.json`

## 用法
```bash
python scripts/analyzer.py \
    --registry ./out/detector/api_registry.json \
    --output ./out/analyzer \
    [--pipeline-mode change_driven|full] \
    [--git-diff main...feature/x] \
    [--change-context ./out/analyzer/change_context.json] \
    [--repo-path F:\git\my-backend]
```

### 参数
| 参数 | 说明 |
|---|---|
| `--registry` | detector 产物 `api_registry.json`（必填） |
| `--pipeline-mode` | `change_driven`（读 git diff）/ `full`（全量拓扑） |
| `--git-diff` | 变更范围，如 `main...feature/x` |
| `--change-context` | 已有的 `change_context.json`（structured 模式，schema 须与本 skill 产出一致） |
| `--repo-path` | 后端仓库路径（用于定位变更文件） |

### GitHub PR / 变更测试范围报告
```bash
# 1) PR URL → 安全 detached worktree（只做 fetch + worktree add，不切用户分支）
python scripts/prepare_pr_workspace.py --pr-url https://github.com/owner/repo/pull/123

# 2) 用返回的 range 跑影响分析
python scripts/analyzer.py --registry ./out/detector/api_registry.json \
    --output ./out/analyzer --pipeline-mode change_driven \
    --git-diff "<merge_base>...<head_sha>" --repo-path "<workspace>"
```
报告写法见 [references/report-template.md](references/report-template.md) 与 [references/impact-and-test-guide.md](references/impact-and-test-guide.md)。


## 依赖
运行时依赖：`PyYAML`（经根 `bootstrap.py` 统一校验）。

## 输出
- `enriched_registry.json`：富化接口知识库（含影响面）
- `odg.json`：操作依赖图
- `change_context.json`：变更上下文（change_driven 模式）。`selection_granularity`
  标明 Controller 变更的选择粒度：`method_level`（按 `git diff -U0` 行号定位到具体
  方法）/ `class_level`（纯删除、结构性变更或无法解析 diff 时整类回退）/ `mixed`；
  回退明细见 `selection_notes`。
