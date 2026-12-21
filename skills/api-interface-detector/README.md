# api-interface-detector v5.3

Spring Boot / FastAPI **源码** → `api_registry.json` 接口知识库（源码级静态分析，无需运行应用）。

## 职责
- Controller 接口扫描（全量 or 定向 `--focus`）
- Service / Repository 链路推断
- Entity 表结构 + 外键链
- 鉴权 + Auto-login 发现
- OpenAPI 3.0 Spec 生成
- 前端调用链交叉验证（`--frontend`）
- 候选业务流程链路（`api_flows.md`）与链路指标（`flow_metrics.py`）
- Evidence Contract 审计

## 用法
```bash
python scripts/detector.py \
    --backend F:\git\my-backend \
    --output ./out/detector \
    [--focus "**/controller/**"] \
    [--frontend F:\git\my-frontend] \
    [--gateway ./gateway.yaml] \
    [--feedback ./out/feedback/feedback.json] \
    [--business-knowledge ./business_knowledge.json] \
    [--request-constraints] [--incremental] [--no-implicit-constraints]
```

### 参数
| 参数 | 说明 |
|---|---|
| `--backend` | Spring Boot 项目根目录（必填） |
| `--frontend` | 前端项目路径（逗号分隔），axios/fetch 调用链交叉验证 |
| `--gateway` | API Gateway 配置路径（Spring Cloud Gateway / Kong） |
| `--focus` | 定向扫描 glob（逗号分隔） |
| `--feedback` | runner/pipeline 产出的 feedback.json，Wilson 下界剪枝/晋升链路 |
| `--llm-confirm` | 可选 RBCTest OC Confirmation 阶段的 LLM 语义确认（未接入时回退规则） |
| `--request-constraints` | 把 `@Size/@Pattern/@Min/@Max` 等约束写入 `request.body_fields[].constraints`（默认关闭） |
| `--business-knowledge` | 人工确认业务知识库；合并优先级 人工确认 > 源码推断 > 机器反馈 |
| `--no-business-knowledge` | 关闭人工业务知识合并（默认开启） |
| `--incremental` | 增量接口索引：复用输出目录下 `api_registry.json` 的 first_seen/last_seen 标注新增/变更/消失 |
| `--no-implicit-constraints` | 关闭隐式约束探测（默认开启：软删除/乐观锁/唯一键/配置默认值/事务·定时·MQ） |

## 依赖
运行时依赖：`PyYAML`。
可选增强：`tree-sitter`、`tree-sitter-java`（缺失时降级为正则扫描，**不做自动安装**，见根 `bootstrap.py`）。

## 输出
- `api_registry.json`：接口 + DB 操作 + 表结构 + 鉴权 + 约束 知识库
- `api_knowledge_base.md`：人类可读全景知识库
- `openapi.json`：OpenAPI 3.0 Spec
- `api_flows.md`：候选业务流程链路（表因果 / 前端顺序 / 字段级参数依赖）
- `frontend_flows.json`：前端 then/条件分支/await 序列边，及映射到后端 api_id 的边

## 脚本索引（scripts/）
| 脚本 | 职责 |
|---|---|
| `detector.py` | 主流程：源码 → api_registry.json |
| `ast_scanner.py` | 轻量 AST / 结构扫描辅助 |
| `tree_sitter_loader.py` | tree-sitter 可选解析器加载（缺失时降级正则） |
| `implicit_constraints.py` | 隐式约束探测（软删除/乐观锁/唯一键/配置默认值/事务·定时·MQ） |
| `business_knowledge.py` | 人工业务知识库合并 |
| `flow_outputs.py` | api_flows.md / 流程图等链路产物输出 |
| `flow_rules.py` | 字段级匹配规则（与 impact-analyzer 共享的单一事实来源） |
| `flow_metrics.py` | 链路统一指标、离线快照与重放回归门禁 |
| `frontend_detector.py` | 前端 axios/fetch 调用扫描 |
| `frontend_backend_matcher.py` | 前端调用 → 后端 api_id 映射 |
