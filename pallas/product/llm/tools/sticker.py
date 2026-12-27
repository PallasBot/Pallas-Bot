"""表情库 builtin LLM tools：发送 / 收藏 / 搜索。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pallas.product.llm.sticker_library import (
    collect_sticker_bytes,
    describe_sticker_record,
    find_sticker_by_id,
    read_sticker_bytes,
    record_label,
    search_library_stickers,
    select_library_sticker,
)
from pallas.product.llm.sticker_pending import queue_pending_sticker
from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.registry import LlmToolSpec, register_tool

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext

STICKER_DOMAIN = "sticker"
_SIDE_EFFECT = frozenset({ToolCapability.SIDE_EFFECTING.value, ToolCapability.REQUIRES_GROUP_CONTEXT.value})
_READ_ONLY = frozenset({ToolCapability.READ_ONLY.value})
_MAX_COLLECT_IMAGES = 3
_FETCH_TIMEOUT_SEC = 8.0
_EMOTION_ALIASES = (
    ("愤怒", "生气"),
    ("恼火", "生气"),
    ("气愤", "生气"),
    ("高兴", "开心"),
    ("快乐", "开心"),
    ("喜欢", "开心"),
    ("伤心", "难过"),
    ("悲伤", "难过"),
    ("震惊", "惊讶"),
    ("惊奇", "惊讶"),
    ("尴尬", "无语"),
    ("无奈", "无语"),
    ("紧张", "害羞"),
)


def register_sticker_tools() -> None:
    register_tool(
        LlmToolSpec(
            name="sticker.send",
            description=(
                "从表情库挑一张表情包，在这条回复文字后发送。可按情绪、画面描述或已有表情 ID 选择，"
                "也可引用当前/被引用消息里的图片直接发送。用户明确要发表情、斗图、回怼或接梗时使用；"
                "只是讨论表情含义、要求制作表情包时不要用。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "emotion": {
                        "type": "string",
                        "description": "想表达的情绪或语气，如 开心、无语、害羞、得意",
                    },
                    "content": {
                        "type": "string",
                        "description": "期望的画面、人物、动作或文字描述",
                    },
                    "sticker_id": {
                        "type": "string",
                        "description": "可选，表情库里的表情 ID（search 结果中的 sticker_id）",
                    },
                    "message_id": {
                        "type": "string",
                        "description": "可选，引用消息里的图片：填 current 当前消息、reply 被引用消息，或消息 ID",
                    },
                    "index": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "引用消息中第几张图片，从 0 开始，默认 0",
                    },
                },
            },
            domains=frozenset({STICKER_DOMAIN, "chat"}),
            handler=handle_sticker_send,
            capabilities=_SIDE_EFFECT,
            hints=frozenset({
                "发表情",
                "发个表情",
                "来个表情",
                "贴个表情",
                "甩个表情",
                "发张表情",
                "来张表情",
                "配个表情",
                "发表情包",
                "斗图",
            }),
            estimated_duration_ms=800,
        )
    )
    register_tool(
        LlmToolSpec(
            name="sticker.search",
            description="搜索表情库里符合情绪、画面或文字描述的表情包，返回可用表情 ID 与描述。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要搜索的情绪、画面或关键词"},
                },
                "required": ["query"],
            },
            domains=frozenset({STICKER_DOMAIN, "chat"}),
            handler=handle_sticker_search,
            capabilities=_READ_ONLY,
            read_only=True,
            visibility="deferred",
            hints=frozenset({
                "搜表情",
                "搜个表情",
                "找表情",
                "找个表情",
                "查表情",
                "表情库",
                "有哪些表情",
                "有哪些表情包",
                "表情搜索",
            }),
        )
    )
    register_tool(
        LlmToolSpec(
            name="sticker.collect",
            description=(
                "把当前消息或被引用消息里的图片收藏进表情库。用户说「收了」「收藏这个表情」"
                "「存起来以后用」时使用；普通图片讨论不要调用。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "message_id": {
                        "type": "string",
                        "description": "可选，current 当前消息、reply 被引用消息，或消息 ID；默认当前消息",
                    },
                    "index": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "只收藏消息中的第几张图片，从 0 开始；不填则收藏全部",
                    },
                },
            },
            domains=frozenset({STICKER_DOMAIN, "chat"}),
            handler=handle_sticker_collect,
            capabilities=_SIDE_EFFECT,
            hints=frozenset({
                "收藏表情",
                "收藏这个表情",
                "收藏这张表情",
                "存表情",
                "收了",
                "收了这张",
                "把这张收了",
                "收藏这张图",
                "收进表情库",
                "收藏为表情",
            }),
        )
    )


def build_sticker_intent(emotion: str = "", content: str = "") -> str:
    from pallas.product.llm.sticker_labels import ACTION_VOCABULARY, EMOTION_VOCABULARY, TONE_VOCABULARY

    parts: list[str] = []
    emotion_text = str(emotion or "").strip()
    if emotion_text:
        matched = False
        for key, vocabulary in (
            ("emotion", EMOTION_VOCABULARY),
            ("action", ACTION_VOCABULARY),
            ("tone", TONE_VOCABULARY),
        ):
            for word in vocabulary:
                if word in emotion_text:
                    parts.append(f"{key}:{word}")
                    matched = True
        if not matched:
            mapped = next((target for alias, target in _EMOTION_ALIASES if alias in emotion_text), "")
            parts.append(f"emotion:{mapped}" if mapped else f"usage:{emotion_text[:160]}")
    content_text = str(content or "").strip()
    if content_text:
        parts.append(f"usage:{content_text[:160]}")
    return " ".join(dict.fromkeys(parts))


def _context_group_id(context: ToolInvokeContext | None) -> int:
    group_id = getattr(context, "group_id", None) if context is not None else None
    try:
        return int(group_id or 0)
    except (TypeError, ValueError):
        return 0


def _sticker_config_ready() -> str:
    from pallas.product.llm.config import get_llm_config

    cfg = get_llm_config()
    if not bool(getattr(cfg, "llm_chat_sticker_enabled", True)):
        return "sticker_send_disabled"
    if not bool(getattr(cfg, "llm_sticker_library_enabled", True)):
        return "sticker_library_disabled"
    return ""


async def _bytes_from_url(url: str) -> bytes | None:
    if not url:
        return None
    from pallas.core.shared.utils import media_cache
    from pallas.product.llm.sticker_library import MAX_STICKER_BYTES

    try:
        cached = await media_cache.get_image_by_url(url)
    except Exception:
        cached = None
    if cached:
        return cached if len(cached) <= MAX_STICKER_BYTES else None
    if not media_cache.is_valid_image_http_url(url):
        return None
    try:
        content, _status = await asyncio.wait_for(
            media_cache._fetch_image_bytes(url),
            _FETCH_TIMEOUT_SEC,
        )
    except Exception:
        return None
    if not content or len(content) > MAX_STICKER_BYTES:
        return None
    return content


def _extract_message_image_refs(raw_message: str) -> list[tuple[str, str]]:
    from nonebot.adapters.onebot.v11 import Message

    from pallas.core.shared.utils.media_cache import normalize_image_cq_code

    refs: list[tuple[str, str]] = []
    if "[CQ:image" not in str(raw_message or ""):
        return refs
    try:
        message = Message(raw_message)
    except Exception:
        return refs
    for segment in message:
        if segment.type != "image":
            continue
        code = normalize_image_cq_code(segment)
        url = str(segment.data.get("url") or "").strip()
        if not url:
            file_value = str(segment.data.get("file") or "").strip()
            if file_value.startswith(("http://", "https://")):
                url = file_value
        if code or url:
            refs.append((code, url))
    return refs


async def _bytes_for_cq_refs(refs: list[tuple[str, str]], index: int | None) -> list[bytes]:
    from pallas.core.shared.utils import media_cache

    if index is not None:
        refs = refs[index : index + 1] if 0 <= index < len(refs) else []
    result: list[bytes] = []
    for code, url in refs[:_MAX_COLLECT_IMAGES]:
        content: bytes | None = None
        if code:
            try:
                content = await media_cache.get_image(code)
            except Exception:
                content = None
        if not content and url:
            content = await _bytes_from_url(url)
        if content:
            result.append(content)
    return result


async def _message_image_refs(context: ToolInvokeContext, message_ref: str) -> list[tuple[str, str]]:
    from pallas.core.foundation.db import make_message_repository

    group_id = _context_group_id(context)
    if group_id <= 0:
        return []
    ref = str(message_ref or "").strip().lower()
    if ref in {"current", "self", "当前"}:
        message_id = getattr(context, "message_id", None)
    elif ref in {"reply", "quoted", "引用"}:
        message_id = getattr(context, "reply_to_message_id", None)
    else:
        try:
            message_id = int(ref)
        except (TypeError, ValueError):
            message_id = None
    if message_id is None:
        return []
    try:
        rows = await make_message_repository().find_by_message_ids(group_id, [int(message_id)])
    except Exception:
        return []
    from pallas.product.message_scrub.history import history_messages

    visible = history_messages(rows, group_id=group_id, bot_id=context.bot_id)
    if not visible or len(visible) != len(rows):
        return []
    return _extract_message_image_refs(str(getattr(visible[0], "raw_message", "") or ""))


def _source_segment_image_refs(context: ToolInvokeContext | None) -> list[tuple[str, str]]:
    refs: list[tuple[str, str]] = []
    for item in getattr(context, "source_segments", ()) or ():
        if not isinstance(item, dict) or str(item.get("type") or "") != "image":
            continue
        url = str(item.get("url") or "").strip()
        file_value = str(item.get("file") or "").strip()
        if not url and file_value.startswith(("http://", "https://")):
            url = file_value
        if url or file_value:
            refs.append((str(item.get("file") or ""), url))
    return refs


async def _resolve_context_images(
    context: ToolInvokeContext | None,
    message_ref: str,
    *,
    index: int | None = None,
) -> list[bytes]:
    if context is None:
        return []
    ref = str(message_ref or "").strip().lower()
    if ref in {"current", "self", "当前"}:
        from_segments = _source_segment_image_refs(context)
        if from_segments:
            if index is not None:
                from_segments = from_segments[index : index + 1] if 0 <= index < len(from_segments) else []
            images: list[bytes] = []
            for _code, url in from_segments[:_MAX_COLLECT_IMAGES]:
                content = await _bytes_from_url(url) if url else None
                if content:
                    images.append(content)
            if images:
                return images
    if ref:
        images = await _bytes_for_cq_refs(await _message_image_refs(context, ref), index)
        if images:
            return images
        if ref in {"current", "self", "当前"}:
            reply_id = getattr(context, "reply_to_message_id", None)
            if reply_id is not None:
                return await _bytes_for_cq_refs(await _message_image_refs(context, "reply"), index)
        return images
    message_id = getattr(context, "message_id", None)
    if message_id is not None:
        images = await _bytes_for_cq_refs(await _message_image_refs(context, "current"), index)
        if images:
            return images
    reply_id = getattr(context, "reply_to_message_id", None)
    if reply_id is not None:
        images = await _bytes_for_cq_refs(await _message_image_refs(context, "reply"), index)
        if images:
            return images
    from_segments = _source_segment_image_refs(context)
    if from_segments:
        if index is not None:
            from_segments = from_segments[index : index + 1] if 0 <= index < len(from_segments) else []
        images = []
        for _code, url in from_segments[:_MAX_COLLECT_IMAGES]:
            content = await _bytes_from_url(url) if url else None
            if content:
                images.append(content)
        return images
    return []


def _parse_index(arguments: dict[str, Any], *, default: int | None = None) -> int | None:
    raw = arguments.get("index")
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(0, value)


async def handle_sticker_send(
    arguments: dict[str, Any],
    context: ToolInvokeContext | None = None,
) -> dict[str, Any]:
    group_id = _context_group_id(context)
    if context is None or group_id <= 0:
        return {"ok": False, "error": "group_context_required"}
    if reason := _sticker_config_ready():
        return {"ok": False, "error": reason}
    arguments = arguments if isinstance(arguments, dict) else {}
    content_hash = ""
    caption = ""
    intent = ""
    message_ref = str(arguments.get("message_id") or "").strip()
    index = _parse_index(arguments, default=None)
    sticker_id = str(arguments.get("sticker_id") or "").strip()
    if message_ref:
        images = await _resolve_context_images(context, message_ref, index=index)
        if not images:
            return {"ok": False, "error": "context_image_not_found"}
        content = images[0]
        record = await collect_sticker_bytes(
            content,
            source="context",
            group_id=group_id,
            user_id=int(context.user_id or 0),
        )
        if record is None:
            return {"ok": False, "error": "sticker_store_failed"}
        label = record_label(record)
        content_hash = str(record.get("content_hash") or "")
        caption = label.caption if label is not None else "消息里的表情"
        intent = f"usage:{message_ref[:160]}"
    elif sticker_id:
        record = await find_sticker_by_id(sticker_id)
        if record is None:
            return {"ok": False, "error": "sticker_not_found"}
        label = record_label(record)
        if label is not None and not label.is_sticker:
            return {"ok": False, "error": "not_a_sticker"}
        content_hash = str(record.get("content_hash") or "")
        caption = label.caption if label is not None else ""
        intent = f"usage:{sticker_id[:160]}"
    else:
        intent = build_sticker_intent(
            str(arguments.get("emotion") or ""),
            str(arguments.get("content") or ""),
        )
        if not intent:
            return {"ok": False, "error": "intent_required"}
        from pallas.product.llm.sticker_followup import recent_repeater_image_hashes

        pick = await select_library_sticker(
            intent,
            recent_hashes=recent_repeater_image_hashes(group_id),
        )
        if pick is None:
            return {
                "ok": False,
                "error": "no_matching_sticker",
                "result": {"hint": "表情库没有匹配的表情包，不要编造已发送；可换个情绪描述或先收藏表情。"},
            }
        content_hash = pick.content_hash
        caption = pick.label.caption
    queued, _entry = queue_pending_sticker(
        str(getattr(context, "request_id", "") or ""),
        bot_id=int(getattr(context, "bot_id", 0) or 0),
        group_id=group_id,
        user_id=int(getattr(context, "user_id", 0) or 0),
        content_hash=content_hash,
        caption=caption,
        intent=intent,
    )
    return {
        "ok": True,
        "result": {
            "queued": True,
            "already_queued": not queued,
            "sticker_id": content_hash[:12],
            "content_hash": content_hash,
            "caption": caption,
            "summary": "已安排在文字回复后发送这张表情包；不要再说已发送，也不要附加 [表情：…] 标记。",
        },
    }


async def handle_sticker_search(
    arguments: dict[str, Any],
    context: ToolInvokeContext | None = None,
) -> dict[str, Any]:
    del context
    query = str((arguments or {}).get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "query_required"}
    items = await search_library_stickers(query, limit=8)
    return {
        "ok": True,
        "result": {
            "query": query,
            "count": len(items),
            "items": items,
            "summary": f"表情库找到 {len(items)} 张匹配表情。" if items else "表情库没有匹配的表情。",
        },
    }


async def handle_sticker_collect(
    arguments: dict[str, Any],
    context: ToolInvokeContext | None = None,
) -> dict[str, Any]:
    group_id = _context_group_id(context)
    if context is None or group_id <= 0:
        return {"ok": False, "error": "group_context_required"}
    if reason := _sticker_config_ready():
        return {"ok": False, "error": reason}
    arguments = arguments if isinstance(arguments, dict) else {}
    message_ref = str(arguments.get("message_id") or "").strip()
    index = _parse_index(arguments, default=None)
    images = await _resolve_context_images(context, message_ref or "current", index=index)
    if not images:
        return {"ok": False, "error": "context_image_not_found"}
    existed = set()
    items: list[dict[str, Any]] = []
    for content in images[:_MAX_COLLECT_IMAGES]:
        from pallas.product.llm.sticker_labels import content_hash_for_bytes

        content_hash = content_hash_for_bytes(content)
        if await read_sticker_bytes(content_hash):
            existed.add(content_hash)
        record = await collect_sticker_bytes(
            content,
            source="manual",
            group_id=group_id,
            user_id=int(context.user_id or 0),
        )
        if record is None:
            continue
        item = describe_sticker_record(record)
        item["already_present"] = content_hash in existed
        items.append(item)
    if not items:
        return {"ok": False, "error": "sticker_store_failed"}
    return {
        "ok": True,
        "result": {
            "count": len(items),
            "items": items,
            "summary": f"已收藏 {len(items)} 张表情进表情库。",
        },
    }
