# Clarifications

## 表名来源为 path_inference（未生成 DB 断言）

- `files` ← GET /api/files/{filename:.+}@FileController:34（路径推断，需人工确认表名）
- `pings` ← GET /api/public/ping@PublicController:30（路径推断，需人工确认表名）
- `products` ← GET /api/public/products/{id}@PublicController:43（路径推断，需人工确认表名）
- `mes` ← GET /api/users/me@UserController:31（路径推断，需人工确认表名）
- `users` ← GET /api/users/{id}@UserController:42（路径推断，需人工确认表名）
