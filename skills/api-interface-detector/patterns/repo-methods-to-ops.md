# Repository 方法 → DB 操作映射

Spring Data JPA / MyBatis 的 Repository 方法名本身就是查询意图的 DSL。下表是常见方法前缀/关键字到 DB 操作类型的映射。

## 1. Spring Data JPA — 派生查询方法

| 方法关键字 | 推断 DB 操作 | 说明 |
|---|---|---|
| `findBy...` / `queryBy...` / `readBy...` | **READ** | 单条查询 |
| `findAll...` / `list...` / `getAll...` | **READ** | 批量查询 |
| `countBy...` / `existsBy...` | **READ** | 聚合查询 |
| `save()` / `saveAll()` / `insert()` / `create()` | **INSERT**（若 id 不存在）或 **UPDATE**（若 id 存在） | JPA 自带 |
| `delete()` / `deleteBy...` / `removeBy...` | **DELETE** | 删除 |
| `updateBy...` | **UPDATE** | 自定义更新 |
| `@Modifying` + `@Query("update ...")` | **UPDATE** | 显式更新 |
| `@Modifying` + `@Query("delete ...")` | **DELETE** | 显式删除 |
| `@Query` + `nativeQuery = true` | 按 SQL 关键字推断 | INSERT / UPDATE / DELETE / SELECT |

## 2. MyBatis — XML Mapper

| XML 标签 | DB 操作 |
|---|---|
| `<select id="xxx">` | **READ** |
| `<insert id="xxx">` | **INSERT** |
| `<update id="xxx">` | **UPDATE** |
| `<delete id="xxx">` | **DELETE** |

## 3. JdbcTemplate / NamedParameterJdbcTemplate

| 方法调用 | DB 操作 |
|---|---|
| `.queryForObject()` / `.query()` / `.queryForList()` | **READ** |
| `.update("INSERT ...")` | **INSERT** |
| `.update("UPDATE ...")` | **UPDATE** |
| `.update("DELETE ...")` | **DELETE** |
| `.batchUpdate()` | 按 SQL 关键字推断 |

## 4. 映射示例（api_registry.json 中 db.tables_touched 字段）

```json
{
  "controller": "ProjectController",
  "db": {
    "tables_touched": [
      { "table": "projects", "operation": "INSERT", "via": "projectRepository.save()" },
      { "table": "users",    "operation": "READ",   "via": "userRepository.findById()" },
      { "table": "project_members", "operation": "INSERT", "via": "projectMemberRepository.save()" }
    ]
  }
}
```

## 5. 事务边界

- 标注了 `@Transactional` 的 Service 方法内调用的所有 Repository 操作 → 归为同一事务单元
- 无事务注解的写操作 → 标记 `autocommit = true`
- 跨表写操作 + 无 `@Transactional` → **存疑点**（detector 需在 doubts 中上报）