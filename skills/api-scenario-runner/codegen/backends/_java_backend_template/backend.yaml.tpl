# ============================================================
# 新 Java Codegen 后端模板 —— 复制此目录创建新框架
# ============================================================
# 使用步骤：
#   1. 复制 _java_backend_template/ 目录，重命名为你的 framework_id
#      例如：cp -r _java_backend_template company_internal_java
#   2. 修改本文件 backend.yaml：填 framework_id / display_name / dependencies
#   3. 在 templates/ 下放一套 .tpl 模板（参考 restassured_testng 的 7 个模板）
#   4. 在 runner SKILL.md 的 inputs.framework 列表里加上你的 framework_id
# ============================================================

# 必填：唯一标识，小写+下划线，与目录名一致
framework_id: your_framework_id_here

# 必填：显示名
display_name: Your Test Framework (Java)

# 固定：必须是 java
language: java

# 必填：active / draft / deprecated
status: draft

# 必填：版本号
version: "0.1"

# 必填：描述这个后端的适用场景和依赖
description: |
  在此写你的框架说明。
  例如：使用 JUnit5 + OkHttp + AssertJ 的内部测试框架。

# 必填：模板引擎类型（jinja2 / freemarker / velocity / stringtemplate）
# 注意：如果你的模板引擎和 jinja2 不兼容，需要同时实现模板渲染逻辑
template_engine: jinja2

# 固定：模板子目录名
template_dir: templates/

# 必填：入口模板映射 —— 定义哪些 .tpl 对应哪些产出文件
# 至少需要 scenario_class / step_method 两个入口
# 接口层（layered 布局）还需要 api_helper / api_class / api_method 三个模板：
#   api_helper  -> Api.java（统一 HTTP 发送器，唯一构建 RequestSpecification 的地方）
#   api_class   -> <Module>Api.java（每个 /api/ 下的模块一个类）
#   api_method  -> 单个接口方法（POST /api/orders 等）
entry_templates:
  scenario_class: scenario.java.tpl      # 主场景类
  step_method: step.java.tpl             # 单步测试方法
  # 可选脚手架模板（按需添加）
  pom: pom.xml.tpl                       # Maven/Gradle 构建文件
  base_test: BaseTest.java.tpl           # 基类
  auth_helper: AuthHelper.java.tpl        # 鉴权助手
  api_helper: Api.java.tpl               # 接口层统一发送器（layered）
  api_class: api_class.java.tpl          # 接口层模块类（layered）
  api_method: api_method.java.tpl        # 接口层方法（layered）

# 必填：依赖声明（会写入 pom.xml 或 build.gradle）
dependencies:
  - groupId: your.group
    artifactId: your-artifact
    version: "x.y.z"

# 固定：后端类型
runner_mode: codegen

# 固定：使用 scenario_yaml.schema.json 作为输入校验
compatible_schema: scenario_yaml.schema.json

# 可选：列出生成的脚手架文件（用于 runner outputs 说明）
scaffold_generated:
  - pom.xml
  - src/test/java/**/*Scenario.java
  - src/test/java/**/api/Api.java
  - src/test/java/**/api/*Api.java
