#!/usr/bin/env python3
"""Minimal JSON Schema validator (子集实现, 纯 Python 标准库, 零依赖).

覆盖 assertion-types.md 中 runner engine 模式所需的全部高频 JSON Schema 关键字:
  type / const / enum / required / properties / items
  minLength / maxLength / pattern (string)
  minimum / maximum / exclusiveMinimum / exclusiveMaximum (number)
  minItems / maxItems / uniqueItems (array)
  nullable (扩展: type=["string","null"] 语义)

不覆盖: allOf / anyOf / oneOf / $ref / definitions / patternProperties / dependencies / if-then-else
  (这些属于 schema 编写层面的高级特性, scenario yaml 不需要)

用法:
    python schema_validator.py --data response.json --schema schema.json
    python -c "from schema_validator import validate; print(validate(value, schema))"
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any


_TYPE_MAP = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
    "null": type(None),
}


def validate(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Validate a JSON value against a schema subset. Returns list of error messages."""
    if not isinstance(schema, dict):
        return [f"{path}: schema must be a JSON object, got {type(schema).__name__}"]

    errors: list[str] = []

    if "type" in schema:
        errors.extend(_check_type(value, schema["type"], path))

    if "const" in schema:
        if value != schema["const"]:
            errors.append(f"{path}: expected const {_json(schema['const'])}, got {_json(value)}")

    if "enum" in schema:
        if value not in schema["enum"]:
            errors.append(f"{path}: value {_json(value)} not in enum {_json(schema['enum'])}")

    if isinstance(value, dict):
        errors.extend(_check_object(value, schema, path))
    elif isinstance(value, str):
        errors.extend(_check_string(value, schema, path))
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        errors.extend(_check_number(value, schema, path))
    elif isinstance(value, list):
        errors.extend(_check_array(value, schema, path))

    return errors


def _check_type(value: Any, expected: Any, path: str) -> list[str]:
    if isinstance(expected, list):
        return _check_type_list(value, expected, path)

    expected_type = expected.lower() if isinstance(expected, str) else ""
    actual = type(value).__name__

    if expected_type not in _TYPE_MAP:
        return [f"{path}: unknown schema type '{expected_type}'"]

    if value is None and "null" in expected_type:
        return []

    py_types = _TYPE_MAP[expected_type]
    if not isinstance(value, py_types):
        return [f"{path}: expected type '{expected_type}', got '{actual}'"]

    if expected_type == "integer" and isinstance(value, bool):
        return [f"{path}: expected type 'integer', got 'boolean'"]

    return []


def _check_type_list(value: Any, expected_list: list, path: str) -> list[str]:
    for t in expected_list:
        errs = _check_type(value, t, path)
        if not errs:
            return []
    types_str = ", ".join(str(t) for t in expected_list)
    return [f"{path}: expected one of [{types_str}], got {type(value).__name__}"]


def _check_object(value: dict, schema: dict, path: str) -> list[str]:
    errors: list[str] = []

    if "required" in schema:
        for field in schema["required"]:
            if field not in value:
                errors.append(f"{path}: missing required field '{field}'")

    if "properties" in schema and isinstance(schema["properties"], dict):
        for prop_name, prop_schema in schema["properties"].items():
            if prop_name in value:
                prop_path = f"{path}.{prop_name}"
                if isinstance(prop_schema, dict):
                    if "type" not in prop_schema and isinstance(value[prop_name], dict):
                        nested = prop_schema.get("properties") or prop_schema.get("items")
                        if nested is None and value[prop_name]:
                            pass
                    errors.extend(validate(value[prop_name], prop_schema, prop_path))

    if "additionalProperties" in schema:
        ap = schema["additionalProperties"]
        if ap is False and "properties" in schema:
            allowed = set(schema["properties"].keys())
            for key in value:
                if key not in allowed:
                    errors.append(f"{path}: additional property '{key}' not allowed")
        elif isinstance(ap, dict):
            allowed = set((schema.get("properties") or {}).keys())
            for key, val in value.items():
                if key not in allowed:
                    errors.extend(validate(val, ap, f"{path}.{key}"))

    return errors


def _check_string(value: str, schema: dict, path: str) -> list[str]:
    errors: list[str] = []

    if "minLength" in schema and len(value) < schema["minLength"]:
        errors.append(f"{path}: string length {len(value)} < minLength {schema['minLength']}")
    if "maxLength" in schema and len(value) > schema["maxLength"]:
        errors.append(f"{path}: string length {len(value)} > maxLength {schema['maxLength']}")

    if "pattern" in schema:
        try:
            if not re.search(schema["pattern"], value):
                errors.append(f"{path}: string '{_truncate(value, 60)}' does not match pattern {schema['pattern']}")
        except re.error as exc:
            errors.append(f"{path}: invalid pattern '{schema['pattern']}': {exc}")

    return errors


def _check_number(value: int | float, schema: dict, path: str) -> list[str]:
    errors: list[str] = []

    if "minimum" in schema and value < schema["minimum"]:
        errors.append(f"{path}: value {value} < minimum {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        errors.append(f"{path}: value {value} > maximum {schema['maximum']}")
    if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
        errors.append(f"{path}: value {value} must be > exclusiveMinimum {schema['exclusiveMinimum']}")
    if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
        errors.append(f"{path}: value {value} must be < exclusiveMaximum {schema['exclusiveMaximum']}")

    if "multipleOf" in schema:
        divisor = schema["multipleOf"]
        if divisor != 0:
            ratio = value / divisor
            if abs(ratio - round(ratio)) > 1e-12:
                errors.append(f"{path}: value {value} is not a multiple of {divisor}")

    return errors


def _check_array(value: list, schema: dict, path: str) -> list[str]:
    errors: list[str] = []

    if "minItems" in schema and len(value) < schema["minItems"]:
        errors.append(f"{path}: array length {len(value)} < minItems {schema['minItems']}")
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        errors.append(f"{path}: array length {len(value)} > maxItems {schema['maxItems']}")

    if "uniqueItems" in schema and schema["uniqueItems"]:
        seen = []
        for item in value:
            if item in seen:
                errors.append(f"{path}: array has duplicate item {_json(item)}")
                break
            seen.append(item)

    if "items" in schema:
        items_schema = schema["items"]
        if isinstance(items_schema, dict):
            for i, item in enumerate(value):
                errors.extend(validate(item, items_schema, f"{path}[{i}]"))
        elif isinstance(items_schema, list):
            for i, item_schema in enumerate(items_schema):
                if i < len(value):
                    errors.extend(validate(value[i], item_schema, f"{path}[{i}]"))

    return errors


def _json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _truncate(s: str, limit: int) -> str:
    return s[:limit] + ("..." if len(s) > limit else "")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, help="JSON 数据文件路径")
    parser.add_argument("--schema", required=True, help="JSON Schema 文件路径")
    parser.add_argument("--instance", help="要校验的实例路径 (可选, 默认整份 data)")
    args = parser.parse_args()

    try:
        with open(args.data, encoding="utf-8") as f:
            data = json.load(f)
        with open(args.schema, encoding="utf-8") as f:
            schema = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    target = data
    if args.instance:
        for part in args.instance.strip("$.").split("."):
            if isinstance(target, dict) and part in target:
                target = target[part]
            else:
                print(f"ERROR: instance path '{args.instance}' not found in data", file=sys.stderr)
                return 2

    errors = validate(target, schema)

    if errors:
        print(json.dumps({
            "valid": False,
            "error_count": len(errors),
            "errors": errors,
        }, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps({
        "valid": True,
        "error_count": 0,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
