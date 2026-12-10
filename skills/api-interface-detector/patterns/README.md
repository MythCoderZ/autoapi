# api-interface-detector patterns 索引

源码提取阶段的匹配与提取模式。按用途分组：

| 文件 | 说明 |
|------|------|
| [java-annotations.md](java-annotations.md) | Controller/Service/Entity 注解与关键字锚点匹配 |
| [repo-methods-to-ops.md](repo-methods-to-ops.md) | Repository 方法名 → DB 操作（INSERT/READ/UPDATE/DELETE）映射 |
| [constraints-extraction.md](constraints-extraction.md) | `@Size/@Min/@Max/@Pattern/@Email` 等字段约束提取 |
| [frontend-scan-patterns.md](frontend-scan-patterns.md) | axios/fetch 前端调用扫描正则 |
| [security-patterns.md](security-patterns.md) | SecurityConfig + JWT 鉴权自动发现 |
