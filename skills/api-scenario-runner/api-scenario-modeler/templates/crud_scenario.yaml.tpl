# CRUD 生命周期模板

适用于同一个 Entity 有完整 Create + Read-Single + Read-List + Update + Delete 接口组的场景。

## 适用条件（必须同时满足）

1. api_registry.json 中存在同一 entity 对应的 5 种 HTTP method：
   - POST（Create）→ db.tables_touched[].operation = INSERT
   - GET by id（Read-Single）→ db.tables_touched[].operation = READ + param 含 id
   - GET list（Read-List）→ db.tables_touched[].operation = READ + 无 id param 或带分页
   - PUT/PATCH by id（Update）→ db.tables_touched[].operation = UPDATE
   - DELETE by id（Delete）→ db.tables_touched[].operation = DELETE

## YAML 模板（变量占位）

```yaml
scenario_id: scenario_crud_{entity_snake_case}
description: |
  {entity_display_name} CRUD 完整生命周期验证
  覆盖：创建 → 查询单个 → 查询列表 → 更新 → 删除 → 验证已删除
priority: P0

variables:
  - name: new_{entity}_name
    value: "test-{uuid}"
    strategy: uuid
  - name: update_{entity}_name
    value: "updated-{uuid}"
    strategy: uuid
  - name: auto_token
    value: ""
    strategy: literal

on_failure: abort

setup:
  db_cleanup_before:
    - "DELETE FROM {table_name} WHERE name LIKE 'test-%'"

teardown:
  db_cleanup_after:
    - "DELETE FROM {table_name} WHERE name LIKE 'test-%'"

steps:
  # ── Step 0: 鉴权过渡 ──
  - name: login
    method: POST
    path: {login_endpoint}
    request:
      headers:
        "Content-Type": "application/json"
      body: {default_login_body}
    extract:
      - name: auto_token
        jsonpath: "{token_jsonpath}"

  # ── Step 1: Create ──
  - name: create_{entity}
    method: POST
    path: {create_endpoint}
    auth_ref: auto_token
    request:
      headers:
        "Content-Type": "application/json"
      body:
        {entity_name_field}: "${new_{entity}_name}"
        {other_fields}
    extract:
      - name: {entity}_id
        jsonpath: "{id_jsonpath}"
    assertions:
      # 默认 200：统一响应包装类项目（AjaxResult/CommonResult）HTTP 状态恒为 200，
      # 仅当 registry 中 response.status_code 有 @ResponseStatus/ResponseEntity 证据时才改为 201/204
      status_code: 200
      jsonpath:
        - path: "{id_jsonpath}"
          operator: exists
          message: "Create 应返回新记录 ID"
    db_asserts:
      - table: {table_name}
        column: id
        operator: exists
        expect: "${{entity}_id}"
        description: "验证 DB 中新增记录"

  # ── Step 2: Read-Single ──
  - name: get_{entity}_by_id
    method: GET
    path: {read_single_endpoint}
    auth_ref: auto_token
    assertions:
      status_code: 200
      jsonpath:
        - path: "{name_jsonpath}"
          operator: eq
          expected: "${new_{entity}_name}"
    db_asserts:
      - table: {table_name}
        column: name
        operator: eq
        expect: "${new_{entity}_name}"

  # ── Step 3: Read-List ──
  - name: list_{entity}s
    method: GET
    path: {read_list_endpoint}
    auth_ref: auto_token
    assertions:
      status_code: 200
      jsonpath:
        - path: "{list_path}"
          operator: exists

  # ── Step 4: Update ──
  - name: update_{entity}
    method: {update_method}
    path: {update_endpoint}
    auth_ref: auto_token
    request:
      headers:
        "Content-Type": "application/json"
      body:
        {entity_name_field}: "${update_{entity}_name}"
    assertions:
      status_code: 200
    db_asserts:
      - table: {table_name}
        column: name
        operator: eq
        expect: "${update_{entity}_name}"

  # ── Step 5: Delete ──
  - name: delete_{entity}
    method: DELETE
    path: {delete_endpoint}
    auth_ref: auto_token
    assertions:
      status_code: 200

  # ── Step 6: 验证已删除 ──
  - name: get_deleted_{entity}_should_fail
    method: GET
    path: {read_single_endpoint}
    auth_ref: auto_token
    assertions:
      status_code: 404
    db_asserts:
      - table: {table_name}
        column: id
        operator: not_exists
        expect: "${{entity}_id}"
        description: "验证 DB 中记录已删除"
```

## 反例外（非 CRUD 模板自动生成）

当 Entity 只对应部分方法（如只读 Entity 只有 GET），CRUD 模板降级为：
- 缺 Create → 用 setup.db_cleanup_before 准备测试数据
- 缺 Update → 跳过 Step 4
- 缺 Delete → teardown 用 db_cleanup_after 替代 Step 5/6

此时 coverage_gap_report 会将缺失方法标记为缺口。