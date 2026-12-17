"""工具参数解析、轻量规范化与 JSON Schema 校验。"""

from __future__ import annotations

import json
import re
from typing import Any

MAX_TOOL_CALLS_PER_RESPONSE = 8

_INT_TEXT_RE = re.compile(r"^-?\d+$")
_NUMBER_TEXT_RE = re.compile(r"^-?(?:\d+\.?\d*|\.\d+)$")


def parse_tool_arguments_strict(raw: Any) -> tuple[dict[str, Any], str]:
    """解析模型给出的参数；空值视为无参数，损坏 JSON 返回明确错误码。"""
    if raw is None:
        return {}, ""
    if isinstance(raw, dict):
        return raw, ""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}, ""
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return {}, "invalid_arguments_json"
        if not isinstance(data, dict):
            return {}, "invalid_arguments_json"
        return data, ""
    return {}, "invalid_arguments_json"


def _matches_type(kind: str, value: Any) -> bool:
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    if kind == "null":
        return value is None
    return True


def _coerce_scalar(kind: Any, value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if kind == "integer" and _INT_TEXT_RE.fullmatch(text):
        return int(text)
    if kind == "number" and _NUMBER_TEXT_RE.fullmatch(text):
        return float(text)
    return value


def _validate_value(schema: dict[str, Any], value: Any, path: str) -> tuple[Any, str]:
    kind = schema.get("type")
    if isinstance(kind, str):
        value = _coerce_scalar(kind, value)

    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        return value, f"{path}: value_not_allowed"

    if isinstance(kind, str) and kind in {
        "string",
        "integer",
        "number",
        "boolean",
        "array",
        "object",
        "null",
    }:
        if not _matches_type(kind, value):
            return value, f"{path}: expected_{kind}"

    if isinstance(value, str):
        min_length = schema.get("minLength")
        max_length = schema.get("maxLength")
        if isinstance(min_length, int) and len(value) < min_length:
            return value, f"{path}: too_short"
        if isinstance(max_length, int) and len(value) > max_length:
            return value, f"{path}: too_long"

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, (int, float)) and value < minimum:
            return value, f"{path}: below_minimum"
        if isinstance(maximum, (int, float)) and value > maximum:
            return value, f"{path}: above_maximum"

    if isinstance(value, list):
        min_items = schema.get("minItems")
        max_items = schema.get("maxItems")
        if isinstance(min_items, int) and len(value) < min_items:
            return value, f"{path}: too_few_items"
        if isinstance(max_items, int) and len(value) > max_items:
            return value, f"{path}: too_many_items"
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            normalized_items = []
            for index, item in enumerate(value):
                clean_item, error = _validate_value(item_schema, item, f"{path}[{index}]")
                if error:
                    return value, error
                normalized_items.append(clean_item)
            value = normalized_items

    required = schema.get("required")
    if isinstance(value, dict) and isinstance(required, list):
        for key in required:
            if isinstance(key, str) and key not in value:
                return value, f"{path}.{key}: missing_required"

    if isinstance(value, dict) and isinstance(schema.get("properties"), dict):
        properties = schema["properties"]
        normalized = dict(value)
        for key, item in value.items():
            property_schema = properties.get(key)
            if property_schema is None:
                if schema.get("additionalProperties") is False:
                    return value, f"{path}.{key}: unexpected_argument"
                continue
            if not isinstance(property_schema, dict):
                continue
            clean_item, error = _validate_value(property_schema, item, f"{path}.{key}")
            if error:
                return value, error
            normalized[key] = clean_item
        value = normalized

    return value, ""


def normalize_and_validate_tool_arguments(
    parameters: Any,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    """按工具 parameters schema 规范化并校验已提供的参数。"""
    normalized = dict(arguments or {})
    if not isinstance(parameters, dict):
        return normalized, {}
    properties = parameters.get("properties")
    if not isinstance(properties, dict):
        return normalized, {}
    errors: dict[str, str] = {}
    for key, value in tuple(normalized.items()):
        property_schema = properties.get(key)
        if property_schema is None:
            if parameters.get("additionalProperties") is False:
                errors[str(key)] = "unexpected_argument"
            continue
        if not isinstance(property_schema, dict):
            continue
        clean_value, error = _validate_value(property_schema, value, str(key))
        if error:
            errors[str(key)] = error
        else:
            normalized[key] = clean_value
    return normalized, errors
