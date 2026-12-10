# Drift 检测对比维度 + Breaking Change 严重级别

api-interface-detector Step 7 产出 diff_report 时，按下列维度做前后版本对比，每个维度有独立的严重级别。

## 0. 自动化检测脚本

impact-analyzer 可调用 `scripts/detect_breaking_changes.py`（纯 Python 标准库，零依赖）自动完成本文件定义的全部对比逻辑：

```bash
# 方式 A：直接对比两个 api_registry.json 文件
python scripts/detect_breaking_changes.py \
  --old old_version/api_registry.json \
  --new new_version/api_registry.json \
  --output diff_report.json

# 方式 B：git 历史对比模式（自动识别 registry/openapi.json 变更）
python scripts/detect_breaking_changes.py --git \
  --repo /path/to/repo --range HEAD~3..HEAD \
  --output diff_report.json

# 方式 C：OpenAPI 3.x spec 对比
python scripts/detect_breaking_changes.py \
  --old old_openapi.json --new new_openapi.json
```

脚本产出的 JSON 格式完全兼容本文件 §5 的 diff_report schema，impact-analyzer 的 Step 4 可直接消费。LLM 在 Step 4 中应优先调用此脚本获取结构化 breaking_changes，再补充源码级的逻辑变化（§4）。

## 1. 接口契约变化（breaking_changes 主要来源）

| 变化 | 级别 | 说明 |
|---|---|---|
| **接口路径移除** | 🟥 breaking | 前端/调用方直接 404 |
| **HTTP 方法变更** | 🟥 breaking | 如 POST → GET，请求体不再被接受 |
| **请求 body 必填字段新增** | 🟥 breaking | 旧调用方缺少该字段 → 400 |
| **请求 body 字段移除** | 🟥 breaking | 如果被 Controller 逻辑依赖（@Valid + @NotNull） |
| **请求 body 字段类型变更** | 🟧 major | 如 String → Integer，部分客户端兼容 |
| **响应字段移除** | 🟥 breaking | 前端读取该字段 → undefined/崩溃 |
| **响应字段类型变更** | 🟧 major | 同上 |
| **字段可选 → 必填** | 🟥 breaking | 入参校验升级 |
| **字段名称变更** | 🟥 breaking | 序列化/反序列化全部失效 |
| **新增可选字段** | 🟩 minor | 向后兼容 |
| **响应 HTTP 状态码语义变更** | 🟧 major | 如 200 → 201 或 400 → 422 |
| **Header 要求变更** | 🟥 breaking | 新增必填 Header 或移除旧 Header 处理 |

## 2. 数据库变化

| 变化 | 级别 | 说明 |
|---|---|---|
| **表移除** | 🟥 breaking | 所有 CRUD 接口失效 |
| **列移除** | 🟥 breaking | Entity 字段引用失效 → 运行时异常 |
| **列类型变更（收窄）** | 🟧 major | 如 BIGINT → INT，大值溢出 |
| **列类型变更（放宽）** | 🟩 minor | 如 INT → BIGINT |
| **列 NOT NULL 升级** | 🟥 breaking | 旧数据可能违反约束 |
| **列默认值变更** | 🟩 minor | 低风险 |
| **FK 关系新增** | 🟧 major | 写入时必须满足被引用记录存在 |
| **FK 关系移除** | 🟩 minor | 允许孤立数据 |
| **索引移除** | 🟩 minor（性能） | 不影响功能 |

## 3. 鉴权规则变化

| 变化 | 级别 | 说明 |
|---|---|---|
| **permitAll → authenticated** | 🟥 breaking | 原有免登接口突然需鉴权 |
| **authenticated → permitAll** | 🟩 info | 安全收敛（但可能是误操作） |
| **role 要求收紧** | 🟥 breaking | hasRole("USER") → hasRole("ADMIN") |
| **role 要求放宽** | 🟩 info | |
| **JWT payload 字段变更** | 🟧 major | 如从 `sub` 改为 `userId` → Filter 解析断裂 |

## 4. 执行逻辑变化（只能粗略识别）

| 变化 | 识别方式 | 级别 |
|---|---|---|
| Service 方法签名变更 | AST 解析方法签名对比 | 🟧 major |
| Repository save 逻辑改变 | 表 touched 的变化 | 🟨 info |
| 新增 @Transactional 边界 | 事务范围变化 | 🟨 info |

## 5. diff_report.json 的 breaking_changes 数组格式

```json
{
  "breaking_changes": [
    {
      "type": "request_field_removed",
      "api": "POST /api/projects/{id}/graph",
      "field": "modelConfig",
      "severity": "breaking",
      "impact": "旧客户端依赖此字段传递图谱模型配置，当前版本已无 @RequestBody，将返回 400 或忽略配置"
    },
    {
      "type": "auth_change",
      "api": "GET /api/graphs/{id}",
      "severity": "breaking",
      "impact": "此接口从 permitAll 变更为 authenticated，未带 Token 的前端调用将收到 401"
    }
  ]
}
```

## 6. modeler 消费策略

| diff_report 中的变化 | modeler 侧应对 |
|---|---|
| breaking_changes 非空 | 在 modeling_notes.md 顶部插入 ⚠️ Breaking Change 摘要 |
| 某个接口被移除 | 从 ODG 和 scenario 中剔除相关 step |
| 某个接口的请求字段新增必填 | 在 scenario yaml 的 request.body 中补填，或标记为 strategy: random |
| auth 规则变化 | 更新 scenario yaml 的 auth_ref 字段 |