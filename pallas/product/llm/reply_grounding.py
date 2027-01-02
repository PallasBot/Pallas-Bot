"""按本轮实际输入检查可见回复中的看图、查证和纠错声明。"""

from __future__ import annotations

import re
from dataclasses import dataclass

VISION_INPUTS = frozenset({"native", "description", "unavailable"})
GROUNDING_INSTRUCTION = "只有本轮查到相关资料才说查过。对方纠正时重新看依据，拿不准就直说，别硬撑或盲从。"
GROUNDING_RETRIES = {
    "unsupported_personal_event": (
        "图中事件没有依据归到你身上。把 self_event_claim 设为 false，"
        "直接谈图中事件或对方感受，不要把事件说成自己遇到或用反问来认领。"
    ),
    "vision_unavailable_claim": "这次没能看到图片。直说看不到，不猜画面、人物或图中文字。",
    "vision_description_as_seen": "你只有图片的文字转述。按转述回答，别声称亲眼看到原图。",
    "dismissed_correction": "对方在纠正上一轮。重新核对依据，撤回没把握的判断，不要强辩或直接照认。",
    "unverified_image_claim": "只说图中可见的内容。图片出处、真伪和图中说法是否属实要分开，没依据别定性。",
    "unsupported_lookup_claim": "本轮没有相应的查询依据。别声称查过或得到官方证实，只说有把握的部分。",
}
GROUNDING_FALLBACKS = {
    "unsupported_personal_event": "只凭这张图看不出和我有关。",
    "vision_unavailable_claim": "这张图我没看到。",
    "vision_description_as_seen": "我只有描述，没看到原图。",
    "dismissed_correction": "刚才说得太满了。",
    "unverified_image_claim": "光看图还没法确认。",
    "unsupported_lookup_claim": "这点我还没核实。",
}


@dataclass(frozen=True, slots=True)
class ReplyEvidence:
    vision_input: str = ""
    # None 没有完成对应查询，False 完成但没有可用资料，True 有结果。
    query_evidence: bool | None = None
    web_evidence: bool | None = None
    has_previous_reply: bool = False

    @classmethod
    def from_trace(cls, trace: object, *, has_previous_reply: bool = False) -> ReplyEvidence:
        data = trace if isinstance(trace, dict) else {}
        vision = data.get("vision_input")
        query = data.get("query_evidence")
        web = data.get("web_evidence")
        return cls(
            vision_input=vision if isinstance(vision, str) and vision in VISION_INPUTS else "",
            query_evidence=query if isinstance(query, bool) else None,
            web_evidence=web if isinstance(web, bool) else None,
            has_previous_reply=has_previous_reply,
        )

    def to_trace(self) -> dict[str, object]:
        return {
            **({"vision_input": self.vision_input} if self.vision_input else {}),
            **({"query_evidence": self.query_evidence} if self.query_evidence is not None else {}),
            **({"web_evidence": self.web_evidence} if self.web_evidence is not None else {}),
        }


_QUOTED_RE = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"')
_CLAUSE_RE = re.compile(r"[，,。！!；;\n]+|(?<=[?？])")
_REPORTED_RE = re.compile(r"^(?:(?:按|据|听|照|根据)?你(?:刚才)?(?:说|提到|描述)|有人说|据说|原话是)")
_UNCERTAIN_RE = re.compile(
    r"(?<!不)可能|像是|看着像|看起来像|似乎|也许|大概|怀疑|不敢|不能|没法|无法|不确定|不知道|不好说|未必|不一定|假如|如果"
)
_SAW_IMAGE_RE = re.compile(
    r"^(?:我(?:这边)?)?(?:刚刚?|刚才|亲眼|确实|已经)?看(?:见|到|过|清)了?"
    r"(?:$|(?:的是)?(?:这张|(?:你发的)?(?:原图|图|照片|截图)|画面|一[只个张]))"
    r"(?!的?(?:文字)?(?:描述|转述|说明))"
)
_IMAGE_DETAIL_RE = re.compile(
    r"^(?:(?:这张|这幅)?(?:图片?[里中上]|画面[里中]|截图[里中上]|照片[里中上]|这张图|[左右][上下]角)面?"
    r"(?:能看到|有|是|写|显示|画|印|拍|看起来)|这是(?:一张|一幅)(?:新闻)?(?:截图|照片|图片))"
)
_IMAGE_VERDICT_RE = re.compile(
    r"(?:这张(?:截图|照片|图片|图)?|这图|这幅图|原图|该图|这幅画|图源)"
    r"(?:明显|肯定|绝对|一定|确实|百分之百|就|只能|根本|显然|其实|本来)?"
    r"(?:(?:是|算)(?:一张|个)?(?:恶搞|梗图|假图|伪造|合成|后期|[Pp]的|[Pp]过|AI生成|官方(?:发|原图|发布)|"
    r"[真假]的(?=$|[啊呀吧呢]))|来自|出自|一眼假)|"
    r"(?:这是|明显是|肯定是|只能算)(?:一张|个)?(?:恶搞图|伪造的截图|合成图|后期制作的梗图)"
)
_IMPLICIT_VERDICT_RE = re.compile(
    r"^(?:一眼假|(?:这|明显|肯定|绝对|就)是(?:[Pp]的|[Pp]图|伪造的|合成的|AI生成的|[真假]的(?=$|[啊呀吧呢])))"
)
_LOOKUP_RE = re.compile(
    r"^(?:我(?:这边)?(?:也|又)?)?(?:刚刚?|已(?:经)?|刚才)?(?:上网|联网|在网上|在官网|去|帮你)?"
    r"(?:查(?:询|证)?|搜(?:索)?|核实|核对)(?:过|到|了)(?!什么|哪些|哪儿|哪里|最后|底)|^经(?:过)?(?:查证|核实)"
)
_EMPTY_LOOKUP_RE = re.compile(r"(?:再|也|但|还是|却|结果|一下|下|了)*(?:没(?:有)?(?:查|搜|找)到|没(?:有)?结果|查不到)")
_LOOKUP_SCOPE_RE = re.compile(r"(?:了)?(?:一下|下)?(?:官网|网页|网上|百度)?")
_WEB_RE = re.compile(r"上网|联网|网上|网页|官网|百度|新闻|最新公告|官方公告")
_WEB_CONFIRMATION_RE = re.compile(
    r"(?:最新公告|官方公告|官网|官方)(?:已经|已|刚刚?)?(?:证实|确认了|辟谣了|明确表示)|"
    r"(?:根据|据)(?:最新官方公告|官网最新消息)|(?:网页|搜索)结果显示|"
    r"官网(?:上|里)?(?:写|说明|指出|显示|声明|注明|提到|标明|称)"
)
_CITED_SOURCE_RE = re.compile(
    r"(?:官网|公告|报道|原文|发布方|资料|记录)(?:上|里|中|明确)?(?:写|说明|指出|显示|辟谣|声明|证实|注明|提到|标明|称)|"
    r"(?:根据|对照|据)(?:官网|官方公告|原文|发布方)"
)
_SOURCE_PREFIX_RE = re.compile(r"((?:根据|对照|据)(?:官网|官方公告|原文|发布方的(?:公告|原文)))[，,]")
CORRECTION_RE = re.compile(
    r"你(?:刚才|之前|这次)?(?:说|看|认|弄|搞|记|理解)?错了|你(?:刚才)?说的?不对|不是这个意思|"
    r"你(?:的)?数据有问题|不是(?:梗图|恶搞|假图|[Pp]的)|没(?:有)?玩梗"
)
_INSISTENCE_RE = re.compile(
    r"我(?:刚才|之前|肯定|绝对)?没(?:有)?(?:说|看|认|弄|搞|记|理解)错(?!的话)|我(?:绝对|肯定)?不可能错|"
    r"我还是坚持|我说的就是对的|(?:是你|你自己)(?:说|看|认|弄|搞|记|理解)错了"
)


def reply_clauses(text: str) -> list[str]:
    if text.startswith(("{", "[", "```")):
        from pallas.product.llm.structured_reply import normalize_model_reply

        text = normalize_model_reply(text)
    text = _SOURCE_PREFIX_RE.sub(r"\1 ", _QUOTED_RE.sub("", text))
    return [
        clause
        for part in _CLAUSE_RE.split(text)
        if (clause := part.strip()) and not clause.endswith(("?", "？", "吗")) and not _REPORTED_RE.search(clause)
    ]


def unsupported_lookup(clauses: list[str], evidence: ReplyEvidence) -> bool:
    if evidence.web_evidence:
        return False
    for index, clause in enumerate(clauses):
        if _WEB_CONFIRMATION_RE.search(clause) and not _UNCERTAIN_RE.search(clause):
            return True
        lookup = _LOOKUP_RE.match(clause)
        if not lookup:
            continue
        result = evidence.web_evidence if _WEB_RE.search(clause) else evidence.query_evidence
        if result is False and not lookup[0].endswith("到"):
            # 允许「我查了下，没找到」，但不能用后面无关的否定句掩盖查证声明。
            tail = clause[lookup.end() :]
            following = clauses[index + 1] if index + 1 < len(clauses) else ""
            if _EMPTY_LOOKUP_RE.match(tail) or (_LOOKUP_SCOPE_RE.fullmatch(tail) and _EMPTY_LOOKUP_RE.match(following)):
                continue
        if not result:
            return True
    return False


def grounding_rule_ids(text: str, current: str, evidence: ReplyEvidence) -> list[str]:
    clauses = reply_clauses(text)
    # 「可能是截图，但这张图肯定是假的」不能被前半句的保留意见豁免。
    assertions = [part for part in clauses if not _UNCERTAIN_RE.search(part)]
    cited = any(_CITED_SOURCE_RE.search(part) for part in assertions)
    image_claim = any(
        (_IMAGE_VERDICT_RE.search(part) or (evidence.vision_input and _IMPLICIT_VERDICT_RE.match(part)))
        and not (evidence.web_evidence and _CITED_SOURCE_RE.search(part))
        for part in assertions
    )
    rules = []
    seen = any(_SAW_IMAGE_RE.search(part) for part in clauses)
    if evidence.vision_input == "unavailable" and (
        seen or image_claim or any(_IMAGE_DETAIL_RE.match(part) for part in assertions)
    ):
        rules.append("vision_unavailable_claim")
    elif evidence.vision_input == "description" and seen:
        rules.append("vision_description_as_seen")
    if evidence.has_previous_reply and CORRECTION_RE.search(current):
        supported = cited and (evidence.query_evidence or evidence.web_evidence)
        if image_claim or (not supported and any(_INSISTENCE_RE.search(part) for part in assertions)):
            rules.append("dismissed_correction")
    if image_claim:
        rules.append("unverified_image_claim")
    if unsupported_lookup(clauses, evidence):
        rules.append("unsupported_lookup_claim")
    return rules
