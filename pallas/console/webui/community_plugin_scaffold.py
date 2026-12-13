"""按作者明确提供的命令清单生成 PluginMetadata，不导入插件。"""

from __future__ import annotations

import ast
import json
import re
from typing import TYPE_CHECKING, Any

from pallas.core.foundation.fs_lock import atomic_write_text
from pallas.core.perm.metadata_text import SCENE_BOTH, SCENE_GROUP, SCENE_PRIVATE, join_usage, usage_line
from pallas.core.perm.registry import VALID_LEVELS

if TYPE_CHECKING:
    from pathlib import Path

ROUTES = {"exact": "exact_plaintexts", "prefix": "command_prefixes"}
REQUIRED = {"id", "label", "permission", "scene"}


def validate_command(raw: object, index: int) -> dict[str, str]:
    where = f"commands[{index}]"
    if not isinstance(raw, dict) or not REQUIRED.issubset(raw):
        raise ValueError(f"{where} 须提供 id、label、permission、scene")
    unknown = raw.keys() - REQUIRED - ROUTES.keys() - {"usage", "description"}
    if unknown:
        raise ValueError(f"{where} 未知字段：{', '.join(sorted(unknown))}")
    if len(raw.keys() & ROUTES.keys()) != 1:
        raise ValueError(f"{where} 须且只能提供 exact 或 prefix 之一")
    for key, value in raw.items():
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise ValueError(f"{where}.{key} 须为非空单行文字")
    row = {key: value.strip() for key, value in raw.items()}
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}\.[a-z][a-z0-9_]*", row["id"]):
        raise ValueError(f"{where}.id 应为 插件ID.动作，如 demo.show")
    if row["permission"] not in VALID_LEVELS:
        raise ValueError(f"{where}.permission 可选：{', '.join(sorted(VALID_LEVELS))}")
    if row["scene"] not in {SCENE_BOTH, SCENE_GROUP, SCENE_PRIVATE}:
        raise ValueError(f"{where}.scene 可选：{SCENE_BOTH}、{SCENE_GROUP}、{SCENE_PRIVATE}")
    return row


def generate_metadata(commands: object) -> dict[str, Any]:
    if not isinstance(commands, list) or not commands:
        raise ValueError("命令清单须为非空 JSON 数组")
    permissions = []
    menu = []
    extra = {"command_permissions": permissions, "menu_data": menu}
    usage = []
    ids: set[str] = set()
    for i, raw in enumerate(commands):
        row = validate_command(raw, i)
        cid, label = row["id"], row["label"]
        if cid in ids:
            raise ValueError(f"重复命令 ID：{cid}")
        ids.add(cid)
        route = "exact" if "exact" in row else "prefix"
        trigger = row[route]
        extra.setdefault(ROUTES[route], []).append(trigger)
        permissions.append({"id": cid, "label": label, "default": row["permission"]})
        condition = row.get("usage", trigger)
        description = row.get("description", label)
        menu.append({
            "func": label,
            "trigger_condition": condition,
            "trigger_scene": row["scene"],
            "command_permission": cid,
            "brief_des": description,
        })
        usage.append(usage_line(condition, description))
    return {"usage": join_usage(*usage), "extra": extra}


def metadata_call(source: str) -> ast.Call:
    calls = [
        node.value
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "__plugin_meta__" for target in node.targets)
    ]
    if len(calls) != 1 or not isinstance(calls[0], ast.Call):
        raise ValueError("需要唯一的顶层 __plugin_meta__ = PluginMetadata(...)")
    call = calls[0]
    if (
        not isinstance(call.func, ast.Name)
        or call.func.id != "PluginMetadata"
        or call.args
        or not call.keywords
        or any(kw.arg is None for kw in call.keywords)
    ):
        raise ValueError("自动写入只支持直接使用关键字参数的 PluginMetadata(...)，请手工合并")
    return call


def apply_metadata(init_path: Path, draft: dict[str, Any]) -> None:
    """只插入缺失的声明，不重写原有字段、注释或动态表达式。"""
    source = init_path.read_bytes().decode("utf-8")
    call = metadata_call(source)
    fields = {kw.arg: kw.value for kw in call.keywords}
    lines = source.encode().splitlines(keepends=True)
    # AST 的列偏移量按 UTF-8 字节计；从后往前插入以保留原位置。
    extra = fields.get("extra")
    rendered = json.dumps(draft["extra"], ensure_ascii=False, indent=4).replace("\n", "\n    ")
    additions = []
    if extra is None:
        additions.append(f"extra={rendered}")
    else:
        if not isinstance(extra, ast.Dict) or not all(
            isinstance(k, ast.Constant) and isinstance(k.value, str) for k in extra.keys
        ):
            raise ValueError("extra 不是静态字典或包含展开项，请手工合并")
        conflicts = {k.value for k in extra.keys} & {"menu_data", "command_permissions", *ROUTES.values()}
        if conflicts:
            raise ValueError(f"拒绝覆盖已有声明：{', '.join(sorted(conflicts))}，请手工合并")
        pos = extra.col_offset + 1
        line = lines[extra.lineno - 1]
        insert = rendered[1:-1].rstrip() + ","
        if line[pos:].strip():
            insert += "\n    " if not extra.keys else "\n        "
        lines[extra.lineno - 1] = line[:pos] + insert.encode() + line[pos:]
    if "usage" not in fields:
        additions.append(f"usage={draft['usage']!r}")
    if additions:
        first = call.keywords[0]
        line = lines[first.lineno - 1]
        insert = "\n    " if first.lineno == call.lineno else ""
        insert += "".join(f"{arg},\n    " for arg in additions)
        lines[first.lineno - 1] = line[: first.col_offset] + insert.encode() + line[first.col_offset :]
    updated = b"".join(lines).decode()
    if "\r\n" in source:
        updated = updated.replace("\r\n", "\n").replace("\n", "\r\n")
    compile(updated, str(init_path), "exec")
    atomic_write_text(init_path, updated)
