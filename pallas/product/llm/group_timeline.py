"""最近群消息的共享时间线上下文。"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from nonebot import get_bots, logger

from pallas.core.foundation.db import (
    Message,
    make_image_cache_repository,
    make_message_repository,
    make_sticker_label_repository,
)
from pallas.product.llm import sender_identity
from pallas.product.llm.reply_target_candidates import message_recalled
from pallas.product.llm.secret_guard import collect_secret_values
from pallas.product.llm.sender_identity import speaker_label
from pallas.product.llm.session_models import normalize_group_scope
from pallas.product.llm.vision_content import (
    extract_url_from_cq_segment,
    extract_vision_message_payload,
    preview_literal,
    special_plain_text,
    vision_segments,
)
from pallas.product.persona.prompt_guard import sanitize_prompt_block, sanitize_prompt_literal

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pallas.product.llm.current_turn_decision import ReplyTargetCandidate
    from pallas.product.llm.memory.member_context import ReferencedMemberInfo

_TIMELINE_MAX_IMAGES = 3
_TIMELINE_WINDOW_SEC = 120
_TIMELINE_TRIGGERS = frozenset({"alias", "mention", "followup", "ambient", "vision"})


_AMBIENT_CONTEXT_CUES = re.compile(
    r"\[CQ:reply[,\]]|[这那][个件种条段位些款里]|[他她它](?:们|说|问|提|发|觉得|的)|"
    r"^(?:这|那|所以|我也|我还|接下来)|刚[才刚]|然后|后来|接着|继续|还有呢|刚说|上面|前面|之前|上次|"
    r"[这那]张|图里|图中|图片|截图|上图|这是谁|这是啥|这是什么|什么意思|怎么回事|怎么办|你怎么看|为啥|"
    r"群聊|群里|群消息|聊天记录|聊了(?:些?什么|啥)|在聊(?:什么|啥)|谁[说提问发定]的"
)
_DIRECT_QUESTION = re.compile(
    r"[?？吗]|怎么|如何|为什么|能不能|帮我|什么|哪里|哪儿|哪款|多少|有没有|要不要|是不是|能否|是谁"
)
_AMBIENT_REQUEST_PREFIX = re.compile(r"^(?:请)?(?:推荐|介绍|解释)一下")
_AMBIENT_TOPIC_FILLER = re.compile(
    r"(?:牛牛|你觉得|你知道|我想问|请问|请帮|帮我|帮忙|能不能|可不可以|可以|有没有|是不是|要不要|"
    r"是谁|怎么样|怎么|如何|为什么|哪里|哪儿|什么|一下|看看|今天|昨天|明天|最近|现在|吗|呢)"
)


_STOP_JOKE_CUES = ("停梗", "别拿", "别再", "不要再", "别提", "不想再聊", "到此为止")
_JOKE_CUES = ("梗", "玩笑", "开玩笑")


def explicitly_stops_joke(text: str) -> bool:
    return "停梗" in text or (any(cue in text for cue in _STOP_JOKE_CUES) and any(cue in text for cue in _JOKE_CUES))


def direct_topic_tokens(text: str) -> set[str]:
    from pallas.product.llm.memory.retrieve import strip_memory_template_noise, tokenize_for_memory

    if _AMBIENT_CONTEXT_CUES.search(text) or not (_AMBIENT_REQUEST_PREFIX.match(text) or _DIRECT_QUESTION.search(text)):
        return set()
    subject = _AMBIENT_REQUEST_PREFIX.sub("", strip_memory_template_noise(text))
    topic = _AMBIENT_TOPIC_FILLER.sub(" ", subject)
    return tokenize_for_memory(topic)


_GENERIC_SENDER_TOKENS = frozenset({"群友", "朋友", "大家", "牛牛", "群主", "管理", "管理员", "大佬", "老师"})


def sender_matches_direct_topic(topics: set[str], sender_name: str) -> bool:
    folded = str(sender_name or "").strip().casefold()
    if not folded:
        return False
    return any(
        len(token) >= 2 and token not in _GENERIC_SENDER_TOKENS and token in folded
        for token in (item.casefold() for item in topics)
    )


def matches_direct_topic(topics: set[str], text: str) -> bool:
    from pallas.product.llm.memory.retrieve import strip_memory_template_noise, tokenize_for_memory

    return explicitly_stops_joke(text) or bool(
        topics.intersection(tokenize_for_memory(strip_memory_template_noise(text)))
    )


@dataclass(frozen=True, slots=True)
class GroupTimelineImage:
    speaker: str
    text: str
    url: str


@dataclass(frozen=True, slots=True)
class GroupTimelineContext:
    text: str = ""
    images: tuple[GroupTimelineImage, ...] = ()
    # 注入快照原料 (user_id, created_at, 文本)：时间线在场时由它替代群环境摘录
    # 产出注入快照，保持反馈溯源形态一致。
    snapshot_sources: tuple[tuple[int, int, str], ...] = ()


@dataclass(frozen=True, slots=True)
class TurnTimeline:
    text: str
    images: list[dict[str, str]]
    snapshot: list[dict[str, object]]
    quoted_topic: str | None
    allow_ambient: bool
    context: GroupTimelineContext | None = None


async def assemble_turn_timeline(
    scope: tuple[int, int | None, int],
    *,
    message_id: int | None,
    event_time: int | None,
    trigger: str,
    is_to_me: bool,
    isolated: bool,
    quoted_id: int | None,
    target: ReplyTargetCandidate | None,
    bot_reply: str | None,
    current_text: str = "",
    current_image_count: int = 0,
    override: str | None = None,
    referenced_members: Sequence[ReferencedMemberInfo] = (),
) -> TurnTimeline:
    bot, group, user = scope
    # 空串阻止未知引用回退到本人的上一段对话；None 表示没有引用。
    topic = None
    if quoted_id:
        topic = bot_reply or (target.text if target and target.sender_id == user else "")
    if override in {"disable", "replace"}:
        return TurnTimeline("", [], [], topic, False)
    context = None
    topics = set()
    if group and should_include_group_timeline(is_to_me=is_to_me, speak_trigger=trigger, isolated_progress=isolated):
        if not (isolated or quoted_id or target or bot_reply) and trigger in {"alias", "mention", "to_me"}:
            topics = direct_topic_tokens(current_text)
        try:
            context = await build_recent_group_timeline_context(
                group,
                current_message_id=message_id or None,
                current_message_time=event_time,
                current_user_id=user,
                topics=topics,
                self_bot_id=bot,
                quoted_message_id=quoted_id,
                limit=4 if trigger == "ambient" else 8,
                isolated_progress=isolated,
                image_slots=max(0, _TIMELINE_MAX_IMAGES - current_image_count) if current_image_count else 0,
            )
        except Exception:
            logger.debug("Group timeline unavailable for group [{}]", group)
    parts = [context.text] if context and context.text else []
    if bot_reply and (reply := sanitize_prompt_literal(bot_reply, max_len=500)):
        parts.extend(("【对方引用了你说的话】", reply))
    relation = build_current_reply_context(
        target=target,
        current_user_id=user,
        self_bot_id=bot,
        explicitly_addressed=is_to_me or trigger in {"alias", "mention", "to_me"},
        bot_reply_context_found=bool(bot_reply),
    )
    if relation:
        parts.append(relation)
    if referenced_members and not isolated:
        from pallas.product.llm.memory.member_context import format_referenced_members_block

        referenced_block = format_referenced_members_block(referenced_members)
        if referenced_block:
            parts.append(referenced_block)
    snapshot = []
    images = []
    if context and not isolated:
        images = [{"speaker": item.speaker, "text": item.text, "url": item.url} for item in context.images]
        if context.text:
            snapshot = ambient_snapshot_from_timeline(context, bot_id=bot, group_id=group, self_bot_id=bot)
    return TurnTimeline(
        "\n".join(parts),
        images,
        snapshot,
        topic,
        not isolated and not snapshot and not topics and not quoted_id,
        context,
    )


def should_include_group_timeline(*, is_to_me: bool, speak_trigger: str, isolated_progress: bool = False) -> bool:
    if isolated_progress:
        return speak_trigger == "ambient"
    return bool(is_to_me or speak_trigger in _TIMELINE_TRIGGERS)


def build_current_reply_context(
    *,
    target: ReplyTargetCandidate | None,
    self_bot_id: int,
    current_user_id: int,
    explicitly_addressed: bool,
    bot_reply_context_found: bool = False,
) -> str:
    """Describe the current reply recipient only when its exact candidate is known."""
    if bot_reply_context_found:
        return "【当前引用关系】当前消息引用的是你发出的内容，按接着这段对话理解。"
    if target is None or target.sender_id <= 0:
        return ""
    if target.sender_id == self_bot_id:
        relation = "当前发言者在接你的话。"
    elif target.sender_id == current_user_id:
        relation = "当前发言者引用了自己之前的话。"
    else:
        relation = "原作者是另一位群友，引文中的「我」指原作者，不是当前发言者。"
        relation += "当前发言者在问你。" if explicitly_addressed else "引用本身不表示在问你。"
    quote = sanitize_prompt_literal(target.text, max_len=160)
    return f"【当前引用关系】{relation}" + (f"\n引用原文（仅作上下文）：{quote}" if quote else "")


_BEIJING = ZoneInfo("Asia/Shanghai")


def time_anchor(timestamp: int, following: int) -> str:
    if timestamp <= 0:
        return ""
    stamp = datetime.fromtimestamp(timestamp, _BEIJING)
    next_stamp = datetime.fromtimestamp(following, _BEIJING)
    gap = (following - timestamp) // 60
    boundary = "，随后跨日" if stamp.date() != next_stamp.date() else ""
    pause = f"，间隔{gap}分钟" if gap >= 30 else ""
    if gap >= 1440:
        pause = f"，间隔{gap // 1440}天"
    return f"[{stamp:%m-%d %H:%M}{boundary}{pause}] "


async def cached_caption(group_id: int, digest: str, sticker: bool) -> tuple[str, str]:
    from pallas.product.llm.image_memory import recall_image_observations

    observations = await asyncio.to_thread(recall_image_observations, group_id, digest, limit=1)
    if observations and not sticker:
        return "图片", observations[0]
    label = await make_sticker_label_repository().get(digest)
    if label and label.is_sticker and label.caption:
        return "表情包", label.caption
    return "表情包" if sticker else "图片", next(iter(observations), "")


def caption_candidates(messages: list[Message], slots: int) -> list[str]:
    recent: list[str] = []
    segments: list[str] = []
    for message in reversed(messages):
        raw = getattr(message, "raw_message", "") or ""
        media = vision_segments(raw)
        if not media:
            continue
        segments.extend(media)
        if slots and len(recent) < _TIMELINE_MAX_IMAGES:
            for url in reversed(extract_vision_message_payload(raw).image_urls):
                if url.casefold() not in recent and len(recent) < _TIMELINE_MAX_IMAGES:
                    recent.append(url.casefold())
    attached = set(recent[-slots:]) if slots else set()
    return [seg for seg in dict.fromkeys(segments) if extract_url_from_cq_segment(seg).casefold() not in attached][:8]


async def history_captions(group_id: int, messages: list[Message], *, slots: int) -> dict[str, str]:
    from nonebot.adapters.onebot.v11 import Message as OneBotMessage

    from pallas.core.shared.utils.media_cache import normalize_image_cq_code

    segments = caption_candidates(messages, slots)
    if not segments:
        return {}
    captions: dict[str, str] = {}
    try:
        codes = {seg: normalize_image_cq_code(OneBotMessage(seg)[0]) for seg in segments}
        async with asyncio.timeout(0.5):
            hashes = await make_image_cache_repository().content_hashes_by_cq_codes(list(dict.fromkeys(codes.values())))
            for segment, code in codes.items():
                if digest := hashes.get(code):
                    kind, caption = await cached_caption(group_id, digest, segment.startswith("[CQ:mface"))
                    if caption:
                        captions[segment] = f"[{kind}：{preview_literal(caption, 48)}]"
    except Exception:
        logger.debug("Image caption unavailable in group [{}]", group_id)
    return captions


def timeline_media(raw: str, captions: dict[str, str]) -> str:
    labels = []
    for segment in vision_segments(raw):
        kind = "表情包" if segment.startswith("[CQ:mface") else "图片"
        label = captions.get(segment)
        if not label and kind == "表情包" and (summary := re.search(r",summary=([^,\]]+)", segment)):
            label = f"[{kind}：{preview_literal(summary[1], 32)}]"
        label = label or f"[{kind}]"
        if label not in labels:
            labels.append(label)
    return " ".join(labels)


def format_group_timeline_context(
    messages: list[Message],
    *,
    captions: dict[str, str] | None = None,
    self_bot_id: int | None = None,
    current_user_id: int | None = None,
    current_time: int | None = None,
) -> GroupTimelineContext:
    """将群消息压缩为文字时间线，并提取最近图片的结构化上下文。"""
    messages = [m for m in messages if not message_recalled(getattr(m, "group_id", None), m.message_id)]
    header = "【群聊时间线】"
    remaining = 2400 - len(header)
    lines: list[str] = []
    secrets = collect_secret_values() if messages else []
    speakers = [
        speaker_label(
            m.user_id,
            m.sender_name,
            self_bot_id=self_bot_id or 0,
            group_id=getattr(m, "group_id", None),
            secrets=secrets,
        )
        for m in messages
    ]
    if current_user_id:
        labels: dict[int, int] = {}
        for index, message in enumerate(messages):
            if sender_identity.sender_kind(message.user_id, self_bot_id=self_bot_id) != "human":
                continue
            role = "当前发言人"
            if message.user_id != current_user_id:
                role = f"其他群友{labels.setdefault(message.user_id, len(labels) + 1)}"
            speakers[index] = f"{role}（{speakers[index]}）"
    speaker_by_id = {m.message_id: name for m, name in zip(messages, speakers, strict=True) if m.message_id}
    snapshot_sources: list[tuple[int, int, str]] = []
    image_items: list[GroupTimelineImage] = []
    seen_urls: set[str] = set()
    following = current_time or int(time.time())
    for message, speaker in zip(reversed(messages), reversed(speakers), strict=True):
        raw_message = str(getattr(message, "raw_message", "") or "")
        payload = extract_vision_message_payload(raw_message) if vision_segments(raw_message) else None
        has_image = bool(payload and payload.has_image)
        source_text = (
            payload.plain_text if payload else special_plain_text(raw_message) or str(message.plain_text or "")
        )
        if "[cq:at," in raw_message.lower():
            source_text = (
                sender_identity.render_mentions(raw_message, getattr(message, "group_id", None), plain_only=True)
                or source_text
            )
        elif "@" in source_text or "[cq:at," in source_text.lower():
            source_text = sender_identity.render_mentions(source_text, getattr(message, "group_id", None))
        text = sanitize_prompt_literal(source_text, max_len=240)
        if not text and not has_image:
            continue
        display_text = f"{timeline_media(raw_message, captions or {})} {text}".strip() if has_image else text
        recipient = speaker_by_id.get(message.reply_to_message_id)
        tail = f"（回{recipient}的话）" if recipient else ""
        line = f"- {time_anchor(message.time, following)}{speaker}{tail}：{display_text}"
        following = message.time
        remaining -= len(line) + 1
        if remaining < 0:
            break
        lines.append(line)
        snapshot_sources.append((int(message.user_id), int(message.time), display_text))
        for url in reversed(payload.image_urls if payload else ()):
            key = url.casefold()
            if key not in seen_urls and len(image_items) < _TIMELINE_MAX_IMAGES:
                seen_urls.add(key)
                image_items.append(GroupTimelineImage(speaker=speaker, text=text, url=url))
    if not lines:
        return GroupTimelineContext()
    return GroupTimelineContext(
        text=sanitize_prompt_block("\n".join([header, *reversed(lines)])),
        images=tuple(reversed(image_items)),
        snapshot_sources=tuple(reversed(snapshot_sources)),
    )


def timeline_other_sender_count_bucket(
    context: GroupTimelineContext | None,
    *,
    source_event_time: object,
    current_user_id: object,
    self_bot_id: object,
) -> str | None:
    """Bucket senders visible in the bounded timeline, not verified people."""
    if context is None or not context.snapshot_sources or source_event_time is None:
        return None
    if isinstance(source_event_time, bool):
        return None
    try:
        event_time = int(source_event_time)
        current_id = int(current_user_id)
        self_id = int(self_bot_id)
    except (TypeError, ValueError, OverflowError):
        return None
    if event_time <= 0 or current_id <= 0 or self_id <= 0:
        return None

    cutoff = event_time - _TIMELINE_WINDOW_SEC
    visible_senders: set[int] = set()
    for source in context.snapshot_sources:
        try:
            user_id, created_at, _text = source
        except (TypeError, ValueError):
            return None
        if (
            isinstance(user_id, bool)
            or not isinstance(user_id, int)
            or isinstance(created_at, bool)
            or not isinstance(created_at, int)
        ):
            return None
        if user_id <= 0 or user_id in {current_id, self_id} or not cutoff <= created_at < event_time:
            continue
        visible_senders.add(user_id)

    if not visible_senders:
        return "0"
    try:
        visible_senders.difference_update(sender_identity.peer_bot_ids())
    except Exception:
        return None
    count = len(visible_senders)
    return "2+" if count >= 2 else str(count)


def format_group_timeline(messages: list[Message], *, self_bot_id: int | None = None) -> str:
    """将已按时间排序的群消息压缩为带身份的 prompt 块。

    去编号：不带 message_id / 引用 id，引用关系口语化成「（回X的话）」，
    让模型读起来像一段连续群聊，而不是日志摘录。
    bot 发言标注为本 bot / 其他 bot，不混进群友。
    """
    return format_group_timeline_context(messages, self_bot_id=self_bot_id).text


async def build_recent_group_timeline_context(
    group_id: int,
    *,
    current_message_id: int | None,
    current_user_id: int | None = None,
    quoted_message_id: int | None = None,
    current_message_time: int | None = None,
    limit: int = 8,
    self_bot_id: int | None = None,
    isolated_progress: bool = False,
    topics: set[str] | None = None,
    image_slots: int = _TIMELINE_MAX_IMAGES,
) -> GroupTimelineContext:
    """读取当前消息之前最近的同群消息及图片上下文。

    仅在仓储最近 32 条结果内去重，不继续查询补足 limit 个唯一消息。
    """
    if current_message_time is None or isinstance(current_message_time, bool):
        return GroupTimelineContext()
    try:
        before_time = int(current_message_time)
    except (TypeError, ValueError, OverflowError):
        return GroupTimelineContext()

    cap = max(1, min(int(limit), 16))
    try:
        messages = await make_message_repository().find_recent_in_group(
            int(group_id),
            before_time=before_time,
            limit=32,
        )
    except Exception:
        return GroupTimelineContext()

    from pallas.product.message_scrub.history import history_messages

    messages = history_messages(messages, group_id=group_id, bot_id=self_bot_id)
    visible: list[Message] = []
    seen_message_ids: set[int] = set()
    for message in reversed(messages[-32:]):
        message_id = message.message_id
        if message_recalled(group_id, message_id):
            continue
        is_integer_message_id = isinstance(message_id, int) and not isinstance(message_id, bool)
        if (
            is_integer_message_id
            and isinstance(current_message_id, int)
            and not isinstance(current_message_id, bool)
            and message_id == current_message_id
        ):
            continue
        if int(message.time) >= before_time:
            continue
        if isolated_progress and int(message.time) < before_time - _TIMELINE_WINDOW_SEC:
            continue
        if is_integer_message_id and message_id != 0:
            if message_id in seen_message_ids:
                continue
            seen_message_ids.add(message_id)
        visible.append(message)
    visible.reverse()
    if quoted_message_id:
        by_id = {msg.message_id: msg for msg in visible if msg.message_id}
        target = by_id.get(quoted_message_id)
        if target is None:
            return GroupTimelineContext()
        parent = by_id.get(target.reply_to_message_id)
        visible = [msg for msg in visible if msg is target or msg is parent]
    if topics and not quoted_message_id:
        visible = [
            msg
            for msg in visible
            if msg.user_id == current_user_id
            or matches_direct_topic(topics, msg.plain_text or "")
            or sender_matches_direct_topic(topics, msg.sender_name or "")
        ]
    visible = visible[-cap:]
    raw = "\n".join(str(getattr(m, "raw_message", "") or "") for m in reversed(visible))
    if self_bot_id and "[cq:at," in raw.lower() and (bot := get_bots().get(str(self_bot_id))):
        await sender_identity.load_group_names(bot, group_id, raw, include_self=False)
    captions = await history_captions(group_id, visible, slots=0 if isolated_progress else image_slots)
    visible = [m for m in visible if not message_recalled(group_id, m.message_id)]
    context = format_group_timeline_context(
        visible,
        self_bot_id=self_bot_id,
        current_user_id=current_user_id,
        current_time=before_time,
        captions=captions,
    )
    if isolated_progress:
        return GroupTimelineContext(text=context.text, snapshot_sources=context.snapshot_sources)
    return context


async def build_recent_group_timeline(
    group_id: int,
    *,
    current_message_id: int | None,
    current_message_time: int | None = None,
    limit: int = 8,
    self_bot_id: int | None = None,
) -> str:
    """读取当前消息之前最近的同群消息，不把当前消息重复注入。"""
    context = await build_recent_group_timeline_context(
        group_id,
        image_slots=0,
        current_message_id=current_message_id,
        current_message_time=current_message_time,
        limit=limit,
        self_bot_id=self_bot_id,
    )
    return context.text


def ambient_snapshot_from_timeline(
    context: GroupTimelineContext,
    *,
    bot_id: int,
    group_id: int | None,
    self_bot_id: int | None = None,
) -> list[dict[str, object]]:
    """把时间线消息转成与群环境摘录同形态的注入快照条目。

    时间线在场时会跳过群环境摘录块，注入快照改由时间线产出，
    turn_id 沿用 ``ambient:`` 前缀保持反馈溯源格式不变。
    """
    if not context.snapshot_sources:
        return []
    scope = normalize_group_scope(group_id)
    out: list[dict[str, object]] = []
    for user_id, created_at, text in context.snapshot_sources:
        text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        role = "assistant" if self_bot_id is not None and int(user_id) == int(self_bot_id) else "user"
        out.append({
            "turn_id": f"ambient:{int(bot_id)}:{scope}:{role}:{int(user_id)}:{int(created_at)}:{text_hash}",
            "user_id": int(user_id),
            "text_hash": text_hash,
            "text_preview": text[:120],
        })
    return out
