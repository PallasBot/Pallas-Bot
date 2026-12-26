"""配置回退只接受表单字段名，环境键由服务端解析。"""

import json
from typing import Any

from pallas.core.foundation.config.repo_settings import inherited_repo_entries, inherited_repo_settings

from .field_meta import is_secret_field


def attach_inheritance(fields: list[dict[str, Any]], *, preview: bool = False) -> None:
    for row in fields:
        key = row["env_key"]
        if (
            row.get("secret")
            or row.get("ui_hidden")
            or row.get("required")
            or is_secret_field(row["name"], key, None)
            or row.get("default") is None
            or row["name"] in {"coord_redis_url", "community_enabled"}
        ):
            continue
        row["can_inherit"] = row.get("value_source") == "webui"
    if preview:
        attach_previews([row for row in fields if row.get("can_inherit")])


def attach_previews(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    try:
        entries = inherited_repo_entries({row["env_key"] for row in rows})
    except (OSError, ValueError):
        return
    for row in rows:
        source, raw = entries[row["env_key"]]
        try:
            value = fallback_value(row, raw)
            json.dumps(value, allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            row["inherit_preview"] = {"source": source, "invalid": True}
            continue
        # 自定义服务地址可能在 URL 中携带凭据。
        if raw and row["name"].endswith(("_url", "_api_base")):
            row["inherit_preview"] = {"source": source, "redacted": True}
        else:
            row["inherit_preview"] = {"source": source, "value": value}


def fallback_value(row: dict[str, Any], raw: str | None) -> Any:
    if raw is None:
        return row["default"]
    kind = row["kind"]
    if kind == "json":
        return json.loads(raw)
    if kind == "bool":
        text = raw.strip().lower()
        if text not in {"true", "false", "0", "1", "on", "off", "yes", "no"}:
            raise ValueError("继承的开关值无效")
        return text in {"true", "1", "on", "yes"}
    if kind == "int":
        return int(raw)
    if kind == "float":
        return float(raw)
    return raw


def resolve_inheritance(patch: dict[str, Any], fields: list[dict[str, Any]]) -> tuple[dict[str, Any], frozenset[str]]:
    changes = patch.copy()
    names = changes.pop("__inherit__")
    if not isinstance(names, list) or not names or not all(isinstance(name, str) for name in names):
        raise ValueError("取消覆盖须提供配置项名称列表")
    allowed = {row["name"]: row for row in fields if row.get("can_inherit")}
    if not set(names) <= allowed.keys() or changes.keys() & set(names):
        raise ValueError("配置项无法取消覆盖或同时指定了新值，请刷新后重试")
    keys = {allowed[name]["env_key"] for name in names}
    fallback = inherited_repo_settings(keys)
    for name in names:
        row = allowed[name]
        try:
            changes[name] = fallback_value(row, fallback[row["env_key"]])
        except (TypeError, ValueError):
            raise ValueError(f"{name} 的下层配置格式无效，无法取消覆盖") from None
    return changes, frozenset(keys)
