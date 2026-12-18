"""个人经历自然跟进准入：只在信息完整、本人本群且当前话题接得上时放行。"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from collections import OrderedDict
from typing import Any

FOLLOWUP_MAX_AGE_SEC = 7 * 86400
_MAX_ASKED_KEYS = 2048

_SENSITIVE_RE = re.compile(
    r"病情|医院|住院|吃药|抑郁|焦虑症|工资|收入|欠款|借钱|借条|身份证|住址|手机号|电话|密码|"
    r"私聊|秘密|分手|离婚|怀孕|流产|报警|诉讼|官司|自杀|自残|体检查出"
)
_RESOLVED_RE = re.compile(r"已经好了|早解决了|不用再问|已经结束|已经完成|已经取消|不再继续|已经没事了")
_PROGRESS_RE = re.compile(r"在做|正在|准备|打算|计划|想学|练习|排练|学做|试试|要做|想买|报名|面试|考试|等结果")
_UPDATE_RE = re.compile(r"出窑|出炉|出结果|完成|做完|写完|做好|搞定|成功|后来|然后|现在|已经|结果|考完|拿到|通过|上线")
_STOP_TOKENS = frozenset({
    "今天",
    "昨天",
    "明天",
    "最近",
    "我们",
    "你们",
    "这个",
    "那个",
    "什么",
    "怎么",
    "一下",
    "已经",
    "还是",
    "就是",
    "没有",
    "可以",
    "现在",
    "然后",
    "后来",
})
_ASKED_LOCK = threading.Lock()
_ASKED: OrderedDict[tuple[int, int, int, str], float] = OrderedDict()


def clear_followup_guard_state_for_tests() -> None:
    with _ASKED_LOCK:
        _ASKED.clear()


def followup_entry_id(item: dict[str, Any]) -> str:
    for key in ("entry_id", "id"):
        value = item.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    content = str(item.get("content") or "").strip()
    return "memory:" + hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


def _item_metadata(item: dict[str, Any]) -> dict[str, Any]:
    raw = item.get("metadata")
    return raw if isinstance(raw, dict) else {}


def _item_int(item: dict[str, Any], *keys: str) -> int | None:
    metadata = _item_metadata(item)
    for key in keys:
        value = item.get(key)
        if value is None:
            value = metadata.get(key)
        try:
            parsed = int(value) if value is not None and not isinstance(value, bool) else 0
        except (TypeError, ValueError, OverflowError):
            parsed = 0
        if parsed:
            return parsed
    return None


def _item_subject_matches_user(item: dict[str, Any], user_id: int) -> bool:
    for key in ("user_id", "subject_user_id", "speaker_id"):
        value = _item_int(item, key)
        if value is not None:
            return value == int(user_id)
    raw_participants = item.get("participants")
    if raw_participants is None:
        raw_participants = _item_metadata(item).get("participants")
    if isinstance(raw_participants, (list, tuple, set, frozenset)):
        try:
            return int(user_id) in {int(part) for part in raw_participants}
        except (TypeError, ValueError, OverflowError):
            return False
    return False


def is_personal_memory_item(item: dict[str, Any]) -> bool:
    source = str(item.get("source") or "").strip().lower()
    if source == "auto_episode":
        return True
    metadata = _item_metadata(item)
    return any(
        item.get(key) is not None or metadata.get(key) is not None
        for key in ("user_id", "subject_user_id", "speaker_id", "participants")
    )


def _followup_asked(item: dict[str, Any], *, bot_id: int, group_id: int, user_id: int) -> bool:
    if _item_int(item, "followup_asked_at", "followup_count"):
        return True
    status = str(item.get("followup_status") or _item_metadata(item).get("followup_status") or "").strip().lower()
    if status in {"asked", "resolved", "closed", "declined", "deleted", "forgotten", "rejected"}:
        return True
    key = (int(bot_id), int(group_id), int(user_id), followup_entry_id(item))
    now = time.time()
    with _ASKED_LOCK:
        asked_at = _ASKED.get(key)
        if asked_at is None:
            return False
        if now - asked_at > FOLLOWUP_MAX_AGE_SEC:
            _ASKED.pop(key, None)
            return False
        return True


def is_personal_followup_eligible(
    item: dict[str, Any],
    *,
    bot_id: int,
    group_id: int,
    user_id: int,
    query_text: str,
    now: float | None = None,
) -> bool:
    if not is_personal_memory_item(item):
        return False
    if not _item_subject_matches_user(item, user_id):
        return False
    item_bot = _item_int(item, "bot_id")
    item_group = _item_int(item, "group_id")
    if item_bot not in (None, int(bot_id)) or item_group != int(group_id):
        return False
    visibility = str(item.get("visibility") or _item_metadata(item).get("visibility") or "group").strip().lower()
    if visibility != "group":
        return False
    ts = time.time() if now is None else float(now)
    created = _item_int(item, "created_at", "updated_at")
    if created is None or ts - created > FOLLOWUP_MAX_AGE_SEC or created - ts > 300:
        return False
    expires_at = _item_int(item, "expires_at")
    if expires_at is not None and expires_at <= ts:
        return False
    content = str(item.get("content") or "").strip()
    if not content or _SENSITIVE_RE.search(content) or _RESOLVED_RE.search(content):
        return False
    status = str(item.get("status") or _item_metadata(item).get("status") or "").strip().lower()
    if status in {
        "resolved",
        "closed",
        "done",
        "cancelled",
        "canceled",
        "declined",
        "deleted",
        "forgotten",
        "rejected",
    }:
        return False
    if _followup_asked(item, bot_id=bot_id, group_id=group_id, user_id=user_id):
        return False
    from pallas.product.llm.memory.retrieve import tokenize_for_memory

    query = str(query_text or "").strip()
    if not query:
        return False
    overlap = (tokenize_for_memory(query) & tokenize_for_memory(content)) - _STOP_TOKENS
    if overlap:
        return True
    return bool(_PROGRESS_RE.search(content) and _UPDATE_RE.search(query))


def mark_followup_memory_asked(
    bot_id: int,
    group_id: int,
    user_id: int,
    entry_ids: Any,
) -> None:
    if not bot_id or not group_id or not user_id or not isinstance(entry_ids, (list, tuple, set)):
        return
    now = time.time()
    with _ASKED_LOCK:
        for raw in entry_ids:
            entry_id = str(raw or "").strip()
            if not entry_id:
                continue
            key = (int(bot_id), int(group_id), int(user_id), entry_id)
            _ASKED[key] = now
            _ASKED.move_to_end(key)
        while len(_ASKED) > _MAX_ASKED_KEYS:
            _ASKED.popitem(last=False)
