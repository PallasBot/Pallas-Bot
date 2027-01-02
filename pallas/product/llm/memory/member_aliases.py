"""群成员历史称呼台账：按 (bot_id, group_id, user_id) 增量记录群名片与 QQ 昵称。

严格约束：
- 仅按已验证的 (bot_id, group_id, user_id) 归档，不跨群、不跨 Bot、不按昵称自动合并不同用户。
- 读写均在进程间文件锁内完成，避免多进程丢更新；热路径通过内存快照跳过未变更的写盘。
- 仅保存脱敏后的称呼，不面向模型暴露原始 QQ 号；支持 TTL 过期与按成员清理。
"""

from __future__ import annotations

import asyncio
import json
import operator
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path  # noqa: TC003
from typing import Any

from nonebot import logger

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.logging import log_rate_limited
from pallas.product.persona.prompt_guard import sanitize_prompt_literal

_MAX_ALIASES_PER_MEMBER = 5
_MAX_MEMBERS_PER_GROUP = 500
_ALIAS_TTL_SEC = 90 * 86400
_CQ_SEGMENT_RE = re.compile(r"\[CQ:[^\]]*\]", re.IGNORECASE)
_DISPLAY_CONTROL_RE = re.compile(r"[\[\]【】（）()@]")
_FALLBACK_SPEAKER_RE = re.compile(r"^群友#\d{4}$")

_cache_lock = threading.Lock()
_cache_signature: tuple[str, int, int, int] | None = None
_cache_records: dict[str, dict[str, Any]] = {}


@dataclass(frozen=True, slots=True)
class MemberAliasRecord:
    bot_id: int
    group_id: int
    user_id: int
    card: str = ""
    nickname: str = ""
    aliases: tuple[str, ...] = ()
    updated_at: int = 0

    @property
    def display_name(self) -> str:
        return self.card or self.nickname or (self.aliases[0] if self.aliases else "")


def sanitize_member_name(raw_name: object, *, max_len: int = 40) -> str:
    text = _CQ_SEGMENT_RE.sub("", str(raw_name or ""))
    text = _DISPLAY_CONTROL_RE.sub("", text)
    cleaned = sanitize_prompt_literal(text, max_len=max_len)
    if not cleaned or _FALLBACK_SPEAKER_RE.fullmatch(cleaned):
        return ""
    return cleaned


def _store_path() -> Path:
    from pallas.product.llm.memory.ops import _data_dir

    return _data_dir() / "member_aliases.json"


def _record_key(bot_id: int, group_id: int, user_id: int) -> str:
    return f"{int(bot_id)}:{int(group_id)}:{int(user_id)}"


def _file_signature(path: Path) -> tuple[str, int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (str(path), int(stat.st_mtime_ns), int(stat.st_size), int(stat.st_ino))


def clear_member_alias_cache_for_tests() -> None:
    global _cache_signature, _cache_records
    with _cache_lock:
        _cache_signature = None
        _cache_records = {}


def _read_store_unlocked(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        log_rate_limited(
            logger,
            "warning",
            "llm.member_aliases.read",
            "Member alias store could not be read from [{}]: [{}]",
            path,
            exc,
        )
        return {}
    items = raw.get("records") if isinstance(raw, dict) else None
    if not isinstance(items, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, value in items.items():
        if isinstance(key, str) and isinstance(value, dict):
            out[key] = dict(value)
    return out


def _read_records_cached() -> dict[str, dict[str, Any]]:
    global _cache_signature, _cache_records
    path = _store_path()
    sig = _file_signature(path)
    with _cache_lock:
        if sig is not None and sig == _cache_signature:
            return _cache_records
        if sig is None and _cache_signature is None and not _cache_records:
            return _cache_records
    loaded = _read_store_unlocked(path)
    sig_after = _file_signature(path)
    with _cache_lock:
        _cache_signature = sig_after
        _cache_records = loaded
        return _cache_records


def _safe_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _is_expired(updated_at: int, *, now: int) -> bool:
    return updated_at > 0 and (now - updated_at) > _ALIAS_TTL_SEC


def _merge_aliases(existing: list[str], *incoming: str) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for raw in (*incoming, *existing):
        name = sanitize_member_name(raw)
        if not name:
            continue
        folded = name.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        merged.append(name)
        if len(merged) >= _MAX_ALIASES_PER_MEMBER:
            break
    return merged


def _prune_scope_records(
    records: dict[str, dict[str, Any]],
    *,
    bot_id: int,
    group_id: int,
    now: int,
) -> None:
    prefix = f"{int(bot_id)}:{int(group_id)}:"
    scoped: list[tuple[int, str]] = []
    for key in list(records):
        item = records[key]
        if not isinstance(item, dict) or _to_record(item) is None:
            records.pop(key, None)
            continue
        updated = _safe_int(item.get("updated_at"), -1)
        if updated < 0 or _is_expired(updated, now=now):
            records.pop(key, None)
            continue
        if key.startswith(prefix):
            scoped.append((updated, key))
    if len(scoped) <= _MAX_MEMBERS_PER_GROUP:
        return
    scoped.sort(key=operator.itemgetter(0))
    for _updated, key in scoped[: len(scoped) - _MAX_MEMBERS_PER_GROUP]:
        records.pop(key, None)


def _to_record(raw: dict[str, Any]) -> MemberAliasRecord | None:
    bot_id = _safe_int(raw.get("bot_id"))
    group_id = _safe_int(raw.get("group_id"))
    user_id = _safe_int(raw.get("user_id"))
    if bot_id <= 0 or group_id <= 0 or user_id <= 0:
        return None
    updated_at = _safe_int(raw.get("updated_at"), -1)
    if updated_at < 0:
        return None
    card = sanitize_member_name(raw.get("card"))
    nickname = sanitize_member_name(raw.get("nickname"))
    raw_aliases = raw.get("aliases") if isinstance(raw.get("aliases"), list) else []
    aliases = tuple(_merge_aliases([str(item) for item in raw_aliases], card, nickname))
    return MemberAliasRecord(
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        card=card,
        nickname=nickname,
        aliases=aliases,
        updated_at=updated_at,
    )


def observe_member_names(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    *,
    card: object = "",
    nickname: object = "",
    now: int | None = None,
) -> bool:
    """增量记录同群成员观察到的群名片与 QQ 昵称；未变化时零写盘。"""
    if not bot_id or not group_id or int(group_id) <= 0 or not user_id or int(user_id) <= 0:
        return False
    clean_card = sanitize_member_name(card)
    clean_nick = sanitize_member_name(nickname)
    if not clean_card and not clean_nick:
        return False
    key = _record_key(bot_id, int(group_id), user_id)
    ts = int(now if now is not None else time.time())
    cached = _read_records_cached().get(key)
    if cached is not None:
        cached_updated = _safe_int(cached.get("updated_at"), -1)
        if (
            cached_updated >= 0
            and not _is_expired(cached_updated, now=ts)
            and str(cached.get("card") or "") == clean_card
            and str(cached.get("nickname") or "") == clean_nick
        ):
            return False

    path = _store_path()
    global _cache_signature, _cache_records
    with _cache_lock, interprocess_file_lock(path.with_suffix(".lock")):
        records = _read_store_unlocked(path)
        current = records.get(key)
        prev_aliases = list(current.get("aliases") or []) if isinstance(current, dict) else []
        prev_card = str(current.get("card") or "") if isinstance(current, dict) else ""
        prev_nick = str(current.get("nickname") or "") if isinstance(current, dict) else ""
        prev_updated = _safe_int(current.get("updated_at"), -1) if isinstance(current, dict) else -1
        if (
            prev_updated >= 0
            and not _is_expired(prev_updated, now=ts)
            and prev_card == clean_card
            and prev_nick == clean_nick
        ):
            _cache_records = records
            _cache_signature = _file_signature(path)
            return False
        aliases = _merge_aliases(prev_aliases, clean_card, clean_nick, prev_card, prev_nick)
        records[key] = {
            "bot_id": int(bot_id),
            "group_id": int(group_id),
            "user_id": int(user_id),
            "card": clean_card,
            "nickname": clean_nick,
            "aliases": aliases,
            "updated_at": ts,
        }
        _prune_scope_records(records, bot_id=int(bot_id), group_id=int(group_id), now=ts)
        payload = json.dumps({"version": 1, "records": records}, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(path, payload)
        _cache_records = records
        _cache_signature = _file_signature(path)
    return True


async def observe_member_names_async(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    *,
    card: object = "",
    nickname: object = "",
) -> bool:
    """在工作线程执行称呼台账写入，避免文件锁阻塞事件循环。"""
    if not bot_id or not group_id or int(group_id) <= 0 or not user_id or int(user_id) <= 0:
        return False
    clean_card = sanitize_member_name(card)
    clean_nick = sanitize_member_name(nickname)
    if not clean_card and not clean_nick:
        return False
    key = _record_key(bot_id, int(group_id), user_id)
    ts = int(time.time())
    cached = _read_records_cached().get(key)
    if cached is not None:
        cached_updated = _safe_int(cached.get("updated_at"), -1)
        if (
            cached_updated >= 0
            and not _is_expired(cached_updated, now=ts)
            and str(cached.get("card") or "") == clean_card
            and str(cached.get("nickname") or "") == clean_nick
        ):
            return False
    return await asyncio.to_thread(
        observe_member_names,
        int(bot_id),
        int(group_id),
        int(user_id),
        card=clean_card,
        nickname=clean_nick,
        now=ts,
    )


def get_member_alias_record(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    *,
    now: int | None = None,
) -> MemberAliasRecord | None:
    if not bot_id or not group_id or int(group_id) <= 0 or not user_id or int(user_id) <= 0:
        return None
    raw = _read_records_cached().get(_record_key(bot_id, int(group_id), user_id))
    if raw is None:
        return None
    ts = int(now if now is not None else time.time())
    record = _to_record(raw)
    if record is None or _is_expired(record.updated_at, now=ts):
        return None
    return record


def list_group_member_alias_records(
    bot_id: int,
    group_id: int | None,
    *,
    now: int | None = None,
) -> list[MemberAliasRecord]:
    if not bot_id or not group_id or int(group_id) <= 0:
        return []
    prefix = f"{int(bot_id)}:{int(group_id)}:"
    ts = int(now if now is not None else time.time())
    out: list[MemberAliasRecord] = []
    for key, raw in _read_records_cached().items():
        if not key.startswith(prefix):
            continue
        record = _to_record(raw)
        if record is None or _is_expired(record.updated_at, now=ts):
            continue
        out.append(record)
    return out


def forget_member_aliases(
    bot_id: int,
    group_id: int | None,
    user_id: int | None = None,
) -> int:
    """删除指定成员或整群的历史称呼记录，返回删除条数。"""
    if not bot_id or not group_id or int(group_id) <= 0:
        return 0
    path = _store_path()
    global _cache_signature, _cache_records
    with _cache_lock, interprocess_file_lock(path.with_suffix(".lock")):
        records = _read_store_unlocked(path)
        if user_id is not None and int(user_id) > 0:
            keys = [_record_key(bot_id, int(group_id), int(user_id))]
        else:
            prefix = f"{int(bot_id)}:{int(group_id)}:"
            keys = [key for key in records if key.startswith(prefix)]
        removed = sum(1 for key in keys if records.pop(key, None) is not None)
        if removed:
            payload = json.dumps({"version": 1, "records": records}, ensure_ascii=False, indent=2) + "\n"
            atomic_write_text(path, payload)
        _cache_records = records
        _cache_signature = _file_signature(path)
    return removed
