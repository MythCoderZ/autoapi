# 负向场景模板（独立文件模式）
# 由 api-negative-scenario-modeler 产出
# schema 校验: api-scenario-modeler/schemas/scenario_yaml.schema.json

scenario_id: "neg_{{entity}}_{{rule.rule}}"
description: |
  负向场景: {{rule.description}}
  触发规则: {{rule.rule}}
  证据强度: {{rule.evidence_kind}} / confidence={{rule.confidence}}
priority: "{{rule.priority}}"
evidence_kind: "{{rule.evidence_kind}}"
source_registry: "{{registry_hash}}"
source_odg: "{{odg_hash}}"

variables:
{{variables_yaml}}

roles:
  - name: "{{rule.role || 'anonymous'}}"
    auth_ref: "{{rule.auth_ref}}"
    steps:
{{auth_setup_yaml}}

    main_flow:
      - name: "{{rule.rule}} - {{interface.method}} {{interface.path}}"
        method: "{{rule.method_override || interface.method}}"
        path: "{{interface.path}}"
        request:
          headers:
{{request_headers_yaml}}
{{request_body_yaml}}
        assertions:
          status_code: {{rule.expected_status}}
{{rule_assertions_yaml}}
        on_failure: continue
        evidence_kind: "{{rule.evidence_kind}}"
{{optional_db_asserts}}
{{extract_yaml}}

    teardown:
      - name: cleanup
        type: cleanup
{{cleanup_yaml}}
