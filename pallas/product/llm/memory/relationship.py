"""关系备注层（relationship_notes）准入、归一化与教导解析。

契约（pallas-core-contract §5）：这是高门槛层，只保存对某人/某类人的**稳定**关系
事实，不能把短期情绪误写成稳定关系。因此准入比 episode_notes 更严：
- 必须形如「对 @某人 …」或「@某人 是 …」的稳定陈述
- 拒绝明显的瞬时情绪（今天烦/好烦/不开心 等）
- 拒绝过短或无信息量的残句
"""

from __future__ import annotations

import re
import time

from pallas.product.persona.prompt_guard import sanitize_prompt_block

_MIN_VALUE_LEN = 4
_MAX_TEACH_LEN = 120
_MAX_AUTO_FACT_LEN = 80
_NOISE_RE = re.compile(r"https?://|www\.|\[CQ:|\n|广告|优惠|领券|热销|按摩仪")
_GENERIC_RELATION_RE = re.compile(r"^群友(?:称呼|称|用).*对方")
_RELATION_TOPIC_RE = re.compile(
    r"称呼|被叫|叫|称|昵称|外号|希望|不喜欢|雷点|禁忌|待跟进|群主|群管|管理员|老板|朋友|"
    r"恋人|家人|粉丝|推|沟通|交流|语气|态度|催|客套|边界|尊重|身份"
)
_REJECT_SUBSTRINGS = ("今天烦", "好烦", "烦死", "不开心", "难受", "emo", "心情")
_AUTO_FACT_REJECT_SUBSTRINGS = (
    "可能",
    "似乎",
    "倾向于",
    "倾向",
    "大概",
    "应该",
    "或许",
    "习惯",
    "依赖",
    "自我中心",
    "缺乏边界",
    "边界感",
    "寻求陪伴",
    "随口",
    "称呼对方",
    "对方为牛牛",
)

_RELATION_PREFIXES = (
    "记住关系：",
    "记住关系:",
    "记住对",
    "对我来说",
)

_PRONOUN_WHO = frozenset({"你", "我", "他", "她", "它", "咱", "您", "俺", "尔", "汝", "彼", "此", "谁"})
_QUESTION_MARKERS = (
    "吗",
    "呢",
    "？",
    "?",
    "怎么",
    "为何",
    "为什么",
    "干嘛",
    "怎样",
    "如何",
    "是不是",
    "能不能",
    "会不会",
)
_STABLE_RELATION_HINTS = (
    "是",
    "为",
    "担任",
    "角色",
    "群主",
    "群管",
    "管理",
    "推",
    "老板",
    "队长",
    "朋友",
    "同事",
    "恋人",
    "师傅",
    "徒弟",
    "领导",
    "负责人",
    "领袖",
)

# 「对 <名> …」「<名> 是我推/老板/群主…」一类稳定关系陈述
_RELATION_PATTERNS = (
    re.compile(r"^对(?P<who>[^，,。！!？?：:\s]{1,12})[，,：:]\s*(?P<rest>.+)$"),
    re.compile(r"^(?P<who>[^，,。\s]{1,16})是我(?P<rest>.+)$"),
)

_AT_RE = re.compile(r"\[CQ:at,qq=(?P<qq>\d+)[^\]]*\]", re.IGNORECASE)


def extract_at_target(raw: str) -> int | None:
    """从消息原文里取第一个 @ 的 QQ，作为关系备注的对象。"""
    match = _AT_RE.search(raw or "")
    if not match:
        return None
    try:
        return int(match.group("qq"))
    except (TypeError, ValueError):
        return None


def relationship_note_has_value(text: str) -> bool:
    body = (text or "").strip()
    if len(body) < _MIN_VALUE_LEN:
        return False
    if any(token in body for token in _REJECT_SUBSTRINGS):
        return False
    return True


def relationship_auto_fact_is_admissible(text: str) -> bool:
    """判断自动事实是否为可长期复用的直接陈述。"""
    body = " ".join((text or "").split())
    if not relationship_note_has_value(body) or len(body) > _MAX_AUTO_FACT_LEN:
        return False
    if _NOISE_RE.search(body) or _GENERIC_RELATION_RE.search(body):
        return False
    if "?" in body or "？" in body or not _RELATION_TOPIC_RE.search(body):
        return False
    if len(re.findall(r"[。！？!?]", body)) > 2:
        return False
    return not any(token in body for token in _AUTO_FACT_REJECT_SUBSTRINGS)


def relationship_teach_likely(plain_text: str) -> bool:
    """廉价预筛：只有明显教导话术才进关系解析。"""
    body = (plain_text or "").strip()
    if not body:
        return False
    if any(body.startswith(prefix) for prefix in _RELATION_PREFIXES):
        return True
    return len(body) >= 6 and _matches_relation_pattern(body)


def _has_stable_relation_hint(text: str) -> bool:
    return any(token in text for token in _STABLE_RELATION_HINTS)


def _looks_like_conversational_dui(who: str, rest: str) -> bool:
    if who in _PRONOUN_WHO:
        return True
    return any(marker in rest for marker in _QUESTION_MARKERS)


def _matches_relation_pattern(body: str) -> bool:
    for pattern in _RELATION_PATTERNS:
        matched = pattern.match(body)
        if matched is None:
            continue
        who = str(matched.group("who") or "").strip()
        rest = str(matched.group("rest") or "").strip()
        if pattern.pattern.startswith("^对"):
            if _looks_like_conversational_dui(who, rest):
                return False
            if len(who) < 2:
                return False
            if not _has_stable_relation_hint(body):
                return False
        elif who in _PRONOUN_WHO or len(who) < 2:
            return False
        return True
    return False


def resolve_relationship_teach_target_id(
    raw: str,
    *,
    speaker_id: int,
    bot_self_id: int,
) -> int:
    """教导对象：@ 他人时用被 @ 者；仅 @ bot 或无 @ 时用说话人。"""
    at_id = extract_at_target(raw)
    if at_id is not None and int(at_id) != int(bot_self_id):
        return int(at_id)
    return int(speaker_id)


def parse_relationship_teach(plain_text: str) -> str | None:
    """从「记住关系：…」「对 X 来说…」话术解析稳定关系陈述，返回归一化正文。"""
    body = (plain_text or "").strip()
    if not body or not relationship_teach_likely(body) or len(body) > _MAX_TEACH_LEN:
        return None
    if _NOISE_RE.search(body):
        return None
    for prefix in _RELATION_PREFIXES:
        if body.startswith(prefix):
            body = body[len(prefix) :].strip()
            break
    else:
        if not _matches_relation_pattern(body):
            return None
    if not relationship_note_has_value(body):
        return None
    return body


def normalize_relationship_note(text: str, *, max_len: int) -> str:
    return sanitize_prompt_block((text or "").strip(), max_len=max_len).strip()


_FACT_SPLIT_RE = re.compile(r"[；;、\n]+")
_USER_REL_DELTA_MAX = 0.15


def relationship_fact_key(item: str) -> str:
    """把同一称呼的常见句式归并到同一去重键。"""
    text = re.sub(r"[\s。‘’“”'\"「」『』]", "", (item or "").casefold()).replace("使用", "用")
    if "称呼" in text or re.search(r"称.*为", text):
        quoted = re.findall(r"[「『“\"']([^」』”\"']{1,16})[」』”\"']", item or "")
        if quoted:
            return f"称呼:{quoted[-1].strip().casefold()}"
        matched = re.search(r"(?:为|作)([^，,。；;\s]{1,16})$", text)
        if matched:
            return f"称呼:{matched.group(1)}"
        matched = re.search(r"用(.{1,16})称呼", text)
        if matched:
            return f"称呼:{matched.group(1)}"
    return text


def split_relationship_facts(text: str) -> list[str]:
    parts: list[str] = []
    seen: set[str] = set()
    for raw in _FACT_SPLIT_RE.split(text or ""):
        item = raw.strip(" ，,。.")
        if not item:
            continue
        key = relationship_fact_key(item)
        if key in seen:
            continue
        seen.add(key)
        parts.append(item)
    return parts


def merge_relationship_facts(
    existing: str,
    incoming: str,
    *,
    max_len: int,
    max_parts: int = 6,
) -> str:
    """合并多条关系事实；同槽覆盖（称呼/身份等），其余去重后分号拼接。"""
    from pallas.product.llm.memory.relationship_profile import apply_relationship_fact_slots

    parts = apply_relationship_fact_slots(
        split_relationship_facts(existing),
        split_relationship_facts(incoming),
    )
    if not parts:
        return ""
    parts = parts[-max(1, max_parts) :]
    merged = "；".join(parts)
    return normalize_relationship_note(merged, max_len=max_len)


def clamp_user_relationship_delta(value: float, *, limit: float = _USER_REL_DELTA_MAX) -> float:
    bound = abs(float(limit))
    return round(max(-bound, min(bound, float(value))), 3)


def clamp_affinity(value: float) -> float:
    """好感度钳制到 [-1.0, 1.0]，三位小数。"""
    return round(max(-1.0, min(1.0, float(value))), 3)


def decay_affinity_toward_neutral(
    affinity: float,
    updated_at: int,
    *,
    daily_step: float = 0.02,
    now: int | None = None,
) -> float:
    """好感度随时间向 0 回落：每过一整天下调 daily_step，跨 0 归 0。"""
    current = clamp_affinity(affinity)
    if current == 0.0:
        return 0.0
    ts = int(now) if now is not None else int(time.time())
    days = max(0, (ts - int(updated_at or 0)) // 86400)
    if days <= 0 or daily_step <= 0:
        return current
    step = float(daily_step) * days
    if current > 0:
        return clamp_affinity(max(0.0, current - step))
    return clamp_affinity(min(0.0, current + step))


def prefer_relationship_source(existing: str | None, incoming: str) -> str:
    right = str(incoming or "").strip()
    return right[:16] if right else (str(existing or "").strip() or "auto")[:16]
