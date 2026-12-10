# 负向场景注入报告

- 接口总数: 32
- 负向规则总数: 287
- 平均每接口: 9.0
- 产出负向场景文件: 32

## N1~N8 规则分布

- N1_001: 27 次
- N1_002: 12 次
- N1_003: 5 次
- N2_001: 25 次
- N2_002: 25 次
- N2_003: 25 次
- N3_001: 21 次
- N3_002: 21 次
- N3_003: 21 次
- N4_001: 11 次
- N5_001: 3 次
- N5_002: 2 次
- N5_003: 4 次
- N6_001: 11 次
- N7_001: 21 次
- N7_002: 21 次
- N8_001: 32 次

## 接口级负向清单


### GET /api/addresses@AddressController:34

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### POST /api/addresses@AddressController:39

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N4_001] 重复创建（唯一约束冲突） → expect 409 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### PUT /api/addresses/{id}@AddressController:45

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_002] path 参数非法值 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N5_001] 更新不存在记录 → expect 404 (evidence=inference)
- [N6_001] 跨用户数据隔离 → expect 403 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### DELETE /api/addresses/{id}@AddressController:52

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_002] path 参数非法值 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N5_002] 删除不存在记录 → expect 404 (evidence=inference)
- [N6_001] 跨用户数据隔离 → expect 403 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/admin/users@AdminController:52

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_003] query 参数缺失/非法 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### PUT /api/admin/users/{id}/role@AdminController:60

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_002] path 参数非法值 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N5_001] 更新不存在记录 → expect 404 (evidence=inference)
- [N6_001] 跨用户数据隔离 → expect 403 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### POST /api/admin/products@AdminController:66

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N4_001] 重复创建（唯一约束冲突） → expect 409 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### PUT /api/admin/products/{id}@AdminController:71

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_002] path 参数非法值 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N5_001] 更新不存在记录 → expect 404 (evidence=inference)
- [N6_001] 跨用户数据隔离 → expect 403 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### DELETE /api/admin/products/{id}@AdminController:77

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_002] path 参数非法值 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N5_002] 删除不存在记录 → expect 404 (evidence=inference)
- [N6_001] 跨用户数据隔离 → expect 403 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/admin/orders@AdminController:83

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_003] query 参数缺失/非法 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/admin/stats@AdminController:91

- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### DELETE /api/admin/cache@AdminController:96

- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### POST /api/auth/register@AuthController:29

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N4_001] 重复创建（唯一约束冲突） → expect 409 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### POST /api/auth/login@AuthController:34

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N4_001] 重复创建（唯一约束冲突） → expect 409 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### POST /api/auth/refresh@AuthController:39

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N4_001] 重复创建（唯一约束冲突） → expect 409 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### POST /api/auth/logout@AuthController:45

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N4_001] 重复创建（唯一约束冲突） → expect 409 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/coupons@CouponController:30

- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### POST /api/coupons/{id}/claim@CouponController:35

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_002] path 参数非法值 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N4_001] 重复创建（唯一约束冲突） → expect 409 (evidence=inference)
- [N6_001] 跨用户数据隔离 → expect 403 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/coupons/mine@CouponController:41

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### POST /api/files/upload@FileController:29

- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N4_001] 重复创建（唯一约束冲突） → expect 409 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/files/{filename:.+}@FileController:34

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_002] path 参数非法值 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N6_001] 跨用户数据隔离 → expect 403 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N5_003] 查询不存在记录 → expect 404 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### POST /api/orders@OrderController:37

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_003] query 参数缺失/非法 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N4_001] 重复创建（唯一约束冲突） → expect 409 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/orders/mine@OrderController:44

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_003] query 参数缺失/非法 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/orders/{id}@OrderController:53

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_002] path 参数非法值 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N6_001] 跨用户数据隔离 → expect 403 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N5_003] 查询不存在记录 → expect 404 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### POST /api/orders/{id}/pay@OrderController:59

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_002] path 参数非法值 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N4_001] 重复创建（唯一约束冲突） → expect 409 (evidence=inference)
- [N6_001] 跨用户数据隔离 → expect 403 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### POST /api/orders/{id}/cancel@OrderController:65

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_002] path 参数非法值 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N4_001] 重复创建（唯一约束冲突） → expect 409 (evidence=inference)
- [N6_001] 跨用户数据隔离 → expect 403 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/public/ping@PublicController:30

- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/public/products@PublicController:35

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_003] query 参数缺失/非法 → expect 400 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/public/products/{id}@PublicController:43

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_002] path 参数非法值 → expect 400 (evidence=inference)
- [N5_003] 查询不存在记录 → expect 404 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/users/me@UserController:31

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### PUT /api/users/me@UserController:36

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

### GET /api/users/{id}@UserController:42

- [N1_001] 缺失必填参数 → expect 400 (evidence=inference)
- [N1_002] path 参数非法值 → expect 400 (evidence=inference)
- [N2_001] 未授权访问 → expect 401 (evidence=inference)
- [N2_002] 过期/无效 token → expect 401 (evidence=inference)
- [N3_001] body 字段类型错误 → expect 400 (evidence=inference)
- [N3_002] body JSON 格式错误 → expect 400 (evidence=inference)
- [N6_001] 跨用户数据隔离 → expect 403 (evidence=inference)
- [N7_001] 请求体过大 → expect 413 (evidence=inference)
- [N3_003] Content-Type 错误 → expect 415 (evidence=inference)
- [N7_002] 空 body → expect 400 (evidence=inference)
- [N2_003] 空 token → expect 401 (evidence=inference)
- [N5_003] 查询不存在记录 → expect 404 (evidence=inference)
- [N8_001] HTTP 方法不支持 → expect 405 (evidence=inference)

## OWASP TRACEABILITY 摘要

- **API1** Broken Object Level Authorization (BOLA): 20 个接口被覆盖
- **API2** Broken Authentication: 25 个接口被覆盖
- **API3** Broken Object Property Level Authorization (BFLA): 0 个接口被覆盖
- **API4** Unrestricted Resource Consumption: 21 个接口被覆盖
- **API5** Broken Function Level Authorization (BFLA): 36 个接口被覆盖
- **API6** Unrestricted Access to Sensitive Business Flows: 0 个接口被覆盖
- **API7** Server-Side Request Forgery (SSRF): 48 个接口被覆盖
- **API8** Security Misconfiguration: 43 个接口被覆盖
- **API9** Improper Inventory Management: 0 个接口被覆盖
- **API10** Unsafe Consumption of APIs: 0 个接口被覆盖

> 完整矩阵见 `traceability_matrix.md` / `.json`