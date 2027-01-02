"""按用户话术推断需注入的 tool domain。"""

from __future__ import annotations

import re

from pallas.product.llm.tools.identity import (
    is_self_identity_question,
    normalize_identity_user_text,
    strip_bot_call_prefix,
)
from pallas.product.llm.tools.patterns import domains_from_structure

_RECOGNITION_QUESTION_RE = re.compile(r"(是什么|是谁|是啥|是啥意思|啥意思|什么意思|啥梗|什么梗|是干嘛的)")


def is_recognition_question(user_text: str) -> bool:
    """无图时对「这是什么/是谁/啥意思」的识别性问句，不应注入生成类工具域。"""
    text = _normalize_hint(user_text).strip()
    if not text:
        return False
    return bool(_RECOGNITION_QUESTION_RE.search(text))


_ARKNIGHTS_HINTS = (
    "干员",
    "技能",
    "天赋",
    "敌人",
    "关卡",
    "方舟",
    "明日方舟",
    "arknights",
    "立绘",
)

_PRTS_HINTS = (
    "方舟剧情",
    "明日方舟世界观",
    "终末地剧情",
    "PRTS台词",
    "PRTS时间线",
    "方舟时间线",
    "泰拉年表",
    "泰拉",
    "终末地",
    "PRTS",
)
_PRTS_DOMAIN_HINTS = ("方舟", "明日方舟", "arknights", "终末地", "endfield", "泰拉", "PRTS")
_PRTS_TASK_HINTS = ("剧情", "世界观", "台词", "密录", "时间线", "年表", "发生时间", "最后去了哪里")

_OPERATOR_LOOKUP_HINTS = (
    "是谁",
    "谁是",
    "你知道",
    "介绍一下",
    "介绍下",
    "什么角色",
    "哪个干员",
    "什么人",
    "干啥的",
    "什么职业",
)

_OPERATOR_NAMES_CACHE: tuple[str, ...] | None = None


def known_operator_names() -> tuple[str, ...]:
    """知识库已知干员名（跳过单字，避免普通问句误触干员查询）。"""
    global _OPERATOR_NAMES_CACHE
    if _OPERATOR_NAMES_CACHE is not None:
        return _OPERATOR_NAMES_CACHE
    names: list[str] = []
    try:
        from pallas.core.domain.arknights.duel_sync import load_kb_operators_payload

        payload = load_kb_operators_payload()
    except Exception:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("operators"), list):
        for item in payload["operators"]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip().casefold()
            if len(name) >= 2:
                names.append(name)
    _OPERATOR_NAMES_CACHE = tuple(dict.fromkeys(names))
    return _OPERATOR_NAMES_CACHE


def mentions_operator_name(user_text: str) -> bool:
    text = _normalize_hint(user_text)
    if not text:
        return False
    return any(name in text for name in known_operator_names())


_PERSON_LOOKUP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:群里的?|本群的?)?(?P<target>[^，,。！？!?\s]{1,12}?)(?:是(?:谁|哪位))[吗嘛呀呐呢]?$"),
    re.compile(r"^(?:群里|本群)?(?:谁是|哪位是)(?P<target>[^，,。！？!?\s]{1,12})[吗嘛呀呐呢]?$"),
    re.compile(r"^(?:你)?(?:认不认识|认识不认识|认识)(?P<target>[^，,。！？!?\s]{1,12}?)(?:吗|嘛|么|呀|呐)?$"),
    re.compile(r"^(?:你知道|你了解)(?P<target>[^，,。！？!?\s]{1,12}?)(?:是谁|是哪位)(?:吗|嘛|么|呀|呐)?$"),
)
_NON_PERSON_LOOKUP_TARGETS = frozenset({
    "你",
    "我",
    "他",
    "她",
    "它",
    "这",
    "那",
    "这个",
    "那个",
    "这位",
    "那位",
    "这里",
    "那里",
    "图里",
    "图中",
    "图片",
    "上图",
    "上面",
    "前面",
    "刚才",
    "自己",
    "主人",
    "群主",
    "管理员",
    "牛牛",
    "帕拉斯",
    "谁",
    "啥",
    "什么",
    "有人",
    "大家",
    "别人",
})
_NON_PERSON_TARGET_SUFFIXES = (
    "我",
    "你",
    "这",
    "那",
    "的图",
    "图片",
    "截图",
    "表情",
    "表情包",
    "声音",
    "歌",
    "电影",
    "角色",
    "干员",
)


def is_person_lookup_question(user_text: str) -> bool:
    """判断是否为带明确人名的群友查询问句（排除自指、识图、干员与指示代词）。"""
    raw = str(user_text or "").strip()
    if not raw or is_self_identity_question(raw):
        return False
    from pallas.product.llm.vision_content import user_message_has_vision_content

    if user_message_has_vision_content(raw):
        return False
    normalized = strip_bot_call_prefix(normalize_identity_user_text(raw))
    if not normalized or "主人" in normalized:
        return False
    explicit_group = any(cue in normalized for cue in ("群里", "群友", "本群"))
    if not explicit_group and mentions_operator_name(raw):
        return False
    for pattern in _PERSON_LOOKUP_PATTERNS:
        match = pattern.fullmatch(normalized)
        if match is None:
            continue
        target = str(match.group("target") or "").strip("啊呀呢的")
        if not target or target in _NON_PERSON_LOOKUP_TARGETS:
            return False
        if target.endswith(_NON_PERSON_TARGET_SUFFIXES):
            return False
        return True
    return False


_SOCIAL_HINTS = (
    "你主人",
    "@主人",
    "叫主人",
    "主人出来",
    "喊主人",
    "主人的",
    "你的主人",
    "主人是谁",
    "谁是主人",
    "主人呢",
    "主人是",
    "群里有没有",
    "有没有人叫",
    "找一下",
    "喊一下",
    "@一下",
    "叫一下",
    "是谁在群里",
)

# 工具 spec 可带这些域做分类，但 selective 命中时不得单独用它们拉全仓命令工具
_SELECTIVE_DOMAIN_EXCLUDE = frozenset({"command", "meta"})


def selective_domains(domains: frozenset[str] | set[str]) -> frozenset[str]:
    out: set[str] = set()
    for raw in domains:
        name = str(raw).strip()
        if name and name not in _SELECTIVE_DOMAIN_EXCLUDE:
            out.add(name)
    return frozenset(out)


_COMMAND_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("画", "绘制", "抽卡", "来张", "画一张", "画个"), "draw"),
    (("忘掉", "清空", "clear", "忘了吧"), "llm_chat"),
    (("喝酒", "干杯", "继续喝", "醉酒", "醒一醒", "别喝了", "醒酒", "喝一杯", "再喝", "来杯酒", "灌酒"), "drink"),
    (
        (
            "帮助",
            "有哪些功能",
            "有什么功能",
            "有啥功能",
            "功能列表",
            "牛牛帮助",
            "功能说明",
            "怎么用",
            "使用说明",
        ),
        "help",
    ),
    (
        (
            "唱歌",
            "唱一首",
            "翻唱",
            "点歌",
            "继续唱",
            "接着唱",
            "什么歌",
            "哪首歌",
            "音乐",
            "放歌",
            "放首歌",
            "来一首",
            "听歌",
            "播歌",
            "播放歌曲",
            "来首歌",
        ),
        "sing",
    ),
    (("轮盘", "开枪", "救一下", "补一枪"), "roulette"),
    (("做梦", "醒梦", "说梦话"), "dream"),
    (("决斗", "八角笼", "对战"), "duel"),
    (("卧底", "发身份", "牛牛局势"), "who_is_spy"),
    (("塔罗", "占卜", "抽牌"), "arcana"),
    (("赞我", "点赞"), "interact"),
    (("表情", "meme", "表情包", "做表情"), "memes"),
    (
        (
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
            "搜表情",
            "搜个表情",
            "找表情",
            "找个表情",
            "收藏表情",
            "收藏这个表情",
            "表情库",
        ),
        "sticker",
    ),
    (("报数", "出列"), "bot_status"),
    (("maa", "长草", "公招", "基建"), "maa"),
    (("额度", "爱发电", "画画次数"), "afdian"),
    (("现在几点", "当前时间", "现在时间", "几点了", "北京时间"), "time"),
    (("找工具", "搜工具", "有什么工具", "能调什么"), "tools"),
    (("记住", "记得吗", "以前说过", "群里旧事", "查记忆"), "memory"),
    (
        (
            "搜一下",
            "搜索一下",
            "帮我搜",
            "帮我搜索",
            "联网搜",
            "网上搜",
            "上网搜",
            "百度一下",
            "google一下",
            "谷歌一下",
            "查网页",
            "搜网页",
        ),
        "web",
    ),
)


def _normalize_hint(raw: str) -> str:
    return (raw or "").strip().lower()


def _text_has_hint(text: str, hint: str) -> bool:
    needle = _normalize_hint(hint)
    return bool(needle) and needle in text


def domains_from_registered_tool_hints(user_text: str) -> frozenset[str]:
    """从已注册工具的 hints（含 WebUI 覆写）推断域。"""
    text = _normalize_hint(user_text)
    if not text:
        return frozenset()
    from pallas.product.llm.tools.overrides import effective_tool_hints
    from pallas.product.llm.tools.registry import list_registered_tools

    domains: set[str] = set()
    for spec in list_registered_tools():
        hints = effective_tool_hints(spec)
        if not hints:
            continue
        if any(_text_has_hint(text, hint) for hint in hints):
            domains.update(selective_domains(frozenset(str(d).strip() for d in spec.domains if str(d).strip())))
    return frozenset(domains)


def deferred_tools_matched_by_hints(user_text: str) -> frozenset[str]:
    """visibility=deferred（含覆写）且自身 hints 命中的工具名。"""
    text = _normalize_hint(user_text)
    if not text:
        return frozenset()
    from pallas.product.llm.tools.overrides import effective_tool_hints, effective_tool_visibility
    from pallas.product.llm.tools.registry import list_registered_tools

    names: set[str] = set()
    for spec in list_registered_tools():
        if effective_tool_visibility(spec) != "deferred":
            continue
        hints = effective_tool_hints(spec)
        if hints and any(_text_has_hint(text, hint) for hint in hints):
            names.add(spec.name)
    return frozenset(names)


def infer_tool_domains(user_text: str) -> frozenset[str]:
    text = _normalize_hint(user_text)
    if not text:
        return frozenset()
    from pallas.product.llm.vision_content import user_message_has_vision_content

    # 带图的识图提问应交给模型视觉理解，不要按文本里的「是谁/表情包」等
    # 语境词注入方舟算子 / 命令工具域，避免纯识图被误路由。
    if user_message_has_vision_content(user_text):
        return frozenset()
    domains: set[str] = set()
    if any(hint.lower() in text for hint in _ARKNIGHTS_HINTS):
        domains.add("arknights")
    if any(hint.lower() in text for hint in _PRTS_HINTS):
        domains.add("prts")
    elif any(hint.lower() in text for hint in _PRTS_DOMAIN_HINTS) and any(hint in text for hint in _PRTS_TASK_HINTS):
        domains.add("prts")
    from pallas.product.llm.tools.external import external_llm_domains_for_text

    domains.update(external_llm_domains_for_text(user_text))
    person_lookup = is_person_lookup_question(user_text)
    if any(hint in text for hint in _OPERATOR_LOOKUP_HINTS):
        if (
            not is_self_identity_question(user_text)
            and not person_lookup
            and ("arknights" in domains or mentions_operator_name(user_text))
        ):
            domains.add("arknights")
    if any(hint in text for hint in _SOCIAL_HINTS):
        domains.add("social")
    if person_lookup:
        domains.update({"social", "person"})
    recognition_question = is_recognition_question(user_text)
    for hints, domain in _COMMAND_HINTS:
        if domain == "memes" and recognition_question:
            # 「这个表情包是什么」是识别问句，别注入生成类 memes 域，让 LLM 直接回答
            continue
        if any(hint in text for hint in hints):
            domains.add(domain)
    domains.update(domains_from_structure(user_text))
    # 插件 hints / 描述打分不进硬域：留给 soft_recall 做工具级 top-N，避免弱说法灌整域。
    return selective_domains(domains)
