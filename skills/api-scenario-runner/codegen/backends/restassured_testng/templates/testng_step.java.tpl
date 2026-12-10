// scenario-step-{step_index}
@Test(groups = "{{priority}}", {test_extra_attrs}dependsOnMethods = {depends_on_methods},
      dependsOnGroups = {depends_on_java_groups},
      description = "Step {step_index}: {step_name}  ({method} {path})")
public void test_{method_prefix}{step_name_snake_case}() throws Exception {{

{soft_assert_decl_java}

{request_prepare_java}

    // ── 阶段3 自愈包装：断言失败/可恢复状态码时按配置重试 ──
    {self_heal_wrap_open_java}
    {request_execute_java}

    // ── producer 响应缓存（供 ${ctx:API:FIELD} 引用） ──
    {context_store_java}

    // ── 可恢复状态码 gate（命中即触发自愈重试；在 status 断言前判断） ──
    {self_heal_status_gate_java}

    // ── HTTP status 断言 ──
    {status_assertion_java}

    // ── Response body JSONPath 断言 ──
    {jsonpath_assertions_java}

    // ── Header 断言 ──
    {header_assertions_java}

    // ── Schema 断言（RestAssured JsonSchemaValidator） ──
    {schema_assertion_java}

    // ── 提取变量注入 vars ──
    {extract_vars_java}

    // ── DB 断言 ──
    {db_asserts_java}

    soft.assertAll();
    {self_heal_wrap_close_java}
}}
