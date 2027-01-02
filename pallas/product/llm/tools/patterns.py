"""多域结构召回：动词+量词等口语结构 → tool domain。"""

from __future__ import annotations

import re

_ADDRESS = r"^\s*(?:牛牛|你)?[，,\s]*(?:能不能|能|可以|请)?(?:给我|帮我)?"
_REQUEST_PREFIX = re.compile(_ADDRESS + r"\s*")
_CAPABILITY_QUESTION = re.compile(
    r"^\s*(?:牛牛[，,\s]*)?(?:你)?(?:(?:会不会|有没有能力)|(?:会|支持|擅长).{1,36}(?:吗|么|嘛|[?？])\s*[?？。!！]*$)"
)
_NEGATED_ACTION = re.compile(_ADDRESS + r"(?:别(?!人)|不要|不用|不需要|禁止)")
_WEATHER_QUESTION = re.compile(
    r"(?:要|用不用|该不该|得)带伞|带伞[吗么？?]|(?:会不会|会|要)下雨|天气(?:预报|如何|怎么样|[?？]|$)"
)
_NEXT_REQUEST = re.compile(r"(?:[，,；;]\s*(?:再|然后|顺便|并且|并)|然后再?|顺便)\s*(.+)")


def next_request(text: str) -> str:
    match = _NEXT_REQUEST.search(text)
    return match[1] if match else ""


def is_capability_question(text: str) -> bool:
    return bool(_CAPABILITY_QUESTION.match(text))


def negates_action(text: str) -> bool:
    return bool(_NEGATED_ACTION.match(text))


def is_direct_request(text: str, hints: frozenset[str]) -> bool:
    normalized = text.lower().strip(" 。！!~～")
    body = _REQUEST_PREFIX.sub("", normalized)
    return any(hint.lower() in {normalized, body, body.removesuffix("一下")} for hint in hints if len(hint) >= 2)


def asks_about_weather(text: str) -> bool:
    return bool(_WEATHER_QUESTION.search(text)) or (
        "天气" in text and any(word in text for word in ("今天", "明天", "后天", "查", "搜"))
    )


# 只为明确头像请求保留目标，不把「给我画一只猫」误当作头像改图。
_DRAW_RECIPIENT = r"(?P<owner>我自己|你自己|自己|牛牛|我|你)"
_DRAW_POLITE_PREFIX = (
    r"^\s*(?:牛牛画画\s*)?(?:牛牛[，,\s]*)?(?:能不能|可以|能|请|麻烦)?\s*"
    r"(?:画(?:一下)?\s*)?"
)
_DRAW_AVATAR_EXPLICIT = re.compile(rf"{_DRAW_POLITE_PREFIX}(?:给|把|用|拿|将|帮)?\s*{_DRAW_RECIPIENT}(?:的)?头像")
_DRAW_AVATAR_DECORATION = re.compile(
    rf"{_DRAW_POLITE_PREFIX}给\s*{_DRAW_RECIPIENT}\s*(?:"
    r"戴|加上|添加|换上|换个|换成|改成|改个|贴上|装上|穿上|P上|p上|"
    r"画(?:上|个|一个|一顶|顶|一副|副|一条|条|一对|对)?\s*"
    r"(?:圣诞帽|帽子|帽|眼镜|墨镜|围巾|口罩|耳环|头饰|发饰|皇冠|王冠|蝴蝶结|"
    r"发型|胡子|领结|领带|衣服|外套)"
    r"(?=\s*(?:吧|呀|啊|嘛|啦|呗|哦|好吗|可以吗)?\s*(?:$|[，,。！？!?；;~～])))"
)


def draw_avatar_owner(text: str) -> str | None:
    match = _DRAW_AVATAR_EXPLICIT.match(text) or _DRAW_AVATAR_DECORATION.match(text)
    if match is None:
        return None
    return "bot" if match.group("owner") in {"你", "你自己", "牛牛"} else "sender"


_SING_VERB = r"唱\s*一?\s*[个首]"
RANDOM_SING = re.compile(
    r"^\s*(?:那)?(?:牛牛[，,\s]*)?你?(?:能不能|可以|请)?(?:给我|帮我)?"
    r"(?:随机|随便)唱(?:一?[首个])?歌?(?:给我听|听听)?[吧呀啊呗]?"
    r"(?:[，,\s]*(?:用|发)语音)?[。！!~～\s]*$"
)
_SING_TITLE = r"唱(?!歌|得|的|过|了|不|完|错|什么|哪|怎么|起来|出来|给|到|着|功|片|腔|法|戏|跳)(?=\S{2})"
SING_REQUEST = re.compile(_ADDRESS + rf"(?:{_SING_VERB}|{_SING_TITLE})")
MEDIA_REQUESTS = {
    "sing.sing": re.compile(_ADDRESS + rf"(?:{_SING_VERB}|翻唱|唱歌)|^牛牛{_SING_TITLE}"),
    "sing.request_song": re.compile(_ADDRESS + r"(?:点歌|放歌|放首|播放|点一首|播一首)"),
    "draw.image": re.compile(
        _ADDRESS + r"(?:给(?:你自己|我自己|你|牛牛|自己))?\s*(?:画一?[张个幅]|画图|画画|绘制|生图)"
    ),
}
_MEDIA_STOP = re.compile(_ADDRESS + r"(?:别|不要|不用|停止|取消)(?:再)?(翻唱|唱|点歌|放歌|播放|画|绘制|生图)")


def media_request_argument(name: str, text: str) -> str | None:
    """None 表示意图不明确，空串表示已提出请求但未给参数。"""
    if name == "sing.sing" and RANDOM_SING.fullmatch(text):
        return ""
    match = MEDIA_REQUESTS[name].match(text)
    if not match:
        return None
    argument = text[match.end() :].strip()
    if argument.startswith(("怎么", "如何", "为什么")) or argument.endswith(("吗", "么", "?", "？")):
        return None
    return argument


def restore_song_qualifier(text: str, args: dict) -> dict:
    """只补回紧贴歌名的音色或版本，避免把整句请求拼进点歌命令。"""
    song = args.get("song")
    if not isinstance(song, str) or not song.strip():
        return args
    query = (media_request_argument("sing.request_song", text) or "").rstrip("。！!")
    prefix = query.removesuffix(song)
    if prefix != query and re.fullmatch(r"[\w·-]{1,20}(?:音|版|版本)\s*", prefix):
        return {**args, "song": query}
    return args


def stopped_media_domain(text: str) -> str:
    match = _MEDIA_STOP.match(text)
    if not match:
        return ""
    return "draw" if match[1] in {"画", "绘制", "生图"} else "sing"


# (regex, domain)；用 search，不要求整句匹配
# 原则：匹配「怎么说」的祈使结构，不写死具体作品/模板名（如某张举牌）。
_STRUCTURE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # 点歌/放歌：放首铁花飞、来一首、播一下歌
    (re.compile(r"(放|来|播|唱|点|整)\s*一?\s*首"), "sing"),
    (SING_REQUEST, "sing"),
    (RANDOM_SING, "sing"),
    (re.compile(r"(放|播|听)\s*一?\s*(下|个)?\s*.{0,16}?(歌|曲)"), "sing"),
    # 喝酒：来杯、干一杯（醒酒仍走关键词）
    (re.compile(r"(来|干|喝)\s*一?\s*(杯|口|瓶)"), "drink"),
    # 画画：来张、画一幅、牛牛画个猫、给你画个圣诞帽
    (MEDIA_REQUESTS["draw.image"], "draw"),
    (re.compile(r"(来|画|抽)\s*一?\s*(张|幅)"), "draw"),
    (re.compile(r"牛牛\s*.{0,8}?画\s*一?\s*(个|张|幅)?"), "draw"),
    # 帮助：怎么用、如何玩
    (re.compile(r"(怎么|如何)\s*.{0,8}?(用|玩|开)"), "help"),
    # 轮盘
    (re.compile(r"(开|玩|来)\s*一?\s*(把|局)?\s*.{0,6}?轮盘"), "roulette"),
    (re.compile(r"(开|补)\s*一?\s*枪"), "roulette"),
    # 决斗
    (re.compile(r"(来|开)\s*一?\s*(场|局)?\s*.{0,6}?决斗"), "duel"),
    # 做梦（须在「牛牛做个」之前，避免与表情祈使抢）
    (re.compile(r"(做|说)\s*一?\s*(个|场)?\s*.{0,4}?梦"), "dream"),
    # 卧底
    (re.compile(r"(开|玩|来)\s*一?\s*(局|把)?\s*.{0,6}?卧底"), "who_is_spy"),
    # 占卜
    (re.compile(r"(抽|来)\s*一?\s*(张|副)?\s*.{0,4}?(牌|塔罗)"), "arcana"),
    # 表情：句末带表情/meme；或点名后「做个/来个…」（模板名多变，不写死）
    (re.compile(r"(做|来)\s*一?\s*(个|张)?\s*.{0,12}?(表情|meme|表情包)"), "memes"),
    (re.compile(r"牛牛\s*.{0,8}?(做|来)\s*一?\s*(个|张)"), "memes"),
    # 发表情：发/贴/甩/丢一张现成表情包，走表情库而不是制作
    (re.compile(r"(发|贴|甩|丢|扔)\s*一?\s*(张|个)?\s*.{0,8}?(表情|表情包|meme)"), "sticker"),
    # 记忆（builtin）
    (re.compile(r"(记|记住|忘掉|回忆)\s*.{0,12}?(事|说过|以前)"), "memory"),
    # 找工具
    (re.compile(r"(有|能)\s*.{0,6}?(什么|哪些)\s*.{0,6}?工具"), "tools"),
    # 群内社交：把主人@出来、群里找人、喊一下某成员
    (re.compile(r"(?:你|我)?的?主人.{0,6}?[@出来叫喊]"), "social"),
    (re.compile(r"(?:群里有|有没有|帮我找|找一下|喊一下|@一下|叫一下).{0,10}?(?:人|成员|朋友)"), "social"),
    (re.compile(r"(?:叫|喊|找|@)[^\s@，,。！!？?：:;；]{0,16}?(?:出来|来一下|一下|过来|上场|上麦)"), "social"),
    # 裸网页链接：优先召回 web.fetch / web 域，排除 CQ 码内属性 url=
    (re.compile(r"(?<!url=)https?://\S+"), "web"),
)


def domains_from_structure(user_text: str) -> frozenset[str]:
    text = (user_text or "").strip().lower()
    if not text:
        return frozenset()
    hits: set[str] = set()
    for pattern, domain in _STRUCTURE_PATTERNS:
        if pattern.search(text):
            hits.add(domain)
    return frozenset(hits)
