"""LLM 回调投递：文本处理、群消息、会话、feedback 与行为记录。"""

from __future__ import annotations

import asyncio
import inspect
import math
import random
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass
from io import BytesIO
from typing import TYPE_CHECKING, Any

from nonebot import logger

from pallas.api.logging import format_plugin_event
from pallas.core.foundation.logging import log_rate_limited
from pallas.core.foundation.logging.bridge import format_business_event
from pallas.core.platform.ai_callback.handlers import (
    should_append_llm_session,
    should_suppress_llm_duplicate_reply,
)
from pallas.core.platform.ai_callback.task_types import LEGACY_LLM_CHAT_TASK_TYPES, LLM_CHAT_TASK_TYPE
from pallas.product.llm.behavior import BehaviorAction, BehaviorRun, BehaviorScene
from pallas.product.llm.behavior_store import append_behavior_run
from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.kernel.memory_governance import can_write_runtime_state_summary
from pallas.product.llm.reply_effect import has_rejection_tone
from pallas.product.llm.session_store import append_llm_message, compact_user_llm_history_with_summary
from pallas.product.llm.task_metrics import record_bot_llm_route, record_bot_llm_task
from pallas.product.llm.turn_body import observe_turn_body
from pallas.product.llm.turn_telemetry import record_turn_event

STICKER_IMAGE_MAX_SIDE = 320
_STICKER_JPEG_QUALITY = 90

_STICKER_MARKER_RE = re.compile(r"\[表情[：:]\s*([^\]\n]{1,24})\]\s*$")


@dataclass(frozen=True, slots=True, eq=False)
class DeliveryOutcome:
    reply_text: str
    text_delivered: bool
    delivered: bool
    status: str
    sent_bubble_count: int
    total_bubble_count: int

    def __iter__(self):
        """兼容旧的三元组调用方，内部新代码使用具名字段。"""
        yield self.reply_text
        yield self.text_delivered
        yield self.delivered

    def __getitem__(self, index: int):
        return (self.reply_text, self.text_delivered, self.delivered)[index]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, tuple):
            return tuple(self) == other
        if not isinstance(other, DeliveryOutcome):
            return NotImplemented
        return (
            self.reply_text,
            self.text_delivered,
            self.delivered,
            self.status,
            self.sent_bubble_count,
            self.total_bubble_count,
        ) == (
            other.reply_text,
            other.text_delivered,
            other.delivered,
            other.status,
            other.sent_bubble_count,
            other.total_bubble_count,
        )


def extract_sticker_marker(text: str) -> tuple[str, str]:
    """若文本末尾是 [表情：XX] 标记，返回 (去掉标记的正文, 表情词)；否则返回 (原文本, '')。"""
    plain = str(text or "").strip()
    if not plain:
        return plain, ""
    match = _STICKER_MARKER_RE.search(plain)
    if match is None:
        return plain, ""
    intent = match.group(1).strip()
    body = (plain[: match.start()] + plain[match.end() :]).strip(" \t\n")
    return body, intent


def marker_to_sticker_tokens(intent: str) -> str:
    """把 [表情：得意] 里的词映射成表情挑选器识别的 emotion:/action:/tone: 意图串。"""
    from pallas.product.llm.sticker_labels import (
        ACTION_VOCABULARY,
        EMOTION_VOCABULARY,
        TONE_VOCABULARY,
    )

    parts: list[str] = []
    for key, vocabulary in (
        ("emotion", EMOTION_VOCABULARY),
        ("action", ACTION_VOCABULARY),
        ("tone", TONE_VOCABULARY),
    ):
        parts.extend(f"{key}:{word}" for word in vocabulary if word in intent)
    return " ".join(parts) or f"usage:{intent[:160]}"


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def bubble_delay_seconds(previous_segment: str, *, rng: random.Random | None = None) -> float:
    """Simulate a human pause between chat bubbles: short lines fire fast, long lines linger.

    Base grows with segment length (short ~0.8s, long ~2.7s), then a ±jitter is
    applied, clamped to [0.5, 3.5] seconds so bursts never feel robotic or too slow.
    The base/per-char/jitter values come from LLM config (see llama bubble-delay
    settings); defaults match the long-standing hardcoded rhythm.
    """
    cfg = get_llm_config()
    base_per_char = float(getattr(cfg, "llm_bubble_delay_per_char", 0.04))
    jitter_margin = float(getattr(cfg, "llm_bubble_delay_jitter", 0.35))
    base = float(getattr(cfg, "llm_bubble_delay_base_sec", 0.8))
    length = min(len(str(previous_segment or "").strip()), 48)
    base = base + length * base_per_char
    jitter = (rng or random).uniform(1.0 - jitter_margin, 1.0 + jitter_margin)
    return round(max(0.5, min(3.5, base * jitter)), 2)


async def sleep_between_bubbles(
    delay: float,
    sleeper: Callable[[float], Awaitable[None] | None],
) -> None:
    result = sleeper(delay)
    if inspect.isawaitable(result):
        await result


def prepare_sticker_image(image_bytes: bytes, *, max_side: int = STICKER_IMAGE_MAX_SIDE) -> bytes:
    """等比缩小表情图片，保留小图和无法处理的原始内容。"""
    from PIL import Image, ImageSequence, UnidentifiedImageError

    try:
        with Image.open(BytesIO(image_bytes)) as image:
            width, height = image.size
            if not width or not height or max(width, height) <= max_side:
                return image_bytes
            scale = max_side / max(width, height)
            size = (max(1, round(width * scale)), max(1, round(height * scale)))
            if image.format == "GIF" and image.n_frames > 1:
                frames = [
                    frame.convert("RGBA").resize(size, Image.Resampling.LANCZOS)
                    for frame in ImageSequence.Iterator(image)
                ]
                durations = [frame.info.get("duration", 0) for frame in ImageSequence.Iterator(image)]
                output = BytesIO()
                frames[0].save(
                    output,
                    format="GIF",
                    save_all=True,
                    append_images=frames[1:],
                    duration=durations,
                    loop=image.info.get("loop", 0),
                    disposal=2,
                )
                return output.getvalue()
            output = BytesIO()
            resized = image.resize(size, Image.Resampling.LANCZOS)
            if image.format == "JPEG":
                if resized.mode == "RGBA":
                    resized = resized.convert("RGB")
                resized.save(
                    output,
                    format="JPEG",
                    quality=_STICKER_JPEG_QUALITY,
                    subsampling=0,
                    optimize=True,
                )
            elif image.format == "PNG":
                resized.save(output, format="PNG", optimize=True)
            else:
                resized.save(output, format=image.format)
            return output.getvalue()
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError):
        # 群图片不可信：解码炸弹等异常按无法处理降级，避免打断消息处理
        return image_bytes


async def send_repeater_emotion_image(
    bot: Any,
    group_id: int,
    bot_id: int,
    user_id: int,
    user_text: str,
    *,
    cooldown_sec: int | None = None,
    llm_origin: bool = False,
) -> bool:
    """从 Repeater 命中中取一张图片，作为 LLM 回复的第二气泡。"""
    from pallas.product.llm.sticker_followup import llm_sticker_followup_gate_reason

    if llm_origin and await llm_sticker_followup_gate_reason(bot_id, group_id):
        return False

    from nonebot.adapters.onebot.v11 import Message, MessageSegment

    from packages.repeater.model import Chat, ChatData
    from pallas.core.shared.utils.media_cache import get_image

    chat = Chat(
        ChatData(
            group_id=int(group_id),
            user_id=int(user_id),
            raw_message=str(user_text or ""),
            plain_text=str(user_text or ""),
            time=int(time.time()),
            bot_id=int(bot_id),
        )
    )
    # 表情跟随新建的 ChatData 尚无分词结果，预先填充同一实例的 cached_property。
    await asyncio.to_thread(getattr, chat.chat_data, "keywords")
    bundle = await chat.find_reply_bundle()
    if bundle is None:
        return False
    candidates: list[tuple[str, bytes]] = []
    for item in [*bundle.answer_list, *list(getattr(bundle, "message_pool", []) or [])]:
        if "[CQ:image," not in item or any(key == item for key, _data in candidates):
            continue
        for segment in Message(item):
            if segment.type == "image":
                cached = await get_image(str(segment))
                if cached:
                    candidates.append((item, cached))
                break
    if not candidates:
        return False
    from pallas.product.llm.sticker_followup import (
        note_repeater_image_sent,
        recent_repeater_image_hashes,
        should_send_repeater_image,
    )
    from pallas.product.llm.sticker_labels import content_hash_for_bytes
    from pallas.product.llm.sticker_selector import select_sticker_candidate, should_refine_with_vision

    ranked, labels = await rank_cached_sticker_candidates(
        user_text,
        candidates,
        recent_hashes=recent_repeater_image_hashes(int(group_id)),
    )
    if not ranked:
        return False
    selected = select_sticker_candidate(user_text, ranked)
    if selected is None:
        return False
    raw_image = selected.candidate.cq_code
    if llm_origin and await llm_sticker_followup_gate_reason(bot_id, group_id):
        return False

    cfg = get_llm_config()
    if bool(getattr(cfg, "llm_sticker_vision_enabled", False)) and should_refine_with_vision(ranked, labels):
        from pallas.product.llm.sticker_vision import allow_sticker_vision_enqueue, enqueue_sticker_vision_job

        timeout_sec = float(getattr(cfg, "llm_sticker_vision_timeout_sec", 15.0) or 15.0)
        if allow_sticker_vision_enqueue(int(getattr(cfg, "llm_sticker_vision_max_per_hour", 12) or 0)):
            candidate_by_code = dict(candidates)
            vision_candidates = [
                (item.candidate.cq_code, candidate_by_code[item.candidate.cq_code])
                for item in ranked[: int(getattr(cfg, "llm_sticker_vision_candidate_count", 4) or 4)]
            ]
            job_key = f"{int(bot_id)}:{int(group_id)}:{int(time.time() * 1000)}:{hash(raw_image)}"
            try:
                await enqueue_sticker_vision_job(
                    vision_candidates,
                    user_text=user_text,
                    timeout_sec=timeout_sec,
                    idempotency_key=f"sticker_vision.select:{job_key}",
                    bot_id=int(bot_id),
                    group_id=int(group_id),
                    fallback_cq_code=raw_image,
                    llm_origin=llm_origin,
                    cooldown_sec=int(
                        cooldown_sec if cooldown_sec is not None else getattr(cfg, "llm_chat_sticker_cooldown_sec", 90)
                    ),
                )
            except Exception as exc:
                logger.debug(format_business_event("视觉表情跟随", "已跳过", group=group_id, error=type(exc).__name__))
            else:
                return True
    configured_cooldown = getattr(cfg, "llm_chat_sticker_cooldown_sec", 90)
    resolved_cooldown = cooldown_sec if cooldown_sec is not None else configured_cooldown
    if not should_send_repeater_image(int(group_id), raw_image, cooldown_sec=int(resolved_cooldown)):
        return False
    message = Message()
    for segment in Message(raw_image):
        if segment.type != "image":
            message += segment
            continue
        cached = await get_image(str(segment))
        if not cached:
            return False
        message += MessageSegment.image(file=cached)
    if llm_origin and await llm_sticker_followup_gate_reason(bot_id, group_id):
        return False
    try:
        await bot.call_api("send_group_msg", message=message, group_id=int(group_id))
    except Exception as e:
        logger.debug(format_business_event("表情跟随投递", "已跳过", group=group_id, error=type(e).__name__))
        return False
    note_repeater_image_sent(int(group_id), raw_image, content_hash=content_hash_for_bytes(cached))
    return True


def _consume_sticker_label_enqueue_result(task: asyncio.Task[bool]) -> None:
    try:
        task.result()
    except Exception as exc:
        logger.debug("sticker label enqueue skipped: {}", exc)


async def rank_cached_sticker_candidates(
    intent: str,
    candidates: list[tuple[str, bytes]],
    *,
    recent_hashes: tuple[str, ...] = (),
    source: object | None = None,
):
    """读取已有标签并懒入队缺失标签，不等待视觉标注任务。"""
    from pallas.product.llm.sticker_label_jobs import (
        StickerLabelSource,
        enqueue_sticker_label_candidate,
        sticker_label_repository,
    )
    from pallas.product.llm.sticker_labels import content_hash_for_bytes
    from pallas.product.llm.sticker_selector import StickerCandidate, rank_sticker_candidates

    resolved_source = source if isinstance(source, StickerLabelSource) else StickerLabelSource.FOLLOWUP_CANDIDATE
    candidate_by_hash: dict[str, tuple[str, bytes]] = {}
    for cq_code, image in candidates:
        candidate_by_hash.setdefault(content_hash_for_bytes(image), (cq_code, image))
    labels = {}
    repository = sticker_label_repository()
    for content_hash, (cq_code, image) in candidate_by_hash.items():
        try:
            label = await repository.get(content_hash)
        except Exception as exc:
            logger.debug("sticker label lookup skipped: {}", exc)
            label = None
        if label is None:
            followup_task = asyncio.create_task(
                enqueue_sticker_label_candidate(cache_key=cq_code, content=image, source=resolved_source),
                name=f"sticker_label_followup:{content_hash[:12]}",
            )
            followup_task.add_done_callback(_consume_sticker_label_enqueue_result)
        else:
            labels[content_hash] = label
    query_embedding: list[float] | None = None
    embedding_model = ""
    if any(label.embedding for label in labels.values()):
        try:
            from pallas.product.llm.knowledge.embedding_client import (
                EMBEDDING_QUERY_TIMEOUT_SEC,
                fetch_embeddings_sync,
                resolved_embedding_model_name,
            )
            from pallas.product.llm.knowledge.vector_backend import vector_retrieve_mode
            from pallas.product.llm.sticker_selector import sticker_intent_embedding_text

            cfg = get_llm_config()
            if vector_retrieve_mode(cfg) != "keyword":
                text = sticker_intent_embedding_text(intent)
                if text:
                    vectors = await asyncio.to_thread(
                        fetch_embeddings_sync,
                        [text],
                        cfg=cfg,
                        timeout_sec=EMBEDDING_QUERY_TIMEOUT_SEC,
                        fallback_stub=False,
                    )
                    if vectors and len(vectors) == 1:
                        query_embedding = [float(value) for value in vectors[0]]
                        embedding_model = resolved_embedding_model_name(cfg)
        except Exception as exc:
            logger.debug("sticker semantic embedding skipped: {}", exc)
    return (
        rank_sticker_candidates(
            intent,
            [StickerCandidate(cq_code, content_hash_for_bytes(image)) for cq_code, image in candidates],
            labels,
            recent_hashes=recent_hashes,
            query_embedding=query_embedding,
            embedding_model=embedding_model,
        ),
        labels,
    )


async def send_cached_sticker_image(bot: Any, group_id: int) -> bool:
    """发送一张本地已缓存的图片，用于验证协议发送链路。"""
    from nonebot.adapters.onebot.v11 import MessageSegment

    from pallas.core.shared.utils.media_cache import get_latest_image

    cached = await get_latest_image()
    if not cached:
        return False
    try:
        await bot.call_api(
            "send_group_msg",
            message=MessageSegment.image(file=cached),
            group_id=int(group_id),
        )
    except Exception as e:
        logger.debug(format_business_event("缓存贴纸投递", "已跳过", group=group_id, error=type(e).__name__))
        return False
    return True


_TRACKED_LLM_TASKS = frozenset({LLM_CHAT_TASK_TYPE})

_MENTION_LAST_SENT_AT: dict[int, float] = {}
_QUOTING: set[int] = set()
_MENTIONING: set[int] = set()
_NOTIFICATIONS = {
    "task.wait": "reminder",
    "task.schedule": "reminder",
    "reminder": "reminder",
    "background_result": "background",
    "followup": "followup",
}
_ASK_TO_MENTION = re.compile(
    r"(?:请|麻烦|能不能|可以|帮忙|你|再|帮我|试试|来|\s)*(?:艾特|@|＠)\s*(?:一下)?"
    r"(?P<who>我|被引用的人|被引用的群友|引用消息的发送者)(?:一下|一次|试试|看看|吧|嘛|吗|呗|呀|啊|[？?！!。，\s])*"
)


@dataclass(frozen=True, slots=True)
class ReplyTarget:
    group_id: int
    bot_id: int
    request_id: str
    keys: list[str]


def select_quote(task: dict, group_id: int, cfg: LlmConfig, signals: list[str]) -> int | None:
    from pallas.product.llm.reply_target_candidates import quote_decision

    target = task.get("reply_to_message_id")
    if target is None:
        target = task.get("message_id")
    if target is None:
        return None
    quote = validated_quote_id(task, target)
    if quote is None:
        signals.append("quote_invalid")
        return None
    reason = "quote_pending" if group_id in _QUOTING else quote_decision(task, group_id, quote, cfg)
    signals.append(reason)
    return quote if reason == "quote_selected" else None


def mention_candidate(task: dict, target: ReplyTarget, quote: int | None) -> tuple[str, int | None]:
    from pallas.product.llm.tools.social import resolve_mention_qq

    uid = _parse_nonzero_message_id(task.get("user_id"))
    if kind := task.get("notification_kind"):
        return _NOTIFICATIONS.get(kind, ""), uid
    if task.get("is_to_me") and (request := _ASK_TO_MENTION.fullmatch(str(task.get("user_text") or "").strip())):
        if request["who"] == "我":
            return "sender", uid
        quoted = validated_quote_id(task, task.get("quoted_message_id"))
        return "quoted", _parse_nonzero_message_id(task.get("quoted_sender_id")) if quoted else None
    if target.keys:
        if len(target.keys) != 1:
            return "social", None
        return "social", resolve_mention_qq(target.bot_id, target.group_id, target.request_id, target.keys[0])
    if (
        not quote
        and task.get("has_multi_party_overlap")
        and (
            task.get("reply_delivery_style") == "MENTION"
            or (task.get("is_to_me") and validated_quote_id(task, task.get("message_id")) is None)
        )
    ):
        return "overlap", uid
    return "", None


def select_mention(
    task: dict, target: ReplyTarget, cfg: LlmConfig, signals: list[str], quote: int | None
) -> int | None:
    source, uid = mention_candidate(task, target, quote)
    if not source:
        return None
    group_id = target.group_id
    kind = _NOTIFICATIONS.get(task.get("notification_kind"))
    signals.append(f"mention_{source}")
    if not getattr(cfg, f"llm_{kind or 'reply'}_mention_enabled"):
        signals.append("mention_disabled")
        return None
    if not uid or uid <= 0 or uid == target.bot_id:
        signals.append("mention_invalid")
        return None
    if kind:
        return uid
    last = _MENTION_LAST_SENT_AT.get(group_id, float("-inf"))
    if group_id in _MENTIONING or time.monotonic() - last < cfg.llm_reply_mention_cooldown_sec:
        signals.append("mention_cooldown")
        return None
    return uid


def resolve_llm_reply_delivery(
    task: dict, target: ReplyTarget, cfg: LlmConfig, signals: list[str]
) -> tuple[int | None, int | None]:
    if any(
        key in task and _parse_nonzero_message_id(task[key]) != expected
        for key, expected in (("group_id", target.group_id), ("bot_id", target.bot_id))
    ):
        signals.append("target_scope_mismatch")
        return None, None
    quote = None if task.get("notification_kind") else select_quote(task, target.group_id, cfg, signals)
    return quote, select_mention(task, target, cfg, signals, quote)


async def send_first_bubble(bot, segment: str, task: dict, target: ReplyTarget, cfg: LlmConfig, signals: list[str]):
    from pallas.core.platform.ai_callback.delivery import send_group_message_with_receipt
    from pallas.product.llm.reply_target_candidates import note_quote_emitted

    group_id = target.group_id
    quote, mention = resolve_llm_reply_delivery(task, target, cfg, signals)
    ordinary_mention = mention is not None and not task.get("notification_kind")
    if quote:
        _QUOTING.add(group_id)
    if ordinary_mention:
        _MENTIONING.add(group_id)
    if quote:
        signals.append("reply_at" if mention else "reply")
    else:
        signals.append("at" if mention else "plain")
    try:
        receipt = await send_group_message_with_receipt(
            bot, group_id, segment, reply_to_message_id=quote, at_user_id=mention
        )
        if receipt.delivered:
            if quote:
                note_quote_emitted(group_id)
            if ordinary_mention:
                note_llm_reply_mention_sent(group_id)
        signals.append("first_sent" if receipt.delivered else "first_failed")
        return receipt
    finally:
        if quote:
            _QUOTING.discard(group_id)
        if ordinary_mention:
            _MENTIONING.discard(group_id)


def validated_quote_id(task: dict, target: object) -> int | None:
    selected = _parse_nonzero_message_id(target)
    if selected is None:
        return None
    for key in ("reply_candidate_ids", "reply_anchor_ids"):
        if key == "reply_anchor_ids" and key not in task:
            continue
        if not any(_parse_nonzero_message_id(value) == selected for value in task.get(key) or ()):
            return None
    return selected


def _parse_nonzero_message_id(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        message_id = value
    elif isinstance(value, str) and (value.isdigit() or (value.startswith("-") and value[1:].isdigit())):
        try:
            message_id = int(value)
        except (ValueError, OverflowError):
            return None
    else:
        return None
    return message_id or None


def claim_ordinary_reply(task: dict, group_id: int, bot_id: int) -> bool:
    from pallas.core.platform.ingress.reply_coordination import claim_reply

    if task.get("is_to_me") or task.get("speak_trigger") not in {"ambient", "followup", "vision", "mention"}:
        return True
    return claim_reply(group_id, _parse_nonzero_message_id(task.get("message_id")), bot_id, "agent")


def note_llm_reply_mention_sent(group_id: object, *, now: float | None = None) -> None:
    if str(group_id or "").isdigit():
        _MENTION_LAST_SENT_AT[int(group_id)] = time.monotonic() if now is None else now


def record_llm_reply_snapshot(
    task_id: str,
    task: dict,
    reply_text: str,
    *,
    bot_message_id: int | None = None,
    semantic_source_bound: bool = False,
) -> None:
    from pallas.product.llm.reply_snapshot import append_reply_snapshot, build_reply_snapshot

    task_type = str(task.get("task_type") or "").strip()
    group_id = int(task.get("group_id") or 0)
    text = str(reply_text or "").strip()
    message_id = int(bot_message_id or 0)
    if task_type != LLM_CHAT_TASK_TYPE or group_id <= 0 or message_id <= 0 or not text:
        return
    direct_candidate = str(task.get("semantic_style_direct_candidate") or "").strip()
    semantic_source_example_id = ""
    if semantic_source_bound and direct_candidate and text == direct_candidate:
        semantic_source_example_id = str(task.get("semantic_style_source_example_id") or "").strip()
    try:
        append_reply_snapshot(
            build_reply_snapshot(
                entry_id=task_id,
                request_id=task_id,
                bot_id=int(task.get("bot_id") or 0),
                group_id=group_id,
                user_id=int(task.get("user_id") or 0),
                reply_text=text,
                bot_message_id=message_id,
                semantic_source_example_id=semantic_source_example_id,
                semantic_scene="group_chat" if semantic_source_example_id else "",
                injection_snapshot=task.get("injection_snapshot"),
            )
        )
    except Exception as e:
        logger.warning("AI callback record llm reply snapshot failed for task [{}], error [{}]", task_id, e)


def semantic_source_matches_delivery(
    task: dict,
    *,
    reply_segments: list[str],
    bot_message_id: int | None,
    text_delivered: bool,
) -> bool:
    candidate = str(task.get("semantic_style_direct_candidate") or "").strip()
    return bool(
        task.get("delivery_source") == "semantic_direct"
        and candidate
        and len(reply_segments) == 1
        and bot_message_id
        and text_delivered
        and str(reply_segments[0]).strip() == candidate
    )


def delivery_feedback_task(task: dict, *, semantic_source_bound: bool) -> dict:
    """直出绕过模型，不能把准备好的提示词算作本次反馈来源。"""
    if task.get("delivery_source") not in {"protocol_direct", "semantic_direct"}:
        return task
    source = task.get("semantic_style_source_example_id") if semantic_source_bound else None
    return {
        **task,
        "semantic_source_ids": [source] if source else [],
        "semantic_injection_types": [],
        "injection_snapshot": None,
        "behavior_pattern_ids": [],
        "behavior_actions": [],
        "behavior_hint": "",
    }


def resolve_llm_reply_route(task: dict) -> str:
    """把 llm_chat 任务映射到回复路径桶：@直出 / 别名感知 / 主动发言 / 续聊。"""
    llm_route = str(task.get("llm_route") or "").strip()
    if llm_route and llm_route != "plain_llm_chat":
        return llm_route
    trigger = str(task.get("speak_trigger") or "").strip().lower()
    if trigger in {"alias", "mention"}:
        return "alias"
    if trigger == "ambient":
        return "ambient"
    if trigger == "followup":
        return "followup"
    return "plain_llm_chat"


def track_llm_callback(task: dict, event: str) -> None:
    task_type = str(task.get("task_type") or "").strip()
    if task_type in _TRACKED_LLM_TASKS:
        record_bot_llm_task(task_type, event)
        if event == "callback_ok":
            record_bot_llm_route(task_type, resolve_llm_reply_route(task))


def emit_turn_delivery_telemetry(
    task_id: str,
    task: dict,
    *,
    stage: str,
    decision: str,
    reason: str,
    text: str = "",
    bot_id: object = None,
    group_id: object = None,
    **fields: object,
) -> None:
    turn_id = str(task.get("turn_id") or task_id).strip()
    if not turn_id:
        return
    try:
        record_turn_event(
            turn_id=turn_id,
            stage=stage,
            decision=decision,
            reason=reason,
            text=text,
            message_id=task.get("message_id"),
            request_id=task_id,
            scope={
                "bot": bot_id if bot_id is not None else task.get("bot_id"),
                "group": group_id if group_id is not None else task.get("group_id"),
                "user": task.get("user_id"),
            },
            is_to_me=bool(task.get("is_to_me", False)),
            speak_trigger=str(task.get("speak_trigger") or "") or None,
            **fields,
        )
    except Exception:
        logger.debug("LLM turn delivery telemetry skipped for task [{}]", task_id)


async def deliver_llm_callback_success(
    task_id: str,
    task: dict,
    *,
    bot: Any,
    group_id: Any,
    bot_id: Any,
    bot_id_str: str,
    text: str | None,
    parsed_agent_trace: dict | None,
    history_summary: str | None,
    history_keep_messages: int | None,
    sleeper: Callable[[float], Awaitable[None] | None] | None = None,
) -> DeliveryOutcome:
    """处理 LLM 回调文本并投递到群。"""
    delivery_started_at = time.monotonic()
    delivered = False
    reply_text = str(text or "").strip()
    text_delivered = False
    bot_message_id: int | None = None
    task_type = str(task.get("task_type") or "").strip()
    if parsed_agent_trace is not None and "agent_trace" not in task:
        task = {**task, "agent_trace": parsed_agent_trace}
    if should_suppress_llm_duplicate_reply(task, reply_text):
        fallback = str(task.get("fallback_text") or "").strip()
        reply_text = fallback if fallback and fallback != reply_text else ""
    marker_intent = ""
    from pallas.product.llm.models import StructuredChatReply
    from pallas.product.llm.output_filter import profile_for_task_type, resolve_output_filtered_chat_reply
    from pallas.product.llm.structured_reply import parse_structured_reply

    if reply_text and profile_for_task_type(task_type) is not None:
        reply_text, marker_intent = extract_sticker_marker(reply_text)

    had_reply_before_filter = bool(reply_text)
    direct_candidate = str(task.get("semantic_style_direct_candidate") or "").strip()
    structured_reply = StructuredChatReply.single(reply_text)
    if not (direct_candidate and reply_text == direct_candidate) and profile_for_task_type(task_type) is not None:
        structured_reply = parse_structured_reply(reply_text)
    structured_reply = resolve_output_filtered_chat_reply(task, structured_reply)
    from pallas.product.llm.tools.social import extract_mention_tokens

    reply_segments, mention_keys = extract_mention_tokens(list(structured_reply.reply_segments))
    band = str(task.get("reply_total_length_band") or "").strip()
    if len(reply_segments) == 1 and not (direct_candidate and reply_text == direct_candidate):
        from pallas.product.llm.reply_postprocess import (
            has_cjk_space_separator,
            split_short_reply_segments,
        )

        single_reply = reply_segments[0]
        if band == "short" and "\n" not in single_reply and not has_cjk_space_separator(single_reply):
            # 短档：模型单条短句即单泡，不再为了「短」而随机拆多泡
            reply_segments = [single_reply.strip()]
        elif "\n" in single_reply or has_cjk_space_separator(single_reply):
            reply_segments = split_short_reply_segments(
                single_reply,
                split_by_punctuation=False,
                max_segments=3,
            )
    reply_text = "\n".join(reply_segments)
    if task_type == LLM_CHAT_TASK_TYPE and reply_text:
        from pallas.product.llm.message_guard import strip_leading_self_at_mentions
        from pallas.product.persona.self_identity import DEFAULT_SELF_ALIASES

        raw_aliases = task.get("self_aliases")
        mention_names = (
            [str(item) for item in raw_aliases if str(item).strip()]
            if isinstance(raw_aliases, list) and raw_aliases
            else list(DEFAULT_SELF_ALIASES)
        )
        bot_id_raw = task.get("bot_id")
        bot_self_id = int(bot_id_raw) if bot_id_raw is not None and str(bot_id_raw).isdigit() else None
        first_segment = strip_leading_self_at_mentions(
            reply_segments[0] if reply_segments else "",
            bot_self_id=bot_self_id,
            mention_names=mention_names,
        )
        reply_segments = [first_segment, *reply_segments[1:]] if first_segment else reply_segments[1:]
        reply_text = "\n".join(reply_segments)
    learned_reply_text = "\n".join(reply_segments)
    delivery_segments = list(reply_segments)
    ordinary_cancel_reason = ""
    tool_trace = parsed_agent_trace or task.get("agent_trace")
    ambient_text = (
        task_type == LLM_CHAT_TASK_TYPE
        and task.get("speak_trigger") == "ambient"
        and not task.get("is_to_me")
        and not (isinstance(tool_trace, dict) and tool_trace.get("tool_call_count"))
    )
    if delivery_segments and task_type == LLM_CHAT_TASK_TYPE and not bool(task.get("is_to_me", False)):
        from pallas.product.llm.group_activity import should_abandon_ordinary_reply
        from pallas.product.llm.reply_necessity import ambient_clarification_only

        trigger = str(task.get("speak_trigger") or "")
        ordinary_cancel_reason = should_abandon_ordinary_reply(
            group_id,
            source_message_id=task.get("message_id"),
            trigger=trigger,
        )
        if (
            not ordinary_cancel_reason
            and ambient_text
            and ambient_clarification_only(str(task.get("user_text") or ""), learned_reply_text)
        ):
            ordinary_cancel_reason = "ambient_clarification"
        if ordinary_cancel_reason:
            delivery_segments = []
            reply_text = ""
    if delivery_segments:
        from pallas.product.llm.reply_postprocess import apply_reply_postprocess

        cfg = get_llm_config()
        delivery_segments = [
            processed
            for segment in delivery_segments
            if (
                processed := apply_reply_postprocess(
                    segment,
                    enabled=bool(cfg.llm_reply_postprocess_enabled),
                    typo_enabled=bool(cfg.llm_reply_typo_enabled),
                    typo_rate=float(cfg.llm_reply_typo_rate),
                    trim_terminal_period_enabled=bool(cfg.llm_reply_trim_terminal_period_enabled),
                    trim_terminal_period_rate=float(cfg.llm_reply_trim_terminal_period_rate),
                )
            )
        ]
    if not delivery_segments:
        output_decision = "silent"
        output_action = "silent"
        output_reason = "empty_after_filter" if had_reply_before_filter else "empty_output"
        if structured_reply.model_pass:
            output_reason = "model_pass"
        output_reason = ordinary_cancel_reason or output_reason
        if output_reason == "empty_after_filter":
            record_bot_llm_task(task_type, "output_filter_block")
    else:
        output_decision = "success"
        output_action = "processed"
        output_reason = "accepted"
    emit_turn_delivery_telemetry(
        task_id,
        task,
        stage="output",
        decision=output_decision,
        reason=output_reason,
        text=reply_text,
        bot_id=bot_id,
        group_id=group_id,
        output_filter_action=output_action,
        output_filter_reason=output_reason,
        fallback=False,
        segment_count=len(delivery_segments),
    )
    sticker_intent = str(structured_reply.sticker_intent or "")
    if marker_intent and sticker_intent in ("", "none"):
        sticker_intent = marker_to_sticker_tokens(marker_intent)
    from pallas.product.llm.sticker_pending import pop_pending_sticker

    def _safe_int(value: object) -> int:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return 0

    pending_sticker = pop_pending_sticker(
        task_id,
        bot_id=_safe_int(task.get("bot_id") or bot_id),
        group_id=_safe_int(group_id) or None,
        user_id=_safe_int(task.get("user_id")),
    )
    structured_sticker_requested = bool(
        delivery_segments
        and sticker_intent not in ("", "none")
        and group_id
        and bot is not None
        and bool(getattr(cfg, "llm_chat_sticker_enabled", False))
    )
    sticker_followup_owned = structured_sticker_requested or bool(pending_sticker)
    sent_indexes: list[int] = []
    sent_message_ids: list[object] = []
    first_reply_latency_ms: int | None = None
    send_queue_wait_ms: int | None = None

    def capture_first_send_queue_wait(wait_ms: int) -> None:
        nonlocal send_queue_wait_ms
        send_queue_wait_ms = wait_ms

    gate_skip_reason = ""
    delivery_signals: list[str] = []
    if delivery_segments and group_id and bot is not None:
        logger.info(
            f"Bot [{getattr(bot, 'self_id', bot_id_str or '<missing>')}] delivering a "
            f"[{task_type}] reply with ID [{task_id}] to group [{group_id}], length [{len(learned_reply_text)}]"
        )
        bubble_sleeper = sleeper or asyncio.sleep
        from pallas.product.llm.sticker_followup import suppress_outgoing_sticker_followup

        for index, segment in enumerate(delivery_segments):
            if index:
                await sleep_between_bubbles(bubble_delay_seconds(delivery_segments[index - 1]), bubble_sleeper)
            if task_type in LEGACY_LLM_CHAT_TASK_TYPES:
                from pallas.product.llm.availability import llm_chat_exit_gate_reason

                gate_skip_reason = await llm_chat_exit_gate_reason(bot_id, group_id)
                if gate_skip_reason:
                    break
            from pallas.core.platform.ai_callback.delivery import send_group_message_with_receipt
            from pallas.core.platform.ingress.send_queue import SendExpiredError, capture_send_queue_wait, send_deadline
            from pallas.product.llm.sticker_followup import llm_sticker_followup_origin

            ownership = suppress_outgoing_sticker_followup() if sticker_followup_owned else nullcontext()
            llm_origin = task_type in LEGACY_LLM_CHAT_TASK_TYPES
            origin = llm_sticker_followup_origin() if llm_origin else nullcontext()
            queue_wait_observation = nullcontext()
            deadline = nullcontext()
            if index == 0 and llm_origin:
                if not claim_ordinary_reply(task, _safe_int(group_id), _safe_int(bot_id)):
                    ordinary_cancel_reason = "reply_already_claimed"
                    reply_text = ""
                    break
                queue_wait_observation = capture_send_queue_wait(capture_first_send_queue_wait)
                if ambient_text:
                    deadline = send_deadline(delivery_started_at + 15)
            try:
                with ownership, origin, queue_wait_observation, deadline:
                    if not index and task_type == LLM_CHAT_TASK_TYPE:
                        target = ReplyTarget(
                            int(group_id), _safe_int(bot_id), str(task.get("request_id") or task_id), mention_keys
                        )
                        receipt = await send_first_bubble(bot, segment, task, target, cfg, delivery_signals)
                    else:
                        receipt = await send_group_message_with_receipt(
                            bot, group_id, segment, reply_to_message_id=None, at_user_id=None
                        )
            except SendExpiredError:
                if not ambient_text or index:
                    raise
                ordinary_cancel_reason = "ambient_expired"
                reply_text = ""
                break
            if index == 0:
                bot_message_id = receipt.message_id
                if receipt.delivered:
                    raw_task_started_at = task.get("start_time")
                    try:
                        task_started_at = 0.0 if isinstance(raw_task_started_at, bool) else float(raw_task_started_at)
                    except (TypeError, ValueError, OverflowError):
                        task_started_at = 0.0
                    if math.isfinite(task_started_at) and task_started_at > 0:
                        elapsed = time.time() - task_started_at
                        if math.isfinite(elapsed) and elapsed >= 0:
                            elapsed_ms = elapsed * 1000
                            if math.isfinite(elapsed_ms):
                                first_reply_latency_ms = int(elapsed_ms)
            if receipt.message_id is not None:
                sent_message_ids.append(receipt.message_id)
            ok = receipt.delivered
            if not ok:
                logger.warning(
                    "AI callback bubble delivery stopped for task [{}], sent_indexes [{}], failed at index [{}]",
                    task_id,
                    sent_indexes,
                    index,
                )
                break
            if task_type in LEGACY_LLM_CHAT_TASK_TYPES:
                await observe_turn_body(str(task.get("turn_id") or ""), group_id, output_text=str(segment))
            from pallas.product.llm.bot_reply_context import record_bot_reply_context

            record_bot_reply_context(
                group_id=int(group_id),
                bot_id=int(bot_id),
                message_id=receipt.message_id,
                text=str(segment),
            )
            sent_indexes.append(index)
            if len(sent_indexes) == 1 and task_type == LLM_CHAT_TASK_TYPE:
                from pallas.product.llm.followup_window import confirm_hard_speak_delivery
                from pallas.product.llm.group_activity import note_bot_delivery

                followup_cfg = get_llm_config()
                followup_token = str(task.get("followup_token") or "").strip()
                if followup_token:
                    confirm_hard_speak_delivery(
                        _safe_int(task.get("bot_id") or bot_id),
                        _safe_int(group_id),
                        _safe_int(task.get("user_id")),
                        followup_token,
                        window_seconds=int(followup_cfg.llm_speak_followup_window_sec),
                        max_total_seconds=int(followup_cfg.llm_speak_followup_max_total_sec),
                        reply_text=str(segment),
                    )
                note_bot_delivery(
                    _safe_int(group_id),
                    bot_id=_safe_int(task.get("bot_id") or bot_id),
                    trigger=str(task.get("speak_trigger") or ""),
                )
            if task_type == LLM_CHAT_TASK_TYPE and task.get("followup_memory_entry_ids"):
                from pallas.product.llm.memory.followup_guard import (
                    asked_about_episode,
                    mark_followup_memory_asked,
                    reports_completion,
                )

                if reports_completion(str(task.get("user_text") or "")) or asked_about_episode(
                    str(segment), str(task.get("followup_content") or ""), checkin=bool(task.get("plan_checkin"))
                ):
                    mark_followup_memory_asked(
                        _safe_int(task.get("bot_id") or bot_id),
                        _safe_int(group_id),
                        _safe_int(task.get("user_id")),
                        task.get("followup_memory_entry_ids"),
                    )
        text_delivered = len(sent_indexes) == len(delivery_segments)
        delivered = text_delivered
    has_delivery_target = group_id is not None and bot is not None
    if ordinary_cancel_reason or not delivery_segments:
        delivery_status = "silent"
        delivery_decision = "silent"
        delivery_reason = ordinary_cancel_reason or "no_delivery_segments"
    elif not has_delivery_target:
        delivery_status = "failed"
        delivery_decision = "failed"
        delivery_reason = "delivery_target_missing"
    elif not sent_indexes:
        delivery_status = "failed"
        delivery_decision = "skipped" if gate_skip_reason else "failed"
        delivery_reason = gate_skip_reason or "delivery_failed"
    elif text_delivered:
        delivery_status = "sent"
        delivery_decision = "sent"
        delivery_reason = "delivery_complete"
    else:
        delivery_status = "partial"
        delivery_decision = "partial"
        delivery_reason = gate_skip_reason or "delivery_partial"
    if task_type == LLM_CHAT_TASK_TYPE:
        from pallas.core.platform.ingress.reply_coordination import trace_decision

        trace_decision(
            _safe_int(group_id),
            _parse_nonzero_message_id(task.get("message_id")),
            _safe_int(bot_id),
            "agent_delivery",
            delivery_reason,
        )
    emit_turn_delivery_telemetry(
        task_id,
        task,
        stage="delivery",
        signals=tuple(delivery_signals),
        tool_call_count=tool_trace.get("tool_call_count") if isinstance(tool_trace, dict) else None,
        failed_tool_call_count=tool_trace.get("failed_tool_call_count") if isinstance(tool_trace, dict) else None,
        decision=delivery_decision,
        reason=delivery_reason,
        text=reply_text,
        bot_id=bot_id,
        group_id=group_id,
        delivery_status=delivery_status,
        sent_bubble_count=len(sent_indexes),
        total_bubble_count=len(delivery_segments),
        sent_message_ids=sent_message_ids,
        first_reply_latency_ms=first_reply_latency_ms,
        delivery_latency_ms=max(0, int((time.monotonic() - delivery_started_at) * 1000)),
        send_queue_wait_ms=send_queue_wait_ms,
    )
    if text_delivered and should_append_llm_session(task) and learned_reply_text:
        try:
            raw_group_id = task.get("group_id")
            scope_group = int(raw_group_id) if raw_group_id is not None else None
            speaker_id = int(task.get("user_id") or 0)
            user_text = str(task.get("user_text") or "").strip()
            if speaker_id:
                if history_summary and history_keep_messages and can_write_runtime_state_summary():
                    await compact_user_llm_history_with_summary(
                        int(bot_id),
                        scope_group,
                        speaker_id,
                        history_summary,
                        keep_messages=int(history_keep_messages),
                    )
                if user_text:
                    await append_llm_message(int(bot_id), scope_group, speaker_id, "user", user_text)
                await append_llm_message(int(bot_id), scope_group, speaker_id, "assistant", learned_reply_text)
        except Exception as exc:
            log_rate_limited(
                logger,
                "warning",
                "llm.delivery.session_history_append_failed",
                "AI callback session history append skipped for task [{}], exception [{}]",
                task_id,
                type(exc).__name__,
            )
    semantic_source_bound = semantic_source_matches_delivery(
        task,
        reply_segments=delivery_segments,
        bot_message_id=bot_message_id,
        text_delivered=text_delivered,
    )
    task = delivery_feedback_task(task, semantic_source_bound=semantic_source_bound)
    if learned_reply_text and text_delivered:
        if task_type == LLM_CHAT_TASK_TYPE and group_id and task.get("progress_target"):
            from pallas.product.llm.memory.store import append_personal_progress

            try:
                entry_id, original = task["progress_target"]
                await append_personal_progress(
                    (int(bot_id), int(group_id), _safe_int(task.get("user_id"))),
                    int(entry_id),
                    original,
                    str(task.get("user_text") or ""),
                )
            except Exception as exc:
                log_rate_limited(
                    logger, "warning", "llm.delivery.progress", "Personal progress save failed [{}]", type(exc).__name__
                )
        elif task_type == LLM_CHAT_TASK_TYPE and task.get("personal_plan") and group_id:
            from pallas.product.llm.memory.auto_episode import maybe_auto_save_episode

            try:
                await maybe_auto_save_episode(
                    bot_id=int(bot_id),
                    group_id=int(group_id),
                    user_id=_safe_int(task.get("user_id")),
                    user_text=str(task.get("user_text") or ""),
                    addressed=bool(task.get("plan_addressed")),
                    delivered_reply=learned_reply_text,
                )
            except Exception as exc:
                log_rate_limited(
                    logger, "warning", "llm.delivery.plan", "Personal episode save failed [{}]", type(exc).__name__
                )
        record_llm_reply_snapshot(
            task_id,
            task,
            learned_reply_text,
            bot_message_id=bot_message_id,
            semantic_source_bound=semantic_source_bound,
        )
    if pending_sticker and group_id and bot is not None and not ordinary_cancel_reason:
        pending_hash = str(pending_sticker.get("content_hash") or "").strip()
        if pending_hash:
            from pallas.product.llm.sticker_followup import (
                llm_sticker_followup_gate_reason,
                should_schedule_outgoing_sticker,
            )
            from pallas.product.llm.sticker_library import send_library_sticker_image

            pending_cfg = get_llm_config()
            pending_llm_origin = task_type in LEGACY_LLM_CHAT_TASK_TYPES
            pending_bot_id = int(task.get("bot_id") or bot_id or 0)
            pending_group_id = int(group_id)
            pending_cooldown = int(getattr(pending_cfg, "llm_chat_sticker_cooldown_sec", 90))
            pending_max_per_hour = int(getattr(pending_cfg, "llm_chat_sticker_max_per_hour", 8))
            pending_gate = (
                await llm_sticker_followup_gate_reason(pending_bot_id, pending_group_id) if pending_llm_origin else ""
            )
            if (
                not pending_gate
                and bool(getattr(pending_cfg, "llm_chat_sticker_enabled", True))
                and should_schedule_outgoing_sticker(
                    pending_group_id,
                    learned_reply_text or "sticker",
                    cooldown_sec=pending_cooldown,
                    max_per_hour=pending_max_per_hour,
                )
            ):
                await send_library_sticker_image(
                    bot,
                    pending_group_id,
                    pending_bot_id,
                    pending_hash,
                    llm_origin=pending_llm_origin,
                    cooldown_sec=pending_cooldown,
                )
    if text_delivered and structured_sticker_requested and not pending_sticker:
        from pallas.product.llm.sticker_followup import (
            llm_sticker_followup_gate_reason,
            should_schedule_outgoing_sticker,
        )

        llm_origin = task_type in LEGACY_LLM_CHAT_TASK_TYPES
        gate_reason = await llm_sticker_followup_gate_reason(int(bot_id), int(group_id)) if llm_origin else ""
        if not gate_reason and should_schedule_outgoing_sticker(
            int(group_id),
            learned_reply_text,
            cooldown_sec=int(getattr(cfg, "llm_chat_sticker_cooldown_sec", 90)),
            max_per_hour=int(getattr(cfg, "llm_chat_sticker_max_per_hour", 8)),
        ):
            followup_task = asyncio.create_task(
                send_repeater_emotion_image(
                    bot,
                    int(group_id),
                    int(bot_id),
                    int(task.get("user_id") or 0),
                    sticker_intent,
                    llm_origin=llm_origin,
                ),
                name=f"llm_sticker_followup:{task_id}",
            )
            followup_task.add_done_callback(_consume_sticker_label_enqueue_result)
    if learned_reply_text and text_delivered:
        if bool(get_llm_config().llm_reply_effect_eval_enabled):
            from pallas.product.llm.reply_effect import evaluate_and_record_reply_effect

            try:
                evaluate_and_record_reply_effect(
                    learned_reply_text,
                    task_type=task_type,
                    group_id=int(group_id) if group_id is not None else None,
                    user_id=int(task.get("user_id") or 0) or None,
                )
            except Exception:
                logger.debug("reply effect eval skipped for task [{}]", task_id)
    behavior_scene = str(task.get("behavior_scene") or "").strip()
    if text_delivered and task_type == LLM_CHAT_TASK_TYPE and behavior_scene:
        try:
            trace = tool_trace or {}
            voluntary_reply = (
                task.get("speak_trigger") == "ambient"
                and not task.get("is_to_me")
                and not task.get("has_multi_party_overlap")
                and not task.get("semantic_style_direct_candidate")
                and isinstance(trace, dict)
                and not trace.get("tool_call_count")
            )
            social_pick = (
                voluntary_reply and task.get("model_selected") and task.get("social_action") in {"ACK", "JOKE"}
            )
            append_behavior_run(
                BehaviorRun(
                    request_id=task_id,
                    turn_id=str(task.get("turn_id") or ""),
                    bot_id=int(bot_id) if bot_id is not None else None,
                    group_id=int(group_id) if group_id is not None else None,
                    user_id=int(task.get("user_id") or 0) or None,
                    created_at=int(time.time()),
                    scene=BehaviorScene(behavior_scene),
                    user_text=str(task.get("user_text") or "").strip(),
                    reply_text=learned_reply_text,
                    bubble_count=len(delivery_segments),
                    bubble_rhythm="multi" if len(delivery_segments) > 1 else "single",
                    selected_pattern_ids=[
                        str(item) for item in list(task.get("behavior_pattern_ids") or []) if str(item).strip()
                    ],
                    selected_actions=[
                        BehaviorAction(str(item))
                        for item in list(task.get("behavior_actions") or [])
                        if str(item).strip()
                    ],
                    behavior_hint_text=str(task.get("behavior_hint") or "").strip(),
                    auto_feedback_payload={
                        **({"social_pick": True} if social_pick else {}),
                        **({"agent_trace": parsed_agent_trace} if parsed_agent_trace else {}),
                        "bubble_count": len(delivery_segments),
                        "bubble_rhythm": "multi" if len(delivery_segments) > 1 else "single",
                        "rejection_tone": has_rejection_tone(learned_reply_text),
                        **({"voluntary_reply": True} if voluntary_reply else {}),
                    },
                )
            )
        except Exception:
            logger.warning("behavior run append failed for task [{}]", task_id)
    track_llm_callback(task, "callback_ok")
    if task_type == LLM_CHAT_TASK_TYPE and delivered and reply_text:
        logger.info(
            format_plugin_event(
                "deliver_reply",
                f"Bot [{bot_id}] delivered a reply in group [{group_id}], length [{len(reply_text)}]",
            )
        )
    if task_type == LLM_CHAT_TASK_TYPE and text_delivered and bot_message_id:
        try:
            from pallas.product.llm.semantic_style_experiment import (
                record_semantic_exposure,
                semantic_style_bucket,
            )

            await asyncio.to_thread(
                record_semantic_exposure,
                request_id=str(task.get("request_id") or task_id),
                bot_id=int(bot_id) if bot_id is not None else 0,
                group_id=int(group_id) if group_id is not None else 0,
                user_id=int(task.get("user_id") or 0) or 0,
                bucket=int(task.get("semantic_bucket") or 0)
                if int(task.get("semantic_bucket") or 0) >= 0
                else semantic_style_bucket(
                    int(bot_id) if bot_id is not None else 0,
                    int(group_id) if group_id is not None else 0,
                ),
                injection_types=[
                    str(item) for item in list(task.get("semantic_injection_types") or []) if str(item).strip()
                ],
                source_ids=[str(item) for item in list(task.get("semantic_source_ids") or []) if str(item).strip()],
                delivery_source=str(task.get("delivery_source") or "provider"),
                bot_message_id=bot_message_id,
            )
        except Exception:
            logger.debug("semantic exposure record skipped for task [{}]", task_id)
    return DeliveryOutcome(
        reply_text=reply_text,
        text_delivered=text_delivered,
        delivered=delivered,
        status=delivery_status,
        sent_bubble_count=len(sent_indexes),
        total_bubble_count=len(delivery_segments),
    )


async def deliver_llm_chat_result(
    task_id: str,
    *,
    status: str,
    delivery_source: str = "provider",
    text: str | None = None,
    agent_trace: str | None = None,
    record_runtime_trace: bool = True,
    history_summary: str | None = None,
    history_keep_messages: int | None = None,
) -> dict[str, str]:
    """闲聊结果投递（内核直连与 AI HTTP 回调共用）。"""
    from pallas.core.platform.ai_callback.runner import run_ai_callback

    return await run_ai_callback(
        task_id,
        status=status,
        delivery_source=delivery_source,
        text=text,
        agent_trace=agent_trace,
        record_runtime_trace=record_runtime_trace,
        history_summary=history_summary,
        history_keep_messages=history_keep_messages,
    )
