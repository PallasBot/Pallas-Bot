"""LLM 可见回复规范化：结构化字段抽取、PASS、字符形态守卫。"""

from __future__ import annotations

import json
import re

from pallas.product.llm.models import StructuredChatReply

_FENCE_OPEN_RE = re.compile(r"^```(?:json)?\s*", re.IGNORECASE)
_FENCE_CLOSE_RE = re.compile(r"\s*```$")
_PASS_RE = re.compile(r"^PASS\b", re.IGNORECASE)
_REASONING_PREFIX_RE = re.compile(
    r"^[\s\-•]*("
    r"input|speaker|intent|decision|style|analysis|judgment|"
    r"thinking|scenario|reply strategy|context|background|mode"
    r"|输入|发言人|意图|决策|风格|分析|判断|思考|场景|回复策略|上下文|背景|模式"
    r")[:：]",
    re.IGNORECASE,
)
_MODEL_REASONING_PREFIX_RE = re.compile(
    r"^\s*(?:the user\b|the assistant\b|let me\b|i need to\b|i should\b|i will\b|sure,\s)",
    re.IGNORECASE,
)
_BAD_TOKEN_CHARS = frozenset("<>{}|｜▁")
_ALLOWED_ASCII_PUNCT = frozenset(".,?!;:'\"()-_~`@#&+*=%^/\n\t \r")
_EMPTY_MEM_TOKENS = frozenset({"无", "none", "n/a", "null", "无内容", "无可记"})
_MAX_REPLY_CHARS = 2400
_STANDALONE_CHAT_RE = re.compile(r"^[？?]$")
# 受控提及占位符由投递层校验授权并转为原生消息段。
_MENTION_PLACEHOLDER_RE = re.compile(r"(?:\[{1,2}|【|（|\(|「)?\s*@[^\s\]】）)」]+\s*(?:\]{1,2}|】|）|\)|」)?")
# Markdown/URL 泄漏：对白里几乎不会出现，命中视为格式违规（fail-closed）
_MARKDOWN_BOLD_RE = re.compile(r"\*\*[^*\n]+\*\*")
_MARKDOWN_ITALIC_RE = re.compile(r"(?<!(\*|[\w\u4e00-\u9fff]))\*(?!\s|\*)[^*\n]{1,12}(?<!\s)\*(?!\*)")
_MARKDOWN_HEADING_RE = re.compile(r"(?m)^\s*#{1,6}\s+\S")
_URL_RE = re.compile(r"https?://")


StructuredReply = StructuredChatReply


def _normalize_sticker_intent(value: object) -> str:
    if str(value or "").strip().lower() == "send":
        return "send"
    if not isinstance(value, dict):
        return "none"
    from pallas.product.llm.sticker_labels import ACTION_VOCABULARY, EMOTION_VOCABULARY, TONE_VOCABULARY

    tokens: list[str] = []
    for key, vocabulary in (("emotion", EMOTION_VOCABULARY), ("action", ACTION_VOCABULARY), ("tone", TONE_VOCABULARY)):
        raw = value.get(key)
        supplied = {str(item).strip() for item in raw} if isinstance(raw, list) else {str(raw or "").strip()}
        tokens.extend(f"{key}:{item}" for item in vocabulary if item in supplied)
    usage = value.get("usage")
    values = usage if isinstance(usage, list) else [usage]
    tokens.extend(f"usage:{str(item).strip()[:160]}" for item in values if str(item or "").strip())
    return " ".join(tokens) or "none"


def _strip_fences(text: str) -> str:
    s = text.strip()
    s = _FENCE_OPEN_RE.sub("", s, count=1)
    s = _FENCE_CLOSE_RE.sub("", s, count=1)
    return s.strip()


def _is_pass_reply(text: str) -> bool:
    return bool(_PASS_RE.match(str(text or "").strip()))


def _looks_like_plain_chat(text: str) -> bool:
    cleaned = text.strip()
    if not (3 <= len(cleaned) <= 200):
        return False
    if not any(ch.isalpha() or "\u4e00" <= ch <= "\u9fff" for ch in cleaned):
        return False
    if any(ch in _BAD_TOKEN_CHARS for ch in cleaned):
        return False
    if _REASONING_PREFIX_RE.match(cleaned):
        return False
    return True


def _segments_from_json(data: dict[object, object]) -> tuple[str, ...]:
    legacy_reply = data.get("reply")
    if legacy_reply is not None:
        if not isinstance(legacy_reply, str):
            return ()
        reply = legacy_reply.strip()
        return () if _is_pass_reply(reply) else (reply,) if reply else ()
    raw_segments = data.get("reply_segments")
    if not isinstance(raw_segments, list):
        return ()
    if not raw_segments or any(not isinstance(item, str) for item in raw_segments):
        return ()
    segments = tuple(item.strip() for item in raw_segments)
    if any(not item or _is_pass_reply(item) or not validate_reply_chars(item)[0] for item in segments):
        return ()
    if len(segments) <= 3:
        return segments
    return (*segments[:2], "\n".join(segments[2:]))


def decode_reply_payload(text: str) -> object:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        if start < 0:
            return None
        try:
            return json.JSONDecoder().raw_decode(text[start:])[0]
        except json.JSONDecodeError:
            return None


def unpack_chat_response(raw: str) -> tuple[str, str, bool]:
    """只解开聊天专用外层。其余结构由原有协议解析，摘要不能成为可见文字。"""
    text = _strip_fences(raw)
    if not text.startswith("{"):
        return raw, "", False
    data = decode_reply_payload(text)
    if not isinstance(data, dict) or not isinstance(data.get("reply"), str):
        return raw, "", False
    self_claim = data.pop("self_event_claim", None)
    legacy_claim = data.pop("personal_event", None)
    claimed_as_self = self_claim if self_claim is not None else legacy_claim
    subject = data.pop("subject", None)
    conflict = claimed_as_self is True and subject != "self"
    fact = safe_visual_fact(data.pop("visual_fact", None))
    if data.keys() != {"reply"}:
        # 保留历史协议中的表情、记忆等字段，内部归属信息不参与正文检查。
        return json.dumps(data, ensure_ascii=False), fact, conflict
    return data["reply"].strip(), fact, conflict


def safe_visual_fact(fact: object) -> str:
    from pallas.product.llm.message_guard import contains_likely_prompt_injection
    from pallas.product.llm.secret_guard import redact_secrets
    from pallas.product.persona.prompt_guard import sanitize_prompt_literal

    if not isinstance(fact, str) or not fact or len(fact) > 96:
        return ""
    if not validate_reply_chars(fact)[0] or re.search(r"\d{5}|@|\[|\]", fact) or contains_likely_prompt_injection(fact):
        return ""
    safe, sensitive = redact_secrets(sanitize_prompt_literal(fact, max_len=96))
    return "" if sensitive else safe


def parse_structured_reply(raw: str) -> StructuredChatReply:
    """解析模型原始输出。JSON 缺 reply / 半截对象 → 空 reply（fail-closed）。"""
    if not raw or not str(raw).strip():
        return StructuredChatReply()
    s = _strip_fences(str(raw))
    data = decode_reply_payload(s)
    if isinstance(data, dict):
        reply_segments = _segments_from_json(data)
        if not reply_segments:
            value = data.get("reply")
            items = [value] if value is not None else data.get("reply_segments")
            if isinstance(items, list) and items and all(isinstance(i, str) and _is_pass_reply(i) for i in items):
                return StructuredChatReply(from_json=True, model_pass=True)
        intent = str(data.get("intent") or "").strip().lower()
        reasoning = str(data.get("reasoning") or "").strip()
        mem_raw = data.get("mem")
        mem = str(mem_raw).strip() if mem_raw is not None else ""
        if mem.lower() in _EMPTY_MEM_TOKENS:
            mem = ""
        sticker_intent = _normalize_sticker_intent(data.get("sticker"))
        return StructuredChatReply(
            reply_segments=reply_segments,
            intent=intent,
            reasoning=reasoning,
            mem=mem,
            sticker_intent=sticker_intent,
            from_json=True,
        )
    if isinstance(data, list):
        raw_items = [str(item).strip() for item in data if isinstance(item, str)]
        if raw_items and len(raw_items) == len(data):
            segments = tuple(item for item in raw_items if item and not _is_pass_reply(item))
            if all(validate_reply_chars(item)[0] for item in segments):
                if not segments:
                    return StructuredChatReply(model_pass=True)
                if len(segments) <= 3:
                    return StructuredChatReply(reply_segments=segments)
                return StructuredChatReply(reply_segments=(*segments[:2], "\n".join(segments[2:])))
    if "{" in s:
        return StructuredChatReply()
    plain = str(raw).strip()
    if _is_pass_reply(plain):
        return StructuredChatReply(model_pass=True)
    if _MODEL_REASONING_PREFIX_RE.match(plain):
        return StructuredChatReply()
    if _REASONING_PREFIX_RE.match(plain):
        return StructuredChatReply()
    if validate_reply_chars(plain)[0]:
        return StructuredChatReply.single(plain)
    return StructuredChatReply()


def replace_visible_prefix(raw: str, answer: str) -> str:
    """裁去末尾反问后，保留原气泡边界及非正文字段。"""
    data = decode_reply_payload(_strip_fences(raw))
    if not isinstance(data, (dict, list)):
        return answer
    if isinstance(data, dict) and isinstance(data.get("reply"), str):
        data["reply"] = answer
    else:
        parts = []
        offset = 0
        for segment in parse_structured_reply(raw).reply_segments:
            if offset >= len(answer):
                break
            parts.append(answer[offset : offset + len(segment)])
            offset += len(segment) + 1
        if isinstance(data, dict):
            data["reply_segments"] = parts
        else:
            data = parts
    return json.dumps(data, ensure_ascii=False)


def normalize_model_reply(raw: str) -> str:
    """返回可进入后续过滤的可见回复；空串表示不发。"""
    return parse_structured_reply(raw).logical_text


def validate_reply_chars(text: str) -> tuple[bool, str]:
    """字符形态守卫：不像正常群聊对白则拒绝。"""
    plain = str(text or "").strip()
    if not plain:
        return False, "empty"
    if _STANDALONE_CHAT_RE.fullmatch(plain):
        return True, ""
    if _MARKDOWN_BOLD_RE.search(plain):
        return False, "markdown bold"
    if _MARKDOWN_ITALIC_RE.search(plain):
        return False, "markdown italic"
    if _MARKDOWN_HEADING_RE.search(plain):
        return False, "markdown heading"
    if _URL_RE.search(plain):
        return False, "url"
    if len(plain) > _MAX_REPLY_CHARS:
        return False, f"too long ({len(plain)})"
    cjk_count = 0
    letter_count = 0
    index = 0
    length = len(plain)
    while index < length:
        placeholder = _MENTION_PLACEHOLDER_RE.match(plain, index)
        if placeholder:
            index = placeholder.end()
            continue
        ch = plain[index]
        code = ord(ch)
        if ch in _BAD_TOKEN_CHARS:
            return False, f"bad token char {ch!r}"
        if 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF:
            cjk_count += 1
            index += 1
            continue
        if 0x3000 <= code <= 0x303F:
            index += 1
            continue
        if 0xFF00 <= code <= 0xFFEF:
            index += 1
            continue
        if ch in "…“”‘’—→":
            index += 1
            continue
        if ch in _ALLOWED_ASCII_PUNCT:
            index += 1
            continue
        if code < 0x80 and ch.isalnum():
            if ch.isalpha():
                letter_count += 1
            index += 1
            continue
        return False, f"unexpected char {ch!r}"
    if cjk_count == 0 and letter_count == 0:
        return False, "no letter content"
    return True, ""
