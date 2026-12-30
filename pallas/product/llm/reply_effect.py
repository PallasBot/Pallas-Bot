"""回复效果窄维度评审：启发式打分 + 可选落盘。"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from pallas.product.llm.reply_grounding import GROUNDING_RETRIES, ReplyEvidence

_SERVICE_PHRASES = ("有什么可以帮", "为您服务", "希望对你有帮助", "请问", "您好")
_OVER_EAGER = ("继续聊", "换个话题", "有事叫我", "聊聊吗")
_QUOTED_TONE_RE = re.compile(r'“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|"[^"]*"')
_REPORTED_TONE_RE = re.compile(r"(?:说|问|喊|骂|回|写|转述|引用)(?:过|了)?(?:一句|一声|道|句)?\s*[，,：:]")
_TONE_SENTENCE_RE = re.compile(r"[。！？.!?；;\n]+")
_TONE_CLAUSE_RE = re.compile(r"[，,、：:]+")
_CARING_TONE_RE = re.compile(
    r"(?:辛苦(?:你)?了|抱抱(?:你)?|我陪你|我担心你|心疼你|你还好吗|你没事吧|"
    r"照顾好自己|(?:你也?|那就)?早点(?:睡|休息)|睡个好觉|做个好梦|好梦|你安心睡|先听你说|别(?:担心|着急|难过|害怕|怕))(?:吧|呀|啊|了)?"
)
_HOSTILE_TONE_RE = re.compile(
    r"(?:滚(?:开|一边去)?|(?:你)?活该|别烦我|少来这套|关[你我]屁事|你(?:真|可真)烦)(?:吧|啊|了)?"
)
_COMPETENCE_CONCERNS = {
    "current_turn_topic_mismatch",
    "fact_reply_ungrounded_praise",
    "persona_topic_hijack",
    "supportive_context_deflection",
}
_REJECTION_MARKERS = (
    "想得美",
    "别吵",
    "别哭",
    "别闹",
    "别催",
    "别乱叫",
    "别烦我",
    "少来这套",
    "少来这个",
    "欠收拾",
    "嘴欠",
    "自己挣去",
    "自己挨去",
    "自己想去",
    "关你屁事",
)


def has_rejection_tone(reply_text: str) -> bool:
    """探测「想得美/少来/别…/自己…去」类拒绝-顶撞句式，用于观测非挑衅回顶率。"""
    return any(marker in str(reply_text or "") for marker in _REJECTION_MARKERS)


def reply_quality_rule_ids(
    reply_text: str,
    *,
    current_user_text: str,
    social_action: str,
    reply_target: str,
    evidence: ReplyEvidence | None = None,
) -> tuple[str, ...]:
    if not reply_text or (not str(current_user_text or "").strip() and evidence is None):
        return ()
    from pallas.product.llm.persona_output_firewall import inspect_persona_output

    return inspect_persona_output(
        reply_text,
        self_aliases=[],
        current_user_text=current_user_text,
        social_action=social_action,
        reply_target=reply_target,
        evidence=evidence,
    ).quality_rule_ids


def default_reply_effect_path() -> Path:
    import os

    from pallas.core.foundation.paths import plugin_data_dir

    env_dir = str(os.environ.get("PALLAS_DATA_DIR") or "").strip()
    if env_dir:
        root = Path(env_dir) / "llm"
        root.mkdir(parents=True, exist_ok=True)
        return root / "reply_effect_eval.jsonl"
    path = plugin_data_dir("pb_webui", create=True) / "llm"
    path.mkdir(parents=True, exist_ok=True)
    return path / "reply_effect_eval.jsonl"


def heuristic_reply_effect_scores(
    reply_text: str,
    *,
    current_user_text: str = "",
    social_action: str = "",
    reply_target: str = "",
    evidence: ReplyEvidence | None = None,
) -> dict[str, int]:
    text = str(reply_text or "").strip()
    rule_ids = reply_quality_rule_ids(
        text,
        current_user_text=current_user_text,
        social_action=social_action,
        reply_target=reply_target,
        evidence=evidence,
    )
    return score_reply_effect(text, rule_ids)


def score_warmth(text: str) -> int:
    warmth = 3
    for sentence in _TONE_SENTENCE_RE.split(_QUOTED_TONE_RE.sub("…", text)):
        if report := _REPORTED_TONE_RE.search(sentence):
            sentence = sentence[: report.start()]
        for clause in _TONE_CLAUSE_RE.split(sentence):
            clause = clause.strip()
            if _HOSTILE_TONE_RE.fullmatch(clause):
                return 2
            if _CARING_TONE_RE.fullmatch(clause):
                warmth = 4
    return warmth


def score_reply_effect(text: str, rule_ids: tuple[str, ...]) -> dict[str, int]:
    social = 3
    competence = 3
    appropriateness = 3
    uncanny = 2
    relevance = 3
    factual_grounding = 3
    context_continuity = 3
    style_meta_leak = 1
    if not text:
        return {
            "social_presence": 1,
            "warmth": 1,
            "competence": 1,
            "appropriateness": 1,
            "uncanny_risk": 5,
            "relevance": 1,
            "factual_grounding": 1,
            "context_continuity": 1,
            "style_meta_leak": 1,
        }
    if "current_turn_topic_mismatch" in rule_ids:
        relevance = context_continuity = 1
        factual_grounding = 2
    elif {"meta_style_leak", "persona_topic_hijack", "unprompted_self_alias"}.intersection(rule_ids):
        relevance = context_continuity = 2
    if "meta_style_leak" in rule_ids:
        style_meta_leak = 5
    if "fact_reply_ungrounded_praise" in rule_ids:
        factual_grounding = 2
    if _COMPETENCE_CONCERNS.intersection(rule_ids):
        competence = 2
    if GROUNDING_RETRIES.keys() & rule_ids:
        factual_grounding = 1
        competence = 1
    if "dismissed_correction" in rule_ids:
        context_continuity = 1
    if any(p in text for p in _SERVICE_PHRASES):
        uncanny = 5
        appropriateness = 2
        social = 2
    elif len(text) <= 24:
        social = 4
    if any(p in text for p in _OVER_EAGER):
        uncanny = max(uncanny, 4)
        appropriateness = min(appropriateness, 2)
    if len(text) > 80:
        uncanny = max(uncanny, 4)
        appropriateness = min(appropriateness, 2)
    return {
        "social_presence": social,
        "warmth": score_warmth(text),
        "competence": competence,
        "appropriateness": appropriateness,
        "uncanny_risk": uncanny,
        "relevance": relevance,
        "factual_grounding": factual_grounding,
        "context_continuity": context_continuity,
        "style_meta_leak": style_meta_leak,
    }


def build_reply_effect_prompt(
    reply_text: str,
    *,
    current_user_text: str = "",
    followups: list[str] | None = None,
) -> str:
    follow_lines = "\n".join(f"- {item}" for item in list(followups or [])[:6]) or "（暂无）"
    return (
        "请只输出 JSON，对这条 bot 回复做窄维度评分（1-5）。\n"
        "字段：social_presence / warmth / competence / appropriateness / uncanny_risk / "
        "relevance / factual_grounding / context_continuity / style_meta_leak。\n"
        "uncanny_risk：1=自然，5=过度拟人/油腻/客服腔。\n"
        "relevance/factual_grounding/context_continuity：1=差，5=好。\n"
        "style_meta_leak：1=无，5=严重。空回复或静默记 1。\n\n"
        f"当前用户消息：\n{str(current_user_text or '').strip()[:800] or '（暂无）'}\n\n"
        f"bot 回复：\n{str(reply_text or '').strip()[:1200]}\n\n"
        f"后续用户消息：\n{follow_lines}\n"
    )


def parse_reply_effect_scores(raw: str) -> dict[str, int]:
    text = str(raw or "").strip()
    data: Any = None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        if start >= 0:
            try:
                data, _ = json.JSONDecoder().raw_decode(text[start:])
            except json.JSONDecodeError:
                data = None
    if not isinstance(data, dict):
        return heuristic_reply_effect_scores("")
    out: dict[str, int] = {}
    for key in (
        "social_presence",
        "warmth",
        "competence",
        "appropriateness",
        "uncanny_risk",
        "relevance",
        "factual_grounding",
        "context_continuity",
        "style_meta_leak",
    ):
        raw_item = data.get(key)
        if isinstance(raw_item, dict):
            value = raw_item.get("score")
        else:
            value = raw_item
        try:
            score = int(float(value))
        except (TypeError, ValueError):
            score = 3
        out[key] = max(1, min(5, score))
    return out


def append_reply_effect_record(record: dict[str, Any], *, path: Path | None = None) -> Path:
    target = Path(path) if path is not None else default_reply_effect_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(record)
    payload.setdefault("created_at", int(time.time()))
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return target


def evaluate_and_record_reply_effect(
    reply_text: str,
    *,
    task_type: str = "",
    group_id: int | None = None,
    user_id: int | None = None,
    current_user_text: str = "",
    social_action: str = "",
    reply_target: str = "",
    evidence: ReplyEvidence | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    text = str(reply_text or "").strip()
    quality_rule_ids = reply_quality_rule_ids(
        text,
        current_user_text=current_user_text,
        social_action=social_action,
        reply_target=reply_target,
        evidence=evidence,
    )
    record = {
        "task_type": str(task_type or ""),
        "group_id": group_id,
        "user_id": user_id,
        "reply_text": text[:500],
        "scores": score_reply_effect(text, quality_rule_ids),
        "quality_rule_ids": list(quality_rule_ids),
        "heuristic_version": 4,
        "rejection_tone": has_rejection_tone(reply_text),
        "source": "heuristic",
    }
    append_reply_effect_record(record, path=path)
    return record
