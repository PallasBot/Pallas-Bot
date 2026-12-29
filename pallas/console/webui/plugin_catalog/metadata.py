"""插件元数据：静态 __plugin_meta__ 解析与归一化。"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from typing import Any

from pallas.console.webui import plugin_catalog as _repo


def metadata_to_dict(meta: object | None) -> dict[str, Any] | None:
    if meta is None:
        return None
    d: dict[str, Any] = {
        "name": getattr(meta, "name", None),
        "description": (getattr(meta, "description", None) or "")[:2000],
        "usage": (getattr(meta, "usage", None) or "")[:4000],
    }
    ex = getattr(meta, "extra", None)
    if ex:
        d["extra"] = dict(ex) if isinstance(ex, dict) else ex
    typ = getattr(meta, "type", None)
    if typ is not None:
        d["type"] = str(typ)
    return d


def _parse_plugin_metadata_stub(init_path: Path) -> dict[str, Any] | None:
    def literalish(node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.List):
            return [literalish(item) for item in node.elts]
        if isinstance(node, ast.Tuple):
            return [literalish(item) for item in node.elts]
        if isinstance(node, ast.Set):
            return [literalish(item) for item in node.elts]
        if isinstance(node, ast.Dict):
            out: dict[str, Any] = {}
            for key_node, val_node in zip(node.keys, node.values, strict=False):
                if key_node is None:
                    continue
                key = literalish(key_node)
                if not isinstance(key, str):
                    continue
                out[key] = literalish(val_node)
            return out
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            value = literalish(node.operand)
            if isinstance(value, (int, float)):
                return -value
        return None

    try:
        text = init_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            if not isinstance(target, ast.Name) or target.id != "__plugin_meta__":
                continue
            if not isinstance(node.value, ast.Call):
                continue
            meta: dict[str, Any] = {}
            for kw in node.value.keywords:
                key = kw.arg
                if not key or key in ("supported_adapters", "homepage"):
                    continue
                if key in ("name", "description", "usage", "type"):
                    val = literalish(kw.value)
                    if isinstance(val, str):
                        meta[key] = val
                    continue
                if key == "extra":
                    extra = literalish(kw.value)
                    if isinstance(extra, dict) and extra:
                        filtered_extra = {}
                        menu_data = extra.get("menu_data")
                        if isinstance(menu_data, list):
                            filtered_extra["menu_data"] = menu_data
                        if isinstance(extra.get("help_audience"), str):
                            filtered_extra["help_audience"] = extra["help_audience"]
                        version = extra.get("version")
                        if isinstance(version, str):
                            filtered_extra["version"] = version
                        extra = filtered_extra
                        if extra:
                            meta["extra"] = extra
            if meta.get("name") or meta.get("extra") or meta.get("type"):
                return meta
    return None


def _pip_plugin_metadata_stub(module_path: str) -> dict[str, Any] | None:
    """静态读取模块或包的元数据，避免 find_spec 导入父包。"""
    top, *parts = module_path.split(".")
    try:
        spec = importlib.util.find_spec(top)
    except (ImportError, ModuleNotFoundError, ValueError):
        return None
    if spec is None:
        return None
    if parts:
        for root in spec.submodule_search_locations or ():
            target = Path(root).joinpath(*parts)
            for candidate in (target / "__init__.py", target.with_suffix(".py")):
                if candidate.is_file():
                    return _repo._parse_plugin_metadata_stub(candidate)
        return None
    if spec.origin and spec.origin.endswith(".py"):
        return _repo._parse_plugin_metadata_stub(Path(spec.origin))
    return None
