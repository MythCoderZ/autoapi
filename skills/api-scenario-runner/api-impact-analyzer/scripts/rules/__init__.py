"""Breaking change 检测规则包。

从 detect_breaking_changes.py 拆分出的规则模块集合。保持零依赖（纯标准库），
供入口脚本 detect_breaking_changes.py 引用。
"""

from __future__ import annotations

from .constants import (
    ALL_RULES_META,
    RULE_CATEGORY_PARAM,
    RULE_CATEGORY_PATH,
    RULE_CATEGORY_RESPONSE,
    RULE_CATEGORY_SCHEMA,
    RULE_CATEGORY_SECURITY,
    SEVERITY_BREAKING,
    SEVERITY_INFO,
    SEVERITY_MAJOR,
    SEVERITY_MINOR,
)
from .engine import _run_enhanced_interface_rules, _run_enhanced_openapi_rules
from .param_rules import (
    _param_entry_location,
    _param_entry_name,
    _param_entry_required,
    _param_entry_type,
    _rule_header_required_added,
    _rule_param_enum_shrunk,
    _rule_param_location_changed,
    _rule_param_maxlength_decreased,
    _rule_param_range_narrowed,
    _rule_param_required_added,
    _rule_param_style_changed,
    _rule_param_type_changed,
)
from .path_rules import (
    _diff_loose,
    _is_constant_segment,
    _path_params,
    _path_segments,
    _rule_path_param_renamed,
    _rule_path_params_count_changed,
    _rule_path_segment_constant_changed,
)
from .schema_rules import (
    _rule_composed_schema_narrowed,
    _rule_discriminator_field_removed,
    _rule_response_field_became_required,
    _rule_schema_enum_shrunk,
    _rule_schema_required_field_added,
    _rule_schema_type_changed,
    _schema_fields,
)
from .registry_rules import (
    _compare_auth_rules,
    _compare_schema_fields,
    _compare_single_interface,
    _compare_table,
    _extract_auth_rules,
    _index_interfaces,
    _index_tables,
    _is_type_narrowing,
)
from .openapi_rules import (
    _compare_openapi_operation,
    _compare_openapi_schema,
    _extract_openapi_schema,
    _run_global_openapi_security_rules,
)

__all__ = [
    "SEVERITY_BREAKING",
    "SEVERITY_MAJOR",
    "SEVERITY_MINOR",
    "SEVERITY_INFO",
    "RULE_CATEGORY_PATH",
    "RULE_CATEGORY_PARAM",
    "RULE_CATEGORY_SCHEMA",
    "RULE_CATEGORY_RESPONSE",
    "RULE_CATEGORY_SECURITY",
    "ALL_RULES_META",
    "_run_enhanced_interface_rules",
    "_run_enhanced_openapi_rules",
    "_param_entry_name",
    "_param_entry_required",
    "_param_entry_type",
    "_param_entry_location",
    "_rule_param_required_added",
    "_rule_param_type_changed",
    "_rule_param_location_changed",
    "_rule_param_enum_shrunk",
    "_rule_param_range_narrowed",
    "_rule_param_maxlength_decreased",
    "_rule_header_required_added",
    "_rule_param_style_changed",
    "_path_params",
    "_path_segments",
    "_is_constant_segment",
    "_diff_loose",
    "_rule_path_param_renamed",
    "_rule_path_segment_constant_changed",
    "_rule_path_params_count_changed",
    "_schema_fields",
    "_rule_schema_type_changed",
    "_rule_schema_required_field_added",
    "_rule_response_field_became_required",
    "_rule_schema_enum_shrunk",
    "_rule_composed_schema_narrowed",
    "_rule_discriminator_field_removed",
    "_index_interfaces",
    "_index_tables",
    "_compare_single_interface",
    "_compare_schema_fields",
    "_compare_table",
    "_is_type_narrowing",
    "_extract_auth_rules",
    "_compare_auth_rules",
    "_extract_openapi_schema",
    "_compare_openapi_schema",
    "_compare_openapi_operation",
    "_run_global_openapi_security_rules",
]
