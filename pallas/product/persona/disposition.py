"""账号级处事风格：只为 direct chat 提供稳定且有界的约束。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from .prompt_guard import sanitize_prompt_literal, wrap_stats_block

if TYPE_CHECKING:
    from .account_profile import AccountPersonaProfile


DISPOSITION_GUIDANCE = (
    "话题相关、几种回应都合适时，让这些倾向影响你的选择、态度和优先关注的细节。"
    "以当前话题、对方的明确需求和事实为先，自然体现即可，无需复述设定或套用固定说法。"
)


class PersonaDisposition(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")

    version: int = Field(default=1, ge=1, le=16)
    approach: str = ""
    initiative: str = ""
    conflict: str = ""
    do: list[str] = Field(default_factory=list)
    dont: list[str] = Field(default_factory=list)


def normalize_disposition_lines(raw: object, *, limit: int = 4, max_len: int = 80) -> list[str]:
    if not isinstance(raw, list):
        return []
    lines: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = sanitize_prompt_literal(str(item or ""), max_len=max_len)
        if not text or text.casefold() in seen:
            continue
        seen.add(text.casefold())
        lines.append(text)
        if len(lines) >= limit:
            break
    return lines


def resolve_persona_disposition(bot_persona: dict[str, Any] | None) -> PersonaDisposition:
    raw = bot_persona.get("disposition") if isinstance(bot_persona, dict) else None
    if not isinstance(raw, dict):
        return PersonaDisposition()
    try:
        return PersonaDisposition(
            version=raw.get("version", 1),
            approach=sanitize_prompt_literal(str(raw.get("approach") or ""), max_len=120),
            initiative=sanitize_prompt_literal(str(raw.get("initiative") or ""), max_len=120),
            conflict=sanitize_prompt_literal(str(raw.get("conflict") or ""), max_len=120),
            do=normalize_disposition_lines(raw.get("do")),
            dont=normalize_disposition_lines(raw.get("dont")),
        )
    except (TypeError, ValueError):
        return PersonaDisposition()


def chat_disposition_prompt(bot_persona: dict[str, Any] | None, account: AccountPersonaProfile) -> str:
    """有明确设定时以账号配置为准，否则最多取两个明显倾向。"""
    from pallas.product.llm.message_guard import contains_likely_prompt_injection

    style = resolve_persona_disposition(bot_persona)
    fields = [
        ("偏好", style.approach),
        ("参与方式", style.initiative),
        ("有分歧时", style.conflict),
        *(("倾向", item) for item in style.do),
        *(("避免", item) for item in style.dont),
    ]
    lines = [
        f"{label}：{value}"
        for label, value in fields
        if value and "<<" not in value and not contains_likely_prompt_injection(value)
    ]
    if lines:
        return wrap_stats_block("disposition", DISPOSITION_GUIDANCE + "；".join(lines))

    tendencies = (
        (
            account.warmth,
            "先回应对方为此付出的心思或当下的感受，少评论事情的戏剧性",
            "把注意力放在事情最出人意料的细节上，不急着安慰或鼓励",
        ),
        (account.mischief, "轻松时从意外的角度接梗，拿事情开玩笑", "认真接对方的话，即使有现成的梗也不急着抖包袱"),
        (account.restraint, "有疑点就保留判断，给对方留下补充的空间", "有依据时先亮明自己的喜恶和立场"),
    )
    strongest = sorted(tendencies, key=lambda item: abs(item[0]), reverse=True)
    # 参与意愿影响是否延伸话题，不抢占回应角度。
    active = abs(account.energy) >= max(0.1, abs(strongest[1][0]))
    strongest = strongest[:1] if active else strongest[:2]
    traits = [positive if value > 0 else negative for value, positive, negative in strongest if abs(value) >= 0.1]
    if not traits and not active:
        return ""
    focus = "【你习惯怎样接话】"
    if traits:
        focus += f"{traits[0]}。"
    if len(traits) > 1:
        focus += f"同样合适时，{traits[1]}。"
    if active:
        focus += "有新话头时愿意多聊一句。" if account.energy > 0 else "说完自己的反应就停。"
    return (
        focus
        + "只选一个切入点，尊重事实和对方的明确需求。"
        + "不要为了显得有性格而硬加玩笑，也不要把对方的经历改成自己的经历。"
        + "涉及看法时，给出一个你愿意承担的明确判断，不要只用中性复述。"
    )
