"""历史读取按消费账号复查；每批只读取一次配置和本地词表。"""

import os
from collections.abc import Iterable
from typing import Literal

from pallas.core.foundation.config.repo_settings import (
    inherited_repo_settings,
    merged_repo_settings_upper,
    original_repo_env_value,
)

from .config import get_message_scrub_config, is_message_scrub_enabled
from .group_extra import bot_scrub_extra_hits, group_scrub_extra_hits
from .local_lexicon import local_automaton, reload_local_lexicon_caches

type HistoryUse = Literal["ai", "memory", "summary"]

_ENABLED_ENV_KEY = "PALLAS_MESSAGE_SCRUB_ENABLED"


def refresh_work_history_config(previous_keys: set[str]) -> set[str]:
    """work 启动环境保留旧值，按磁盘快照更新本地匹配和群洞察策略。"""
    cfg = get_message_scrub_config()
    disk = merged_repo_settings_upper()
    names = ("inbound_filter_substrings", "scrub_lexicon_path", "scrub_lexicon_extra", "scrub_history_summary")
    fields = {f"PALLAS_{name.upper()}": name for name in names}
    tracked = fields.keys() | {_ENABLED_ENV_KEY}
    keys = tracked & disk.keys()
    enabled = disk.get(_ENABLED_ENV_KEY, original_repo_env_value(_ENABLED_ENV_KEY))
    if enabled is None:
        os.environ.pop(_ENABLED_ENV_KEY, None)
    else:
        os.environ[_ENABLED_ENV_KEY] = enabled
    changes = {fields[key]: disk[key] for key in fields.keys() & disk.keys()}
    removed = (previous_keys & fields.keys()) - keys
    if removed:
        for key, value in inherited_repo_settings(removed).items():
            name = fields[key]
            changes[name] = value if value is not None else type(cfg).model_fields[name].default
    updated = type(cfg).model_validate({**cfg.model_dump(), **changes})
    if updated != cfg:
        for name in changes:
            setattr(cfg, name, getattr(updated, name))
        reload_local_lexicon_caches()
    return keys


def history_identity(row: object, group_id: int) -> tuple:
    group = getattr(row, "group_id", None) or group_id
    mid = getattr(row, "message_id", None)
    if isinstance(mid, str):
        try:
            mid = int(mid)
        except ValueError:
            mid = None
    if type(mid) is int and mid:
        return group, mid
    sender, timestamp = getattr(row, "user_id", None), getattr(row, "time", None)
    content = getattr(row, "raw_message", None) or getattr(row, "plain_text", None)
    if sender and timestamp and content:
        return group, sender, timestamp, str(content)
    return (id(row),)


def history_messages[T](messages: Iterable[T], *, group_id: int, bot_id: int | None, use: HistoryUse = "ai") -> list[T]:
    cfg = get_message_scrub_config()
    allowed = {"ai": cfg.scrub_history_ai, "memory": cfg.scrub_history_memory, "summary": cfg.scrub_history_summary}
    if allowed[use] or not is_message_scrub_enabled():
        return list(messages)
    rows = list(messages)
    blocked = {
        history_identity(row, group_id)
        for row in rows
        if getattr(row, "scrub_blocked", None) is True
        and (bot_id is None or getattr(row, "bot_id", None) is None or int(row.bot_id) == int(bot_id))
    }
    ac = local_automaton()
    visible = []
    for row in rows:
        if blocked and history_identity(row, group_id) in blocked:
            continue
        plain = str(getattr(row, "plain_text", "") or "").lower()
        raw = str(getattr(row, "raw_message", "") or "").lower()
        if ac and (ac.contains(plain) or (raw != plain and ac.contains(raw))):
            continue
        if group_scrub_extra_hits(group_id=group_id, plain_text=plain, raw_message=raw):
            continue
        account = bot_id or getattr(row, "bot_id", None)
        if bot_scrub_extra_hits(bot_id=account, plain_text=plain, raw_message=raw):
            continue
        visible.append(row)
    return visible
