# api-interface-detector v0.5.0

Spring Boot / FastAPI **源码** → `api_registry.json` 接口知识库（源码级静态分析，无需运行应用）。

## 职责
- Controller 接口扫描（全量 or 定向 `--focus`）
- Service / Repository 链路推断
- Entity 表结构 + 外键链
- 鉴权 + Auto-login 发现
- OpenAPI 3.0 Spec 生成
- 前端调用链交叉验证（`--frontend`）
- Evidence Contract 审计

## 用法
```bash
python scripts/detector.py \
    --backend F:\git\my-backend \
    --output ./out/detector \
    [--focus "**/controller/**"] \
    [--frontend F:\git\my-frontend] \
    [--gateway ./gateway.yaml] \
    [--feedback ./out/feedback/feedback.json]
```

### 参数
| 参数 | 说明 |
|---|---|
| `--backend` | Spring Boot 项目根目录（必填） |
| `--frontend` | 前端项目路径（逗号分隔），axios/fetch 调用链交叉验证 |
| `--gateway` | API Gateway 配置路径（Spring Cloud Gateway / Kong） |
| `--focus` | 定向扫描 glob（逗号分隔） |
| `--feedback` | runner/pipeline 产出的 feedback.json，剪枝/晋升链路 |

## 依赖
运行时依赖：`PyYAML`。
可选增强：`tree-sitter`、`tree-sitter-java`（缺失时降级为正则扫描，**不做自动安装**，见根 `bootstrap.py`）。

## 输出
- `api_registry.json`：接口知识库
- `openapi3.json`：OpenAPI 3.0 Spec
- `detector_report.json`：完整性自检报告
