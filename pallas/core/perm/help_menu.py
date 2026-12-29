"""帮助图 menu_data 约定：面向用户的「怎么说 / 场景」与实现侧 trigger_method 分离。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

from .menu_display import raw_trigger_condition

# trigger_condition：用户要发送的命令或可见触发说明
# trigger_scene：私聊 / 群内 / 自动
# trigger_method：实现方式，帮助图不展示
# help_audience：superuser 时不进入用户帮助图（"maintainer" 为历史别名，等同 superuser）

_SCENE_IN_PAREN_RE = re.compile(r"[（(]\s*(私聊|群内|群聊)\s*[）)]")

_METHOD_SCENE_FALLBACK: dict[str, str] = {
    "on_cmd": "发命令",
    "on_command": "发命令",
    "命令": "发命令",
    "on_message": "发消息",
    "on_notice": "自动",
    "scheduler": "自动",
    "http": "—",
    "event_preprocessor": "自动",
}

# 社区第三方插件（如 nonebot-plugin-PicMenu 的 menu_data）常把 `trigger_method`
# 写成自由中文文本，其中私聊/群聊/自动等场景词可安全映射，其余语义保持不变。
_SCENE_KEYWORDS: dict[str, str] = {
    "私聊": "私聊",
    "群聊": "群内",
    "群内": "群内",
    "自动": "自动",
    "定时": "自动",
}


def is_user_help_menu_item(item: dict[str, Any]) -> bool:
    audience = str(item.get("help_audience", "user") or "user").strip().lower()
    # "maintainer" 为历史别名，等同 superuser（项目无独立维护者权限等级）。
    return audience not in {"maintainer", "superuser"}


def plugin_help_audience(plugin: Any) -> str:
    """PluginMetadata.extra.help_audience，缺省 user。"""
    meta = getattr(plugin, "metadata", None)
    if meta is None:
        return "user"
    extra = getattr(meta, "extra", None)
    if not isinstance(extra, dict):
        return "user"
    return str(extra.get("help_audience", "user") or "user").strip().lower()


def is_user_help_plugin(plugin: Any) -> bool:
    """依赖库和超管专属插件不进入普通用户帮助总览。"""
    if getattr(getattr(plugin, "metadata", None), "type", None) == "library":
        return False
    return plugin_help_audience(plugin) not in {"maintainer", "superuser"}


def iter_user_help_menu(menu_data: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for item in menu_data:
        if is_user_help_menu_item(item):
            yield item


def iter_plugin_detail_menu(
    plugin: Any,
    menu_data: list[dict[str, Any]],
    *,
    show_ignored: bool = False,
) -> Iterator[dict[str, Any]]:
    """插件详情页的 menu 条目。

    - 超管私聊（``show_ignored=True``）：展示全部条目（含条目级 ``help_audience`` 受限项）。
    - 超管专属插件（``is_user_help_plugin`` 为假）：整体已对普通用户隐藏，详情只有超管能开，展示全部。
    - 普通视图下的用户向插件：仍按 user 受众过滤。
    """
    if show_ignored or not is_user_help_plugin(plugin):
        yield from menu_data
        return
    yield from iter_user_help_menu(menu_data)


def help_say_phrase(item: dict[str, Any]) -> str:
    """帮助表「怎么说」列：命令或用户可见说明。"""
    raw = raw_trigger_condition(item)
    if raw in ("未知", ""):
        return "—"
    text = raw.strip()
    text = _SCENE_IN_PAREN_RE.sub("", text).strip()
    return text or raw


def _scene_from_method(method: str) -> str | None:
    """把单个 trigger_method 值映射为场景；无场景语义时返回 None（保持 —）。"""
    lower = method.lower()
    exact = _METHOD_SCENE_FALLBACK.get(lower)
    if exact and exact != "—":
        return exact
    for kw, scene in _SCENE_KEYWORDS.items():
        if kw in method:
            return scene
    return None


def help_scene_text(item: dict[str, Any]) -> str:
    """帮助表「场景」列：私聊 / 群内 / 自动。"""
    explicit = str(item.get("trigger_scene", "") or "").strip()
    if explicit:
        return explicit
    raw = raw_trigger_condition(item)
    m = _SCENE_IN_PAREN_RE.search(raw)
    if m:
        word = m.group(1)
        return "群内" if word == "群聊" else word
    method = str(item.get("trigger_method", "") or "").strip()
    if not method:
        return "—"
    if "/" in method:
        parts = [_scene_from_method(p.strip()) for p in method.split("/")]
        uniq = list(dict.fromkeys(p for p in parts if p))
        return uniq[0] if len(uniq) == 1 else "多种"
    return _scene_from_method(method) or "—"
