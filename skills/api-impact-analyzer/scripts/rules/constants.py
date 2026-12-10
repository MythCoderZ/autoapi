"""Breaking change 检测的共享常量（纯标准库，零依赖）。

从 detect_breaking_changes.py 拆分而来，作为规则模块间共享的单一事实来源。
"""

from __future__ import annotations

SEVERITY_BREAKING = "breaking"
SEVERITY_MAJOR = "major"
SEVERITY_MINOR = "minor"
SEVERITY_INFO = "info"

RULE_CATEGORY_PATH = "path"
RULE_CATEGORY_PARAM = "parameter"
RULE_CATEGORY_SCHEMA = "schema"
RULE_CATEGORY_RESPONSE = "response"
RULE_CATEGORY_SECURITY = "security"

# 全部 25 条自研规则的元数据（rule_id, category, 序号），供下游汇总/校验使用。
ALL_RULES_META = [
    ("path_param_renamed", RULE_CATEGORY_PATH, 1),
    ("path_constant_changed", RULE_CATEGORY_PATH, 2),
    ("path_params_count_changed", RULE_CATEGORY_PATH, 3),
    ("param_required_added", RULE_CATEGORY_PARAM, 4),
    ("param_type_changed", RULE_CATEGORY_PARAM, 5),
    ("param_enum_shrunk", RULE_CATEGORY_PARAM, 6),
    ("param_range_narrowed", RULE_CATEGORY_PARAM, 7),
    ("param_maxlength_decreased", RULE_CATEGORY_PARAM, 8),
    ("param_location_changed", RULE_CATEGORY_PARAM, 9),
    ("header_required_added", RULE_CATEGORY_PARAM, 10),
    ("param_style_changed", RULE_CATEGORY_PARAM, 11),
    ("schema_type_changed", RULE_CATEGORY_SCHEMA, 12),
    ("schema_required_field_added", RULE_CATEGORY_SCHEMA, 13),
    ("response_field_became_required", RULE_CATEGORY_SCHEMA, 14),
    ("schema_enum_shrunk", RULE_CATEGORY_SCHEMA, 15),
    ("composed_schema_narrowed", RULE_CATEGORY_SCHEMA, 16),
    ("discriminator_removed", RULE_CATEGORY_SCHEMA, 17),
    ("response_success_code_removed", RULE_CATEGORY_RESPONSE, 18),
    ("response_media_type_removed", RULE_CATEGORY_RESPONSE, 19),
    ("response_status_code_downgraded", RULE_CATEGORY_RESPONSE, 20),
    ("error_response_schema_tightened", RULE_CATEGORY_RESPONSE, 21),
    ("global_auth_added", RULE_CATEGORY_SECURITY, 22),
    ("oauth_scope_shrunk", RULE_CATEGORY_SECURITY, 23),
    ("security_scheme_type_changed", RULE_CATEGORY_SECURITY, 24),
    ("apikey_location_changed", RULE_CATEGORY_SECURITY, 25),
]
