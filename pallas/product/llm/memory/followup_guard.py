"""个人经历自然跟进准入：只在信息完整、本人本群且当前话题接得上时放行。"""

from __future__ import annotations

import hashlib
import json
import operator
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock

FOLLOWUP_MAX_AGE_SEC = 7 * 86400
REPLY_MARKER = "〔牛牛当时回应〕"
PROGRESS_MARKER = "〔本人后续〕"
RESULT_MARKER = "〔本人结果〕"
_MAX_ASKED_KEYS = 2048

_SENSITIVE_RE = re.compile(
    r"病情|医院|住院|吃药|抑郁|焦虑症|工资|收入|欠款|借钱|借条|身份证|住址|手机号|电话|密码|"
    r"私聊|秘密|分手|离婚|怀孕|流产|报警|诉讼|官司|自杀|自残|体检查出"
)
_RESOLVED_RE = re.compile(
    r"已经好了|早解决了|(?:不用|别|不要)再问|已经结束|已经完成|取消了|已经取消|不再继续|已经没事了"
)
_OTHER_SUBJECT_RE = re.compile(r"不是我|(?:^|是|[，,。])(?:我的?)?(?:朋友|同事|同学|别人|他|她|你|大家|我们)")
_STOP_TOKENS = frozenset({
    "今天",
    "昨天",
    "明天",
    "后天",
    "下周",
    "周末",
    "最近",
    "刚才",
    "我们",
    "你们",
    "他们",
    "大家",
    "这个",
    "那个",
    "什么",
    "怎么",
    "哪里",
    "哪儿",
    "几点",
    "多少",
    "一下",
    "已经",
    "还是",
    "就是",
    "没有",
    "可以",
    "现在",
    "然后",
    "后来",
    "我的",
    "你的",
    "他的",
    "她的",
    "正在",
    "准备",
    "打算",
    "有人",
    "时候",
    "是不是",
    "要不要",
    "能不能",
    "有没有",
    "为什么",
})
_STATE_LOCK = threading.Lock()
PlanKey = tuple[int, int, int]
_plans: dict[PlanKey, list[dict[str, Any]]] = {}


def _state_path() -> Path:
    override = str(os.environ.get("PALLAS_FOLLOWUP_STATE_PATH") or "").strip()
    if override:
        return Path(override)
    env_dir = str(os.environ.get("PALLAS_DATA_DIR") or "").strip()
    if env_dir:
        root = Path(env_dir) / "pallas_llm"
    else:
        from pallas.core.foundation.paths import plugin_data_dir

        root = plugin_data_dir("pb_webui", create=True) / "pallas_llm"
    root.mkdir(parents=True, exist_ok=True)
    return root / "memory_followup_state.json"


def _read_asked_state(path: Path) -> OrderedDict[str, float]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return OrderedDict()
    asked = raw.get("asked") if isinstance(raw, dict) else None
    if not isinstance(asked, dict):
        return OrderedDict()
    rows: list[tuple[str, float]] = []
    for key, value in asked.items():
        try:
            ts = float(value)
        except (TypeError, ValueError):
            continue
        if str(key) and ts > 0:
            rows.append((str(key), ts))
    rows.sort(key=operator.itemgetter(1))
    return OrderedDict(rows[-_MAX_ASKED_KEYS:])


def _prune_asked(asked: OrderedDict[str, float], *, now: float) -> None:
    expired = [key for key, ts in asked.items() if now - ts > FOLLOWUP_MAX_AGE_SEC]
    for key in expired:
        asked.pop(key, None)
    while len(asked) > _MAX_ASKED_KEYS:
        asked.popitem(last=False)


def _asked_key(bot_id: int, group_id: int, user_id: int, entry_id: str) -> str:
    return f"{int(bot_id)}:{int(group_id)}:{int(user_id)}:{entry_id}"


def clear_followup_guard_state_for_tests() -> None:
    _plans.clear()
    path = _state_path()
    with _STATE_LOCK:
        for candidate in (path, path.with_suffix(path.suffix + ".lock")):
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass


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
    for key in ("subject_user_id", "user_id"):
        value = _item_int(item, key)
        if value is not None:
            return value == int(user_id)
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
    key = _asked_key(bot_id, group_id, user_id, followup_entry_id(item))
    now = time.time()
    with _STATE_LOCK:
        asked = _read_asked_state(_state_path())
        _prune_asked(asked, now=now)
        ts = asked.get(key)
    return ts is not None and now - ts <= FOLLOWUP_MAX_AGE_SEC


def allows_topic_followup(text: str) -> bool:
    return bool(text and not _SENSITIVE_RE.search(text) and not _RESOLVED_RE.search(text))


def episode_topics(text: str) -> set[str]:
    from pallas.product.llm.memory.retrieve import strip_memory_template_noise, tokenize_for_memory

    # 先去掉常见句首，避免「我正」「我准」等跨词二元组造成误命中。
    text = episode_origin(text)
    body = re.sub(
        r"^[我你](?:的|在|正在|准备|打算|计划|最近在|这几天在|明天要|下周要)?", "", strip_memory_template_noise(text)
    )
    return tokenize_for_memory(body) - _STOP_TOKENS


def episode_origin(text: str) -> str:
    return text.partition(REPLY_MARKER)[0].partition(PROGRESS_MARKER)[0].partition(RESULT_MARKER)[0]


def closed_followup_ids(
    query: str, candidates: list[dict[str, Any]], *, bot_id: int, group_id: int, user_id: int
) -> list[str]:
    if not user_id or re.search(r"[？?吗]|如果|假如|要是", query):
        return []
    end = _RESOLVED_RE.search(query) or re.search(r"不是我|我没做|是朋友的", query)
    if not end:
        return []
    subject = re.sub(r"^我(?:的)?", "", query[: end.start()]).strip("，, ")
    if len(subject) < 2 or re.search(r"朋友|同事|同学|别人|[他她你]", subject):
        return []
    matches = [
        followup_entry_id(item)
        for item in candidates
        if item.get("source") == "auto_episode"
        and item.get("subject_user_id") == user_id
        and item.get("bot_id") == bot_id
        and item.get("group_id") == group_id
        and subject in episode_origin(item["content"])
    ]
    return matches if len(matches) == 1 else []


def reports_completion(query: str) -> bool:
    if re.search(r"如果|假如|要是|[吗?？]", query):
        return False
    return bool(
        re.search(r"(?:完成|做完|考完|考过|通过|结束|出窑)了|(?<![错路说听看])(?:过|挂)[了啦][！!。~～]*$", query)
    )


def matches_episode_progress(query: str, content: str, embedding_score: int) -> bool:
    """只有本人续述或以原话题开头才沿用词面命中；换措辞还需进展和向量证据。"""
    from pallas.product.llm.reply_necessity import looks_like_shared_achievement

    if RESULT_MARKER in content:
        return False
    content = episode_origin(content)
    body = re.sub(r"^(?:今天|昨天|刚刚?|这次|终于|最近|又)+", "", query)
    if not allows_topic_followup(query) or _OTHER_SUBJECT_RE.search(body):
        return False
    shared = episode_topics(query) & episode_topics(content)
    if shared and (
        body.startswith("我") or looks_like_shared_achievement(query) or body.lower().startswith(tuple(shared))
    ):
        return True
    if embedding_score < 55 or not re.fullmatch(
        r"[\u4e00-\u9fff]{0,12}(?:又|终于|这次|刚刚?)[\u4e00-\u9fff]{1,12}了[！!。～~]*", query
    ):
        return False
    progress = re.sub(r"终于|这次|刚刚?|又", "", body.rstrip("！!。～~"))
    return bool(set(progress) & set(content) - set("我的了是在有个就不去做要好来过"))


def is_personal_followup_eligible(
    item: dict[str, Any],
    *,
    bot_id: int,
    group_id: int,
    user_id: int,
    query_text: str,
    now: float | None = None,
    for_update: bool = False,
) -> bool:
    from pallas.product.llm.memory.retrieve import canonical_memory_source

    if canonical_memory_source(item.get("source")) != "auto_episode":
        return False
    if not is_personal_memory_item(item):
        return False
    if not _item_subject_matches_user(item, user_id):
        return False
    item_bot = _item_int(item, "bot_id")
    item_group = _item_int(item, "group_id")
    if item_bot != int(bot_id) or item_group != int(group_id):
        return False
    visibility = str(item.get("visibility") or _item_metadata(item).get("visibility") or "group").strip().lower()
    if visibility != "group":
        return False
    ts = time.time() if now is None else float(now)
    created = _item_int(item, "created_at")
    if created is None or ts - created > FOLLOWUP_MAX_AGE_SEC or created - ts > 300:
        return False
    expires_at = _item_int(item, "expires_at")
    if expires_at is not None and expires_at <= ts:
        return False
    content = str(item.get("content") or "").strip()
    if not allows_topic_followup(content):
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
    if not for_update and _followup_asked(item, bot_id=bot_id, group_id=group_id, user_id=user_id):
        return False
    query = str(query_text or "").strip()
    return matches_episode_progress(query, content, 0 if for_update else int(item.get("embedding_score") or 0))


def progress_target(candidates: list[dict[str, Any]], scope: PlanKey, query: str) -> tuple[int, str] | None:
    """本人报进展可以更新已问记录，但不重新开放追问。"""
    if not query.rstrip("！!。~～").endswith(("了", "啦")):
        return None
    bot, group, user = scope
    matches = [
        item
        for item in candidates
        if item.get("subject_user_id") == user
        and item.get("id")
        and is_personal_followup_eligible(
            item, bot_id=bot, group_id=group, user_id=user, query_text=query, for_update=True
        )
    ]
    if len(matches) != 1:
        return None
    return int(matches[0]["id"]), matches[0]["content"]


def build_plan_index(rows: list[dict[str, Any]], now: int) -> dict[PlanKey, list[dict[str, Any]]]:
    from pallas.product.llm.memory.ops import frozen_memory_ids

    asked = _read_asked_state(_state_path())
    _prune_asked(asked, now=now)
    frozen = frozen_memory_ids()
    plans: dict[PlanKey, list[dict[str, Any]]] = {}
    for row in rows:
        key = row["bot_id"], row["group_id"], row["subject_user_id"]
        if not all(key) or row.get("visibility") != "group" or not allows_topic_followup(row["content"]):
            continue
        if RESULT_MARKER in row["content"]:
            continue
        if _asked_key(*key, followup_entry_id(row)) in asked or str(row["id"]) in frozen:
            continue
        plans.setdefault(key, []).append(row)
    return plans


async def refresh_plan_index(now: int) -> None:
    from pallas.product.llm.kernel.memory_governance import can_read_persistent_memory
    from pallas.product.llm.memory.store import recent_personal_plans

    global _plans
    if not can_read_persistent_memory():
        _plans = {}
        return
    rows = await recent_personal_plans(now - FOLLOWUP_MAX_AGE_SEC)
    _plans = build_plan_index(rows, now) if rows else {}


def active_plans(key: PlanKey, now: int) -> list[dict[str, Any]]:
    return [
        row
        for row in _plans.get(key, ())
        if 0 <= now - row["created_at"] <= FOLLOWUP_MAX_AGE_SEC
        and (not row.get("expires_at") or row["expires_at"] > now)
    ]


def checkin_resolved(plan: dict[str, Any], turns: list[Any]) -> bool:
    """原计划之后本人已聊过该话题或叫停，保守跳过主动问候。"""
    from pallas.product.llm.followup_window import is_followup_stop_request

    topics = episode_topics(plan["content"])
    for turn in turns:
        if turn.user_id != plan["subject_user_id"] or turn.created_at <= plan["created_at"]:
            continue
        if turn.role == "assistant":
            if asked_about_episode(turn.content, plan["content"]):
                return True
        elif turn.role == "user" and (
            is_followup_stop_request(turn.content)
            or not allows_topic_followup(turn.content)
            or reports_completion(turn.content)
            or topics.intersection(episode_topics(turn.content))
        ):
            return True
    return False


def due_checkin(key: PlanKey, text: str, *, now: int | None = None) -> dict[str, Any] | None:
    from pallas.product.llm.memory.policy import SCHEDULED_PLAN

    if key not in _plans or not re.fullmatch(r"(?:大家)?(?:晚上好|晚好|我回来啦|我回来了)[啊呀～~！!。]*", text):
        return None
    ts = int(time.time()) if now is None else now
    today = datetime.fromtimestamp(ts)
    if today.hour < 18:
        return None
    active = active_plans(key, ts)
    if len(active) != 1:
        return None
    plan = active[0]
    original = episode_origin(plan["content"])
    days = (today.date() - datetime.fromtimestamp(plan["created_at"]).date()).days
    prefix = {1: "我明天", 2: "我后天"}.get(days)
    if (
        PROGRESS_MARKER in plan["content"]
        or not prefix
        or not original.startswith(prefix)
        or not SCHEDULED_PLAN.match(original)
    ):
        return None
    return plan


def ambient_plan(key: PlanKey, text: str, *, now: int | None = None) -> dict[str, Any] | None:
    from pallas.product.llm.reply_necessity import is_low_value_social_turn, looks_like_shared_achievement

    if key not in _plans or not allows_topic_followup(text):
        return None
    if not (is_low_value_social_turn(text) or (len(text) <= 24 and looks_like_shared_achievement(text))):
        return None
    bare = is_bare_result(text)
    if not bare and not re.search(r"了[！!。~～]*$", text):
        return None
    if re.search(r"不是我|如果|要是|假如|听说|朋友|同事|同学|[他她你]", text):
        return None
    ts = int(time.time()) if now is None else now
    active = active_plans(key, ts)
    if bare:
        if len(active) == 1 and ts - active[0]["created_at"] <= 2 * 86400:
            if re.search(r"考(?!虑)|面试|答辩", episode_origin(active[0]["content"])):
                return active[0]
        return None
    matches = [row for row in active if matches_episode_progress(text, row["content"], 0)]
    return matches[0] if len(matches) == 1 else None


def is_bare_result(text: str) -> bool:
    return bool(re.fullmatch(r"(?:终于)?过[了啦][！!。~～]*", text.strip()))


def stop_matching_plan(key: PlanKey, text: str, *, skipped: bool = False) -> None:
    if key not in _plans:
        return
    bot, group, user = key
    if skipped:
        if not reports_completion(text) or is_bare_result(text):
            return
        closed = [followup_entry_id(row) for row in _plans[key] if matches_episode_progress(text, row["content"], 0)]
        if len(closed) != 1:
            return
    else:
        closed = closed_followup_ids(text, _plans[key], bot_id=bot, group_id=group, user_id=user)
    if closed:
        try:
            mark_followup_memory_asked(*key, closed)
        except OSError:
            from nonebot import logger

            from pallas.core.foundation.logging import log_rate_limited

            log_rate_limited(logger, "warning", "llm.plan.close", "Could not persist the follow-up stop request")


async def confirm_plan_history(plan: dict[str, Any], turns: list[Any]) -> bool:
    """历史已含原话时不再注入；发言前复查记录仍归本人且未被撤回。"""
    from pallas.product.llm.memory.policy import normalize_episode_note

    if len(turns) < 2:
        return False
    previous, reply = turns[-2:]
    original = episode_origin(plan["content"]).rstrip("。！？!?；;，,、")
    if (
        previous.role != "user"
        or reply.role != "assistant"
        or previous.user_id != plan["subject_user_id"]
        or reply.user_id != previous.user_id
        or normalize_episode_note(previous.content, max_len=4000) != original
    ):
        return False
    return await confirm_active_plan(plan)


async def confirm_active_plan(plan: dict[str, Any]) -> bool:
    from pallas.product.llm.memory.store import get_memory_entry, memory_lifecycle_overlay

    user_id = plan["subject_user_id"]
    current = await get_memory_entry(plan["id"], bot_id=plan["bot_id"], subject_user_id=user_id)
    return bool(
        current
        and current["group_id"] == plan["group_id"]
        and current["visibility"] == "group"
        and current["content"] == plan["content"]
        and current["source"] == "auto_episode"
        and (not current["expires_at"] or current["expires_at"] > time.time())
        and not memory_lifecycle_overlay(plan["id"]).get("frozen")
        and not _followup_asked(current, bot_id=plan["bot_id"], group_id=plan["group_id"], user_id=user_id)
    )


def asked_about_episode(reply: str, content: str, *, checkin: bool = False) -> bool:
    topics = episode_topics(content)
    return any(
        re.search(r"[?？]|(?:吗|呢|怎样|怎么样|如何)$", sentence.strip())
        and (checkin or topics.intersection(episode_topics(sentence)))
        for sentence in re.split(r"(?<=[。！？!?])|\n", reply)
    )


def mark_followup_memory_asked(
    bot_id: int,
    group_id: int,
    user_id: int,
    entry_ids: Any,
) -> None:
    if not bot_id or not group_id or not user_id or not isinstance(entry_ids, (list, tuple, set)):
        return
    clean_ids = [str(raw or "").strip() for raw in entry_ids if str(raw or "").strip()]
    if not clean_ids:
        return
    scope = bot_id, group_id, user_id
    if scope in _plans:
        _plans[scope] = [item for item in _plans[scope] if followup_entry_id(item) not in clean_ids]
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    with _STATE_LOCK:
        with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
            asked = _read_asked_state(path)
            _prune_asked(asked, now=now)
            for entry_id in clean_ids:
                key = _asked_key(bot_id, group_id, user_id, entry_id)
                asked[key] = now
                asked.move_to_end(key)
            while len(asked) > _MAX_ASKED_KEYS:
                asked.popitem(last=False)
            atomic_write_text(
                path,
                json.dumps({"version": 1, "asked": asked}, ensure_ascii=False, indent=2) + "\n",
            )
