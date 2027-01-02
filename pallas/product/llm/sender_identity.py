"""消息发送者身份：区分本 bot / 同部署及协作 bot / 真人，避免 bot 发言被当群友。"""

from __future__ import annotations

import asyncio
import re
import time

from nonebot.adapters.onebot.v11.utils import unescape
from nonebot.exception import AdapterException

from pallas.product.llm.secret_guard import collect_secret_values, redact_secrets
from pallas.product.persona.prompt_guard import sanitize_prompt_literal
from pallas.product.persona.self_identity import resolve_managed_display_name

_group_names: dict[tuple[int, int], tuple[float, str]] = {}
_CQ_AT = re.compile(r"\[CQ:at(?:,[^\]\n]*)?(?:\]|$)", re.IGNORECASE | re.MULTILINE)
_CQ_QQ = re.compile(r",qq=(all|\d{1,12})(?=,|\])", re.IGNORECASE)
_CQ_SEGMENT = re.compile(r"\[CQ:[^\]]*\]", re.IGNORECASE)


def safe_name(value: object, *, secrets: list[str] | None = None) -> str:
    if not value:
        return ""
    redacted, _ = redact_secrets(str(value), secrets=secrets)
    name = sanitize_prompt_literal(redacted, max_len=80)
    name = _CQ_SEGMENT.sub("", name)
    name = name.translate(str.maketrans("", "", "[]【】@<>「」"))
    return re.sub(r"\d{5,}", "", name).strip()[:40]


def remember_group_name(group_id: int, uid: int, name: str) -> None:
    if len(_group_names) >= 4096:
        _group_names.pop(next(iter(_group_names)))
    _group_names[group_id, uid] = (time.monotonic() + (300 if name else 30), name)


def group_name(group_id: int | None, uid: int) -> str:
    expires, name = _group_names.get((group_id or 0, uid), (0, ""))
    return name if expires > time.monotonic() else ""


async def load_group_names(bot, group_id: int, raw: str, *, include_self: bool = True) -> None:
    lookup_member = getattr(bot, "get_group_member_info", None)
    if not callable(lookup_member):
        return
    ids = {int(bot.self_id)} if include_self else set()
    for segment in _CQ_AT.finditer(raw):
        match = _CQ_QQ.search(segment.group())
        if match and match[1].isdigit():
            ids.add(int(match[1]))
        if len(ids) >= 9:
            break

    now = time.monotonic()
    ids = {uid for uid in ids if _group_names.get((group_id, uid), (0, ""))[0] <= now}
    if not ids:
        return
    secrets = collect_secret_values()

    async def lookup(uid: int) -> None:
        try:
            async with asyncio.timeout(0.6):
                info = await lookup_member(group_id=group_id, user_id=uid)
        except (AdapterException, TimeoutError, OSError):
            info = None
        name = ""
        if isinstance(info, dict):
            name = safe_name(info.get("card"), secrets=secrets) or safe_name(info.get("nickname"), secrets=secrets)
        remember_group_name(group_id, uid, name)

    await asyncio.gather(*(lookup(uid) for uid in ids))


def render_mentions(raw: str, group_id: int | None, *, plain_only: bool = False) -> str:
    def replace(match: re.Match[str]) -> str:
        target = _CQ_QQ.search(match.group())
        if not target:
            return "@群友"
        if target[1].lower() == "all":
            return "@全体成员"
        uid = int(target[1])
        name = group_name(group_id, uid)
        if not name and is_peer_bot(uid):
            name = safe_name(resolve_managed_display_name(uid))
        return "@" + (name or "群友")

    if plain_only:
        # 只还原文本段的转义，避免将用户输入的 CQ 字面量重新解释成媒体或提及。
        raw = re.sub(
            r"\[CQ:[^\]]*\]|[^\[]+",
            lambda m: m[0] if m[0].startswith("[CQ:") else unescape(m[0]).replace("[CQ:", "［CQ:"),
            raw,
        )
    text = _CQ_AT.sub(replace, raw)
    if plain_only:
        text = _CQ_SEGMENT.sub("", text).strip()
    if "@" not in text:
        return text
    return re.sub(r"\[CQ:[^\]]*\]|https?://\S+|@\d{5,}", lambda m: "@群友" if m[0].startswith("@") else m[0], text)


_peer_bot_cache: frozenset[int] | None = None


def clear_sender_identity_cache() -> None:
    global _peer_bot_cache
    _peer_bot_cache = None
    _group_names.clear()


def peer_bot_ids() -> frozenset[int]:
    """同部署 + 联邦协作 bot 的 QQ 集合；运行时装缓存，避免频繁读 Redis。"""
    global _peer_bot_cache
    if _peer_bot_cache is not None:
        return _peer_bot_cache
    ids: set[int] = set()
    try:
        from pallas.core.platform.multi_bot.fleet import get_catalog_bot_ids

        ids.update(int(qq) for qq in get_catalog_bot_ids())
    except Exception:
        pass
    try:
        from pallas.core.platform.federate.peer_bots import get_federate_peer_bot_ids

        ids.update(int(qq) for qq in get_federate_peer_bot_ids())
    except Exception:
        pass
    _peer_bot_cache = frozenset(ids)
    return _peer_bot_cache


def is_peer_bot(user_id: object) -> bool:
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    if uid <= 0:
        return False
    return uid in peer_bot_ids()


def sender_kind(user_id: object, *, self_bot_id: object) -> str:
    """返回 self / peer_bot / human 之一。"""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return "human"
    try:
        self_id = int(self_bot_id)
    except (TypeError, ValueError):
        self_id = 0
    if uid > 0 and uid == self_id:
        return "self"
    return "peer_bot" if is_peer_bot(uid) else "human"


def speaker_label(
    user_id: object,
    sender_name: object,
    *,
    self_bot_id: object,
    secrets: list[str] | None = None,
    group_id: int | None = None,
) -> str:
    """给消息发送者一个面向模型的称呼：本 bot / 其他 bot / 真人昵称。"""
    kind = sender_kind(user_id, self_bot_id=self_bot_id)
    if kind == "self":
        name = group_name(group_id, int(user_id)) or safe_name(sender_name, secrets=secrets)
        return f"你自己（{name}）" if name else "你自己"
    if kind == "peer_bot":
        name = safe_name(resolve_managed_display_name(int(user_id)), secrets=secrets) or safe_name(
            sender_name, secrets=secrets
        )
        return f"同伴Bot（{name}）" if name else f"同伴Bot#{int(user_id) % 10000:04d}"
    name = safe_name(sender_name, secrets=secrets)
    if name:
        return name
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        uid = 0
    return f"群友#{uid % 10000:04d}"
