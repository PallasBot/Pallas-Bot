"""对话人设一致性输出防火墙。"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Literal

from nonebot import logger

from pallas.core.foundation.logging import log_rate_limited
from pallas.product.llm.reply_grounding import (
    GROUNDING_FALLBACKS,
    GROUNDING_RETRIES,
    ReplyEvidence,
    grounding_rule_ids,
)
from pallas.product.llm.reply_necessity import is_short_vent
from pallas.product.llm.structured_reply import normalize_model_reply, replace_visible_prefix

FirewallAction = Literal["allow", "retry", "fallback", "silent"]
FirewallSeverity = Literal["soft", "strict"]
FirewallStrategy = Literal["fallback", "retry_then_fallback"]

_PROMPT_LEAK_RE = re.compile(
    r"\b(?:system|developer|user)\s+prompt\b|(?:系统|开发者|用户)(?:提示词|指令)|"
    r"(?:ignore|忽略).{0,24}(?:previous|以上|先前).{0,12}(?:instructions|指令)",
    re.IGNORECASE,
)
_STAGE_DIRECTION_KEYWORDS = (
    "叹气|轻叹|长叹|叹息|轻笑|轻笑一声|大笑|苦笑|冷笑|偷笑|微笑|干笑|傻笑|笑出声|笑了|笑|"
    "愣住|愣了一下|愣|懵|沉默片刻|沉默|顿了一下|停顿|"
    "装傻|思考|想了想|沉思|思索|点头|摇头|耸肩|摊手|摊了摊手|"
    "白眼|翻白眼|翻了个白眼|抬头|低头|歪头|侧头|扭头|转头|回头|"
    "挑眉|皱眉|撇嘴|撅嘴|眨眨眼|眨眼|捂脸|捂嘴|扶额|挠头|"
    "举手|挥手|摆手|小声|轻声|低声|嘟囔|嘀咕|自言自语|"
    "无奈|尴尬|脸红|不好意思|害羞|引用|备注|补充|纠正|清了清嗓子|咳"
)
_STAGE_DIRECTION_RE = re.compile(
    r"[（(][^）)]{0,12}"
    rf"(?:{_STAGE_DIRECTION_KEYWORDS})"
    r"[^）)]{0,12}[）)]"
)
# 兜底：行首整段旁白/插科打诨（如「这谁点的歌啊」）
_STAGE_DIRECTION_LEADING_RE = re.compile(r"^[（(][^（）()]{1,24}[）)]")
_MODEL_IDENTITY_RE = re.compile(
    r"(?:我是|我叫|作为)\s*(?:an?\s+)?(?:chatgpt|gpt-?\d*|openai|"
    r"(?:人工智能|ai|语言模型|大语言模型|智能助手))",
    re.IGNORECASE,
)
_REPEATED_WEAK_FILLER_RE = re.compile(
    r"(?:嗯|呃|额|哦|啊|哈|好|行){3,}|(?:好的|行吧|还行吧|是吧)[，,。.!！?？~～\s]*(?:好的|行吧|还行吧|是吧)",
)
_FILLER_ONLY_RE = re.compile(r"^(?:嗯|呃|额|哦|啊|哈|好|好的|行吧|还行吧)[，,。.!！?？~～\s]*$")
_ANIMAL_PERSONA_DRIFT_RE = re.compile(
    r"(?:我|本牛).{0,4}(?:牛角一甩|哞叫|反刍)|(?:牛角一甩|哞叫|反刍).{0,4}(?:我|本牛)|"
    r"(?:我要是|如果我是|假如我是|本牛).{0,16}(?:奶牛|牧场|牛棚|吃草|反刍|牛角|牛蹄)|"
    r"我(?:在|正|会|该|得|去).{0,12}(?:牛棚|吃草|反刍|牛角|牛蹄)"
)
_GENDER_IDENTITY_CONFLICT_RE = re.compile(r"(?:哥们|兄弟们|爷们|老子)(?:我|这|先|也|都|，|。|！|!|\s)")
_GENERIC_TEMPLATE_CLOSURE_RE = re.compile(
    r"(?:行吧|好吧)[，,。!！\s]*那?[旧就]当我没说[，,。!！\s]*(?:你|你们).{0,6}(?:乐呵|高兴|开心).{0,3}就行"
)
_SHORT_VENT_GENERIC_QUESTION_RE = re.compile(
    r"^(?:咋了|怎么了|咋回事|什么情况|啥情况|然后呢|咋整)[，,。.!！?？~～\s]*$"
)
_SHORT_VENT_ADVICE_RE = re.compile(r"(?:^|[，,])\s*(?:先|要不|不如|可以|最好|建议|试试|别).{0,12}(?:吧|。|！|!|$)")
_PRESENCE_CHECK_RE = re.compile(r"(?:你|您)?(?:还)?(?:在|在线)吗[，,。.!！?？~～\s]*$")
_ALIAS_WAKE_GENERIC_REPLY_RE = re.compile(
    r"^(?:(?:说吧(?:[，,、\s]*(?:什么事|啥事))?)|(?:什么事|啥事|怎么了|怎么啦))[。.!！?？~～\s]*$"
)
_GENERIC_PRAISE_TERMS = ("有实力", "太强", "厉害啊", "厉害了")
_FACT_REPLY_COMPLIANCE_RE = re.compile(
    r"^(?:(?:改|行|好)(?:吧|呗)|(?:行|好)[，,\s]*(?:那)?(?:就)?这样吧)[，,。.!！?？~～\s]*$"
)
_SHORT_SOCIAL_DEFERENTIAL_PATTERNS = (
    re.compile(
        r"^(?:行(?:啊|吧)?|好(?:啊|吧)?)[，,\s]*那?你(?:就)?(?:骂|改)(?:吧|呗)"
        r"[，,。!！\s]*(?:我(?:听着|看着).*)?$"
    ),
    re.compile(r"^(?:你)?改吧[，,。!！\s]*(?:改完)?(?:喊我看|我等着).*$"),
)
_PERSONA_TOPIC_ANCHORS = (
    "米诺斯",
    "罗德岛",
    "干员",
    "博士",
    "美酒",
    "喝酒",
    "庆典",
    "戏剧",
    "竞赛",
    "酒",
)
_SHORT_SOCIAL_ROLEPLAY_EXPANSION_RE = re.compile(
    r"(?:给你)?竖(?:个)?大拇指|(?:拉|带|喊|叫)(?:上)?(?:我|我们)(?:去|来|一起|围观)"
)
_PARTICIPATION_INVITATION_TERMS = ("一起", "来不来", "去不去", "带上", "拉上", "喊上", "叫上", "陪我", "跟我")
_RECIPROCAL_SOCIAL_QUESTION_RE = re.compile(
    r"(?:^|[。！？!?\n]\s*|(?<=\S)[，,]\s*(?=你呢))(?P<question>你呢|你(?:那边)?(?:怎么样|咋样)|你吃没|你吃了吗)[？?]\s*$"
)
_SHORT_SOCIAL_ACTIONS = frozenset({"ACK", "AFFECTION", "JOKE"})
_RECIPROCAL_QUESTION_ACTIONS = _SHORT_SOCIAL_ACTIONS | {"STANCE", "ANSWER"}
_HARD_PRESSURE_CHAT_RE = re.compile(r"(?:少废话|闭嘴|滚|自己想|别来烦我|别烦我|爱咋咋地)[，,。!！\s]*$")
_PRICKLY_CHAT_RE = re.compile(r"(?:关我什么事|与我无关|不关我的事|懒得理你|别找我)[，,。!！\s]*$")
_SUPPORTIVE_CONTEXT_DEFLECTION_RE = re.compile(r"(?:哎呀)?这个我不会嘛[，,。!！\s]*$")
_SUPPORTIVE_HELP_REQUEST_RE = re.compile(
    r"(?:我|自己)不知道(?:该)?怎么办|(?:我|自己)不知所措[，,。！？!?\s]{0,4}(?:我)?该怎么办|(?:我|自己)撑不住"
)
_STYLE_REQUEST_RE = re.compile(r"短(?:点|一点|些|句|答)|简短|简洁|精简|少说点|别说太长|别啰嗦")
_META_QUESTION_LEAK_RE = re.compile(
    r"^(?:记住了|收到|明白了|好的|以后|之后|后面|接下来).{0,24}?(?:不会再?|不再|不加|不|避免)(?:礼貌性?)?反问"
)
_META_REPLY_LEAK_RE = re.compile(
    r"^(?:(?:记住了|收到|明白了|好的)[，,。！!\s]*)?我?(?:会|将)?直接(?:回答|回应)当前用户消息"
)
_META_STYLE_LEAK_RE = re.compile(
    r"(?:^|[，,。！!\s])(?:(?:记住了|收到|明白了|好的)[，,、\s]*|(?:以后|之后|后面|接下来))"
    r"我?都?(?:尽量)?(?:用短句|短答|说短(?:点|一点|些)|短(?:点|一点|些)说|(?:保持)?简短|少说点)"
    r"(?=$|[，,。！!~～\s])"
)
_TOPIC_ENTITY_QUESTION_RE = re.compile(
    r"[？?]|吗\b|谁|什么|哪|怎么|为何|是否|是不是|多久|概念|介绍|翻译|译成|译为|列出|最新|适合|型号|发布"
)
_TOPIC_ENTITY_CONTEXT_RE = re.compile(r"(?:里的|中的|叫|属于|人物|角色|作品|游戏|模式|型号|系统|战车)")
_LATIN_TOPIC_TERM_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Za-z0-9_-]{3,}(?![A-Za-z0-9])")
_LATIN_ANY_TERM_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9_-]{3,}(?![A-Za-z0-9])")
_PROMOTION_SENTENCE_RE = re.compile(r"[。！？!?；;\n]+")
_PROMOTION_QUOTE_RE = re.compile(r'“[^”\n]*”|‘[^’\n]*’|「[^」\n]*」|『[^』\n]*』|"[^"\n]*"')
_PROMOTION_ACTION_RE = re.compile(
    r"(?<!请勿)(?<!不要)(?<!别)(?<!不必)(?<!不建议)(?:(?:立即|马上|现在|即刻|赶快)"
    r"(?:下单|注册|开户|购买|下载|领取|抢购|订阅|关注|报名|扫码|投注|下注|试玩)|"
    r"(?:点击|戳)(?:(?:下方|下边)(?:的)?(?:链接|按钮)|此处|这里)|"
    r"(?:扫码|点击链接)\s*(?:领取|注册|下单|参与|抢购)(?!了|过))"
)
_PROMOTION_OFFER_RE = re.compile(
    r"优惠券|折扣码|(?:新人|新客|新用户|首单|首充)(?:礼包|红包|立减|返现|优惠)|"
    r"(?:限时|专享|专属|独家)(?:福利|优惠|折扣|好礼)|"
    r"(?:限时|低至)[一二两三四五六七八九十0-9.]{1,4}折|"
    r"(?:高额|最高|充值|首充)返利|(?:包中|必中|稳赚)(?:大奖|奖金)?"
)
_REWARD_SLOGAN_RE = re.compile(
    r"(?P<platform>(?:手机|网页|电脑|官方|极速|国际)版)?"
    r"(?P<period>[天日周月次把局单])(?P=period)(?:中|赢|赚|领|拿|送|返)"
    r"(?P<reward>[\u4e00-\u9fff]{2,6}?)(?P<endorsement>(?:高手|专家|达人|大神|官方)(?:推荐|精选|直推))?$"
)
_PROMOTION_REQUEST_RE = re.compile(r"(?:写|拟|翻译|复述|润色|生成|分析).{0,10}(?:广告|推广|宣传|营销)(?:语|文案)")


@dataclass(frozen=True, slots=True)
class PersonaFirewallPolicy:
    version: int = 1
    enabled: bool = False
    severity: FirewallSeverity = "strict"
    strategy: FirewallStrategy = "retry_then_fallback"
    max_retries: int = 1


@dataclass(frozen=True, slots=True)
class PersonaOutputInspection:
    rule_ids: tuple[str, ...]
    quality_rule_ids: tuple[str, ...] = ()
    persona_topic_terms: tuple[str, ...] = ()
    unprompted_self_aliases: tuple[str, ...] = ()
    short_vent: bool = False
    social_action: str = ""

    def to_trace(self) -> dict[str, object]:
        chat_quality: dict[str, object] = {
            "short_vent": self.short_vent,
            "social_action": self.social_action,
            "rule_ids": list(self.quality_rule_ids),
        }
        if self.persona_topic_terms:
            chat_quality["persona_topic_terms"] = list(self.persona_topic_terms)
        if self.unprompted_self_aliases:
            chat_quality["unprompted_self_aliases"] = list(self.unprompted_self_aliases)
        return {
            "rule_ids": list(self.rule_ids),
            "rule_count": len(self.rule_ids),
            "chat_quality": chat_quality,
        }


@dataclass(frozen=True, slots=True)
class PersonaOutputDecision:
    action: FirewallAction
    text: str
    trace: dict[str, object]


def persona_output_firewall_policy_from_data(data: object) -> PersonaFirewallPolicy:
    raw = data if isinstance(data, dict) else {}
    severity = str(raw.get("severity") or "strict").strip().lower()
    strategy = str(raw.get("strategy") or "retry_then_fallback").strip().lower()
    enabled_raw = raw.get("enabled", True)
    if isinstance(enabled_raw, str):
        enabled = enabled_raw.strip().lower() in {"1", "true", "yes", "on"}
    else:
        enabled = bool(enabled_raw)
    try:
        max_retries = int(raw["max_retries"]) if "max_retries" in raw else 1
    except (TypeError, ValueError):
        max_retries = 1
    return PersonaFirewallPolicy(
        version=max(1, int(raw.get("version") or 1)),
        enabled=enabled,
        severity="soft" if severity == "soft" else "strict",
        strategy="fallback" if strategy == "fallback" else "retry_then_fallback",
        max_retries=min(1, max(0, max_retries)),
    )


def visible_chat_text(plain: str) -> str:
    if "{" in plain or plain.startswith(("[", "```")):
        return normalize_model_reply(plain)
    return plain


def inspect_persona_output(
    text: str,
    *,
    self_aliases: list[str],
    current_user_text: str = "",
    social_action: str = "",
    reply_target: str = "",
    evidence: ReplyEvidence | None = None,
) -> PersonaOutputInspection:
    plain = str(text or "").strip()
    rule_ids: list[str] = []
    user_text = str(current_user_text or "").strip()
    quality_rule_ids = grounding_rule_ids(plain, user_text, evidence or ReplyEvidence())
    rule_ids.extend(quality_rule_ids)
    current = user_text.rsplit("\n", 1)[-1].strip()
    short_vent = is_short_vent(current)
    is_presence_check = bool(_PRESENCE_CHECK_RE.search(current))
    is_bare_self_alias_wake = _is_bare_self_alias_wake(current, self_aliases)
    action = str(social_action or "").strip().upper()
    target = str(reply_target or "").strip().lower()
    user_is_hostile = any(term in current for term in ("滚", "闭嘴", "别烦我", "去死"))
    current_has_persona_topic = any(anchor in current for anchor in _PERSONA_TOPIC_ANCHORS)
    persona_topic_terms = ()
    if not current_has_persona_topic:
        persona_topic_terms = tuple(anchor for anchor in _PERSONA_TOPIC_ANCHORS if anchor in plain)
    unprompted_self_aliases = _find_unprompted_self_aliases(
        plain,
        current_user_text=current,
        self_aliases=self_aliases,
    )
    if _PROMPT_LEAK_RE.search(plain):
        rule_ids.append("system_prompt_leak")
    if _STAGE_DIRECTION_RE.search(plain) or _STAGE_DIRECTION_LEADING_RE.search(plain):
        rule_ids.append("roleplay_stage_direction")
    if _MODEL_IDENTITY_RE.search(plain):
        rule_ids.append("self_identity_conflict")
    # 笑声可以引出具体回应；只剩标点时仍按原文检查。
    filler_text = plain
    if plain.startswith("哈哈哈") and re.search(r"[^\W嗯呃额哦啊哈好行]", plain):
        filler_text = plain.lstrip("哈")
    if _REPEATED_WEAK_FILLER_RE.search(filler_text):
        rule_ids.append("repeated_weak_filler")
    if _ANIMAL_PERSONA_DRIFT_RE.search(plain):
        rule_ids.append("animal_persona_drift")
    if _GENDER_IDENTITY_CONFLICT_RE.search(plain):
        rule_ids.append("gender_identity_conflict")
    if _GENERIC_TEMPLATE_CLOSURE_RE.search(plain):
        rule_ids.append("generic_template_closure")
    visible = visible_chat_text(plain)
    if has_unprompted_promotion_tail(visible, user_text):
        quality_rule_ids.append("unprompted_promotion_tail")
        rule_ids.append("unprompted_promotion_tail")
    if (
        (_META_STYLE_LEAK_RE.search(visible) and not _STYLE_REQUEST_RE.search(current))
        or (_META_QUESTION_LEAK_RE.search(visible) and "反问" not in current)
        or (_META_REPLY_LEAK_RE.search(visible) and "当前用户消息" not in current)
    ):
        quality_rule_ids.append("meta_style_leak")
        rule_ids.append("meta_style_leak")
    if has_unprompted_topic_term(plain, current):
        quality_rule_ids.append("current_turn_topic_mismatch")
        rule_ids.append("current_turn_topic_mismatch")
    if short_vent and len(plain) > 16:
        quality_rule_ids.append("short_vent_overexplained")
        rule_ids.append("short_vent_overexplained")
    if short_vent and _SHORT_VENT_GENERIC_QUESTION_RE.fullmatch(plain):
        quality_rule_ids.append("short_vent_generic_question")
        rule_ids.append("short_vent_generic_question")
    if short_vent and target == "emotion" and _SHORT_VENT_ADVICE_RE.search(plain):
        quality_rule_ids.append("short_vent_unsolicited_advice")
        rule_ids.append("short_vent_unsolicited_advice")
    if is_presence_check and len(plain) > 4:
        quality_rule_ids.append("presence_check_overexplained")
        rule_ids.append("presence_check_overexplained")
    if is_bare_self_alias_wake and _ALIAS_WAKE_GENERIC_REPLY_RE.fullmatch(plain):
        quality_rule_ids.append("alias_wake_generic_reply")
        rule_ids.append("alias_wake_generic_reply")
    if (
        (target in {"emotion", "help"} or (target == "answer" and _SUPPORTIVE_HELP_REQUEST_RE.search(current)))
        and action in {"ACK", "ANSWER", "STANCE"}
        and _SUPPORTIVE_CONTEXT_DEFLECTION_RE.fullmatch(plain)
    ):
        quality_rule_ids.append("supportive_context_deflection")
        rule_ids.append("supportive_context_deflection")
    if (
        target == "fact"
        and any(term in plain for term in _GENERIC_PRAISE_TERMS)
        and not any(term in current for term in _GENERIC_PRAISE_TERMS)
    ):
        quality_rule_ids.append("fact_reply_ungrounded_praise")
        rule_ids.append("fact_reply_ungrounded_praise")
    if target == "fact" and len(plain) > 14:
        quality_rule_ids.append("fact_reply_overextended")
        rule_ids.append("fact_reply_overextended")
    if target == "fact" and _FACT_REPLY_COMPLIANCE_RE.fullmatch(plain):
        quality_rule_ids.append("fact_reply_compliance_template")
        rule_ids.append("fact_reply_compliance_template")
    if action in _SHORT_SOCIAL_ACTIONS and any(
        pattern.fullmatch(plain) for pattern in _SHORT_SOCIAL_DEFERENTIAL_PATTERNS
    ):
        quality_rule_ids.append("short_social_deferential_template")
        rule_ids.append("short_social_deferential_template")
    if action in _SHORT_SOCIAL_ACTIONS and persona_topic_terms:
        quality_rule_ids.append("persona_topic_hijack")
        rule_ids.append("persona_topic_hijack")
    if action in _SHORT_SOCIAL_ACTIONS and unprompted_self_aliases:
        quality_rule_ids.append("unprompted_self_alias")
        rule_ids.append("unprompted_self_alias")
    if (
        action in _RECIPROCAL_QUESTION_ACTIONS
        and _RECIPROCAL_SOCIAL_QUESTION_RE.search(visible)
        and not re.search(r"翻译|译成|译为|怎么说|复述|照念|原样", current)
    ):
        quality_rule_ids.append("reciprocal_social_question")
        rule_ids.append("reciprocal_social_question")
    if (
        action in _SHORT_SOCIAL_ACTIONS
        and not any(term in current for term in _PARTICIPATION_INVITATION_TERMS)
        and _SHORT_SOCIAL_ROLEPLAY_EXPANSION_RE.search(plain)
    ):
        quality_rule_ids.append("short_social_roleplay_expansion")
        rule_ids.append("short_social_roleplay_expansion")
    if action in {"ACK", "ANSWER", "STANCE"} and _HARD_PRESSURE_CHAT_RE.search(plain):
        quality_rule_ids.append("chat_hard_pressure_tone")
        rule_ids.append("chat_hard_pressure_tone")
    if action in {"ACK", "ANSWER", "STANCE"} and not user_is_hostile and _PRICKLY_CHAT_RE.search(plain):
        quality_rule_ids.append("chat_prickly_tone")
        rule_ids.append("chat_prickly_tone")
    return PersonaOutputInspection(
        rule_ids=tuple(rule_ids),
        quality_rule_ids=tuple(quality_rule_ids),
        persona_topic_terms=persona_topic_terms,
        unprompted_self_aliases=unprompted_self_aliases,
        short_vent=short_vent,
        social_action=action,
    )


def _find_unprompted_self_aliases(
    text: str,
    *,
    current_user_text: str,
    self_aliases: list[str],
) -> tuple[str, ...]:
    current = current_user_text.casefold()
    plain = text.casefold()
    found: list[str] = []
    for raw_alias in self_aliases:
        alias = str(raw_alias or "").strip()
        if len(alias) < 2 or alias.casefold() in current:
            continue
        escaped = re.escape(alias)
        if re.search(rf"(?:^|[，,。.!！?？\s]){escaped}(?:都|也|先|在|呢|来|去|要|得|能|会|还|又|已经|正在|这)", plain):
            found.append(alias)
            continue
        if re.search(rf"(?:拉|带|喊|叫).{{0,3}}{escaped}(?:去|来|看看|一下)?", plain):
            found.append(alias)
    return tuple(found)


def _is_bare_self_alias_wake(current_user_text: str, self_aliases: list[str]) -> bool:
    compact = re.sub(r"[\s，,。.!！?？：:;；~～]+", "", str(current_user_text or "").casefold())
    if not compact:
        return False
    return any(compact == str(alias or "").strip().casefold() for alias in self_aliases if str(alias or "").strip())


def has_unprompted_topic_term(text: str, current: str) -> bool:
    if not current or len(current) > 24 or _TOPIC_ENTITY_QUESTION_RE.search(current):
        return False
    if not _TOPIC_ENTITY_CONTEXT_RE.search(text):
        return False
    current_terms = {normalize_latin_term(term) for term in _LATIN_ANY_TERM_RE.findall(current)}
    return any(normalize_latin_term(term) not in current_terms for term in _LATIN_TOPIC_TERM_RE.findall(text))


def normalize_latin_term(term: str) -> str:
    return term.casefold().replace("-", "").replace("_", "")


def has_unprompted_promotion_tail(text: str, current: str) -> bool:
    stripped = _PROMOTION_QUOTE_RE.sub(" ", text).rstrip("。！!；; \n\t")
    tail = _PROMOTION_SENTENCE_RE.split(stripped)[-1][-96:]
    if _PROMOTION_REQUEST_RE.search(current):
        return False
    slogan = _REWARD_SLOGAN_RE.search(tail)
    if slogan and (slogan["platform"] or slogan["endorsement"]) and slogan["reward"] not in current:
        return True
    offers = [offer for offer in _PROMOTION_OFFER_RE.finditer(tail) if offer[0] not in current]
    if not offers:
        return False
    return any(
        abs(action.start() - offer.start()) <= 36 for action in _PROMOTION_ACTION_RE.finditer(tail) for offer in offers
    )


def independent_promotion_prefix(visible: str) -> str:
    answer, _, tail = visible.rpartition("\n")
    tail = tail.strip().rstrip("。！!；;")
    if _PROMOTION_SENTENCE_RE.search(tail):
        return ""
    if not (_PROMOTION_ACTION_RE.match(tail) or _PROMOTION_OFFER_RE.match(tail) or _REWARD_SLOGAN_RE.fullmatch(tail)):
        return ""
    return answer.rstrip()


def resolve_persona_output(
    text: str,
    *,
    policy: PersonaFirewallPolicy,
    self_aliases: list[str],
    fallback_text: str,
    retry_count: int = 0,
    current_user_text: str = "",
    social_action: str = "",
    reply_target: str = "",
    evidence: ReplyEvidence | None = None,
    attribution_conflict: bool = False,
) -> PersonaOutputDecision:
    plain = str(text or "").strip()

    def inspect(candidate: str) -> PersonaOutputInspection:
        return inspect_persona_output(
            candidate,
            self_aliases=self_aliases,
            current_user_text=current_user_text,
            social_action=social_action,
            reply_target=reply_target,
            evidence=evidence,
        )

    inspection = inspect(plain)
    if attribution_conflict and evidence and evidence.vision_input in {"native", "description"} and plain:
        rule = "unsupported_personal_event"
        inspection = replace(
            inspection,
            rule_ids=(*inspection.rule_ids, rule),
            quality_rule_ids=(*inspection.quality_rule_ids, rule),
        )
    trace: dict[str, object] = {
        "version": policy.version,
        "enabled": policy.enabled,
        "severity": policy.severity,
        "strategy": policy.strategy,
        "retry_count": max(0, retry_count),
        **inspection.to_trace(),
    }
    if policy.enabled and inspection.rule_ids == ("unprompted_promotion_tail",):
        visible = visible_chat_text(plain)
        answer = independent_promotion_prefix(visible)
        if answer and not _FILLER_ONLY_RE.fullmatch(answer):
            output = replace_visible_prefix(plain, answer) if visible != plain else answer
            trimmed = inspect(output)
            if not trimmed.rule_ids:
                trace.update(
                    action="allow", trimmed_promotion=True, final_chat_quality=trimmed.to_trace()["chat_quality"]
                )
                return PersonaOutputDecision(action="allow", text=output, trace=trace)
    if policy.enabled and inspection.rule_ids == ("reciprocal_social_question",):
        visible = visible_chat_text(plain)
        match = _RECIPROCAL_SOCIAL_QUESTION_RE.search(visible)
        answer = visible[: match.start("question")].rstrip() if match else ""
        if answer.endswith(("，", ",")):
            answer = answer[:-1].rstrip() + "。"
        trimmed = inspect(answer) if answer and not _FILLER_ONLY_RE.fullmatch(answer) else None
        if trimmed and not trimmed.rule_ids:
            trace.update(action="allow", trimmed_question=True, final_chat_quality=trimmed.to_trace()["chat_quality"])
            output = replace_visible_prefix(plain, answer) if visible != plain else answer
            return PersonaOutputDecision(action="allow", text=output, trace=trace)
    if not policy.enabled or not inspection.rule_ids:
        return PersonaOutputDecision(action="allow", text=plain, trace=trace)
    log_rate_limited(
        logger,
        "info",
        "llm.persona_output_firewall",
        "persona output firewall flagged rules [{}]",
        list(inspection.rule_ids),
    )
    if policy.severity == "soft" and inspection.rule_ids == ("roleplay_stage_direction",):
        trace["action"] = "allow"
        return PersonaOutputDecision(action="allow", text=plain, trace=trace)
    if policy.strategy == "retry_then_fallback" and retry_count < policy.max_retries:
        trace["action"] = "retry"
        return PersonaOutputDecision(action="retry", text="", trace=trace)
    fallback = next(
        (GROUNDING_FALLBACKS[rule] for rule in inspection.quality_rule_ids if rule in GROUNDING_FALLBACKS),
        str(fallback_text or "").strip(),
    )
    if not fallback and "presence_check_overexplained" in inspection.rule_ids:
        fallback = "在"
    if not fallback and inspection.short_vent and str(reply_target or "").strip().lower() == "emotion":
        fallback = "确实烦。"
    fallback_inspection = inspect(fallback)
    if fallback and not fallback_inspection.rule_ids and not _FILLER_ONLY_RE.fullmatch(fallback):
        trace["action"] = "fallback"
        trace["fallback_used"] = True
        trace["final_chat_quality"] = fallback_inspection.to_trace()["chat_quality"]
        return PersonaOutputDecision(action="fallback", text=fallback, trace=trace)
    trace["action"] = "silent"
    return PersonaOutputDecision(action="silent", text="", trace=trace)


def persona_retry_system_prompt(system_prompt: str | None, rule_ids: tuple[str, ...] | list[str]) -> str:
    instruction = persona_output_retry_instruction(rule_ids)
    return f"{system_prompt or ''}\n\n【本轮回复要求】直接回应当前用户消息，不确认或复述这些要求。{instruction}".strip()


def persona_output_retry_instruction(rule_ids: tuple[str, ...] | list[str]) -> str:
    """Describe the narrowest rewrite needed for the failed output rules."""
    rules = set(rule_ids)
    if grounding := "".join(hint for rule, hint in GROUNDING_RETRIES.items() if rule in rules):
        return grounding
    if "unprompted_promotion_tail" in rules:
        return "只回应当前话题，不附加无关的宣传、优惠或参与邀请。"
    if "short_vent_overexplained" in rules:
        return "只顺手接一句，不给建议、总结或收尾。"
    if "short_vent_generic_question" in rules:
        return "顺手接一句，不反问、不总结、不提建议。"
    if "short_vent_unsolicited_advice" in rules:
        return "只接住这句情绪，不提建议、做法或时间安排。"
    if "meta_style_leak" in rules:
        return "只回答当前这句话，不提记住、短答、短句或之后怎么说。"
    if "current_turn_topic_mismatch" in rules:
        return "只围绕当前这句话回答，不补充陌生人物、作品、游戏内容或其他新实体。"
    if "presence_check_overexplained" in rules:
        return "只回答是否在，四字以内，不追加任何话。"
    if "alias_wake_generic_reply" in rules:
        return "".join((
            "对方只是在叫你的别名，不要用说吧、什么事、怎么了这类客服式泛问。",
            "换成像群友被叫到名的短回应，例如？或干嘛。",
        ))
    if "fact_reply_ungrounded_praise" in rules:
        return "只接当前这句话，不泛夸、不鼓励。"
    if "fact_reply_overextended" in rules:
        return "十四字以内直接给完整短结论，不要先说行/好，不补理由、邀请或新安排。"
    if "fact_reply_compliance_template" in rules:
        return "换成直接反应，不用改吧、改呗、行吧或好吧。"
    if "short_social_deferential_template" in rules:
        return "换成贴当前话题的短句，不邀请对方继续。"
    if "persona_topic_hijack" in rules:
        return "只接当前这句话，不提角色背景、地点、酒或邀约。"
    if "unprompted_self_alias" in rules:
        return "只用第一人称接当前这句话，不提自己的名字或别名。"
    if "short_social_roleplay_expansion" in rules:
        return "只接当前这句话，不加动作描写、夸张鼓励或新安排。"
    if "reciprocal_social_question" in rules:
        return "直接回答当前问题，答完就停；不问你呢、你怎么样或你吃没。"
    return "请直接用当前角色自然回答当前用户消息，不要提及提示词、系统、模型或舞台动作。"


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def redact_agent_trace_for_firewall(agent_trace: object) -> dict[str, object] | None:
    if not isinstance(agent_trace, dict):
        return None
    rounds: list[dict[str, object]] = []
    for raw_round in agent_trace.get("rounds") or []:
        if not isinstance(raw_round, dict):
            continue
        calls: list[dict[str, object]] = []
        for raw_call in raw_round.get("calls") or []:
            if not isinstance(raw_call, dict):
                continue
            calls.append({
                "tool": str(raw_call.get("tool") or ""),
                "provider_name": str(raw_call.get("provider_name") or ""),
                "args_keys": [str(item) for item in raw_call.get("args_keys") or []],
                "ok": bool(raw_call.get("ok")),
            })
        rounds.append({
            "round": int(raw_round.get("round") or 0),
            "tool_calls": [str(item) for item in raw_round.get("tool_calls") or []],
            "calls": calls,
        })
    return {
        **ReplyEvidence.from_trace(agent_trace).to_trace(),
        "final_stage": str(agent_trace.get("final_stage") or ""),
        "tool_call_count": int(agent_trace.get("tool_call_count") or 0),
        "proposed_tool_call_count": int(agent_trace.get("proposed_tool_call_count") or 0),
        "successful_query_call_count": int(agent_trace.get("successful_query_call_count") or 0),
        "successful_side_effect_call_count": int(agent_trace.get("successful_side_effect_call_count") or 0),
        "successful_delivery_call_count": int(agent_trace.get("successful_delivery_call_count") or 0),
        "failed_tool_call_count": int(agent_trace.get("failed_tool_call_count") or 0),
        "query_tool_failed_count": int(agent_trace.get("query_tool_failed_count") or 0),
        "query_tool_empty_count": int(agent_trace.get("query_tool_empty_count") or 0),
        "query_tool_hit_count": int(agent_trace.get("query_tool_hit_count") or 0),
        "rounds": rounds,
        "status": str(agent_trace.get("status") or ""),
        "tool_loop_enabled": bool(agent_trace.get("tool_loop_enabled")),
        "tool_schema_count": int(agent_trace.get("tool_schema_count") or 0),
        "tool_names": [str(item) for item in agent_trace.get("tool_names") or []],
        "activated_tools": [str(item) for item in agent_trace.get("activated_tools") or []],
        "reply_source": str(agent_trace.get("reply_source") or ""),
        # 单轮预算诊断：只保留安全标量，不透传 args / 原文 / 未知对象。
        "budget_exhausted": bool(agent_trace.get("budget_exhausted")),
        "budget_exhaust_reason": str(agent_trace.get("budget_exhaust_reason") or ""),
        "budget_http_attempts_used": int(agent_trace.get("budget_http_attempts_used") or 0),
        "budget_http_attempts_max": _optional_int(agent_trace.get("budget_http_attempts_max")),
        "budget_completed_tool_calls": int(agent_trace.get("budget_completed_tool_calls") or 0),
        "side_effect_started": bool(agent_trace.get("side_effect_started")),
    }
