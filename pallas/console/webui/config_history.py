"""插件表单变更随 webui.json 原子写入。只保留可安全展示的字段值。"""

import json
import re
import time
from typing import Any
from uuid import uuid4

from pallas.core.foundation.config import repo_settings as repo

from . import plugin_api
from .console_login import current_http_request
from .inheritance import fallback_value

GROUPS = "repeater_group_overrides"
HISTORY = "plugin_changes"


def operator() -> str:
    request = current_http_request()
    if request is None:
        return "本地"
    key_id = getattr(request.state, "console_key_id", None)
    if key_id:
        return f"API Key {key_id}"
    return f"控制台 · {request.client.host}" if request.client else "控制台"


def history(plugin: str) -> list[dict]:
    rows = repo._load_webui_json_document().get(HISTORY, [])
    return [row for row in rows if row["plugin"] == plugin]


def safe_change(plugin: str, field: dict, before: str | None, after: str | None) -> dict:
    name = field["name"]
    item = {"field": name, "label": field.get("label") or name, "hidden": True}
    if field.get("can_inherit") is None or field.get("secret"):
        return item
    if field["kind"] not in {"int", "bool", "float", "enum"} and not (
        plugin == "repeater"
        and name in {GROUPS, "answer_threshold_weights", "repeat_ignore_user_ids"}
        or plugin == "pb_core"
        and name == "command_start"
    ):
        return item
    try:
        for raw in (before, after):
            if raw is not None:
                if len(raw) > 16384:
                    return item
                value = fallback_value(field, raw)
                if field["kind"] == "enum" and str(value) not in field.get("choices", []):
                    return item
        if name == GROUPS:
            left, right = json.loads(before or "{}"), json.loads(after or "{}")
            item["groups"] = sorted(k for k in left.keys() | right.keys() if left.get(k) != right.get(k))
    except (ValueError, TypeError, AttributeError):
        return item
    return {**item, "hidden": False, "before": before, "after": after}


def restore_group(change: dict, current: str | None, group: str) -> dict:
    if group not in change.get("groups", []) or current is None or change["before"] is None:
        raise ValueError("覆盖来源发生变化，请恢复整个群配置字段")
    groups = json.loads(current)
    before, after = json.loads(change["before"]), json.loads(change["after"] or "{}")
    if groups.get(group) != after.get(group):
        raise ValueError("该群配置已再次变化，请刷新后核对")
    if group in before:
        groups[group] = before[group]
    else:
        groups.pop(group, None)
    return groups


def rollback(plugin: str, request: Any, fields: dict) -> tuple[dict, dict]:
    if not isinstance(request, dict) or not request.get("id"):
        raise ValueError("请选择历史记录")
    if "group" in request:
        group = request["group"]
        if request.get("field") != GROUPS or not isinstance(group, str) or not re.fullmatch(r"[1-9][0-9]*", group):
            raise ValueError("单群恢复必须指定群覆盖字段和有效群号")
    row = next((r for r in history(plugin) if r["id"] == request["id"]), None)
    if not row:
        raise ValueError("历史记录已过期")
    current = repo._load_webui_json_upper()
    expected = {}
    patch = {}
    for change in row["changes"]:
        name = change["field"]
        if "field" in request and request["field"] != name:
            continue
        field = fields.get(name)
        if change["hidden"] or not field or field.get("can_inherit") is None:
            raise ValueError("含受保护或不可恢复的项目，请逐项恢复")
        key = field["env_key"]
        if "group" in request:
            expected[key] = current.get(key)
            patch[name] = restore_group(change, expected[key], request["group"])
            continue
        if current.get(key) != change["after"]:
            raise ValueError("配置已再次变化，请刷新后核对")
        expected[key] = change["after"]
        if change["before"] is None:
            patch.setdefault("__inherit__", []).append(name)
        else:
            patch[name] = fallback_value(field, change["before"])
    if not patch:
        raise ValueError("没有可恢复的项目")
    return patch, expected


def save(plugin: str, patch: dict[str, Any], *, revision: str | None = None) -> dict:
    with repo.guard_settings_version(revision) as version:
        data = save_snapshot(plugin, patch)
        data["revision"] = version[0]
        return data


def save_snapshot(plugin: str, patch: dict[str, Any]) -> dict:
    fields = {row["name"]: row for row in plugin_api.plugin_config_payload(plugin)["fields"]}
    expected = {}
    if "__rollback__" in patch:
        if len(patch) != 1:
            raise ValueError("恢复历史不能同时修改其他项目")
        patch, expected = rollback(plugin, patch["__rollback__"], fields)
    by_key = {field["env_key"]: field for field in fields.values()}
    batch = {"id": uuid4().hex, "plugin": plugin, "at": time.time(), "actor": operator()}

    def capture(doc: dict, updates: dict) -> None:
        env = doc["env"]
        changes = []
        for key, value in updates.items():
            if key in expected and expected[key] != env.get(key):
                raise ValueError("配置已再次变化，请刷新后核对")
            if key in by_key and env.get(key) != value:
                changes.append(safe_change(plugin, by_key[key], env.get(key), value))
        if not changes:
            return
        rows = doc.setdefault(HISTORY, [])
        if not rows or rows[0]["id"] != batch["id"]:
            rows.insert(0, {**batch, "changes": []})
        rows[0]["changes"].extend(changes)
        del rows[100:]

    token = repo.settings_change_hook.set(capture)
    try:
        return plugin_api.apply_plugin_config_patch(plugin, patch)
    finally:
        repo.settings_change_hook.reset(token)
