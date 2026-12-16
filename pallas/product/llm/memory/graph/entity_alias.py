"""记忆图谱实体名称归一化与别名编码。"""

from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING, Any

from pallas.product.persona.prompt_guard import sanitize_prompt_literal

if TYPE_CHECKING:
    from collections.abc import Iterable

ALIAS_TAG_PREFIX = "alias:"
_MAX_ENTITY_TAGS = 16
_MAX_ENTITY_ALIASES = 12
_KEY_STRIP_RE = re.compile(r"[\W_]+", re.UNICODE)


def normalize_entity_key(name: str) -> str:
    """实体匹配键：NFKC + 小写，仅保留文字与数字，避免全半角/空格/标点分裂。"""
    text = unicodedata.normalize("NFKC", str(name or "")).casefold()
    return _KEY_STRIP_RE.sub("", text)


def alias_tag_for(name: str) -> str:
    key = normalize_entity_key(name)
    if not key:
        return ""
    return f"{ALIAS_TAG_PREFIX}{sanitize_prompt_literal(key, max_len=64)}"


def parse_entity_tags_json(raw: str | None) -> list[str]:
    import json

    try:
        data = json.loads(raw or "[]")
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(data, list):
        return []
    return [sanitize_prompt_literal(str(item), max_len=80) for item in data if str(item).strip()][:32]


def split_entity_tags(stored_tags: Iterable[Any], *, name: str = "") -> tuple[list[str], list[str]]:
    """把存储标签拆成展示标签与归一化别名键（排除实体自身名称）。"""
    own_key = normalize_entity_key(name)
    tags: list[str] = []
    aliases: list[str] = []
    seen_tags: set[str] = set()
    seen_alias_keys: set[str] = set()
    for raw in stored_tags or []:
        text = sanitize_prompt_literal(str(raw), max_len=80)
        if not text:
            continue
        if text.startswith(ALIAS_TAG_PREFIX):
            key = normalize_entity_key(text[len(ALIAS_TAG_PREFIX) :])
            if key and key != own_key and key not in seen_alias_keys:
                seen_alias_keys.add(key)
                aliases.append(key)
            continue
        if text not in seen_tags:
            seen_tags.add(text)
            tags.append(text)
    return tags[:_MAX_ENTITY_TAGS], aliases[:_MAX_ENTITY_ALIASES]


def build_entity_tags(
    *,
    existing_tags: Iterable[Any] | None,
    tags: list[str] | None,
    aliases: Iterable[str] | None,
    names: Iterable[str] | None,
    name: str,
) -> list[str]:
    """组装存储标签：展示标签 + 归一化别名标签（含实体名称自身匹配键）。"""
    existing_display, existing_aliases = split_entity_tags(existing_tags or [], name=name)
    if tags is not None:
        display_tags = []
        seen_tags: set[str] = set()
        for raw in tags:
            text = sanitize_prompt_literal(str(raw), max_len=32)
            if text and text not in seen_tags:
                seen_tags.add(text)
                display_tags.append(text)
        display_tags = display_tags[:_MAX_ENTITY_TAGS]
    else:
        display_tags = existing_display

    alias_keys: list[str] = []
    seen: set[str] = set()
    for candidate in (*existing_aliases, *(aliases or ()), *(names or ())):
        key = normalize_entity_key(str(candidate or ""))
        if key and key not in seen:
            seen.add(key)
            alias_keys.append(key)
    own_key = normalize_entity_key(name)
    if own_key and own_key not in seen:
        alias_keys.append(own_key)
    return display_tags + [f"{ALIAS_TAG_PREFIX}{key}" for key in alias_keys[: _MAX_ENTITY_ALIASES + 1]]
