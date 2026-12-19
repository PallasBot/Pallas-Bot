"""账号级处事风格：只为 direct chat 提供稳定且有界的约束。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from .prompt_guard import sanitize_prompt_literal, wrap_stats_block

if TYPE_CHECKING:
    from .account_profile import AccountPersonaProfile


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
    """有明确设定时以账号配置为准，否则只取最突出的一个倾向。"""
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
        return wrap_stats_block("disposition", "你自己的倾向，仅在相关时体现。" + "；".join(lines))

    tendencies = (
        (account.energy, "喜欢凑热闹", "喜欢安静"),
        (account.warmth, "很惦记朋友在意的事", "关心人也不爱说肉麻话"),
        (account.mischief, "爱留意事情里好笑的反差", "更爱直说自己的看法"),
        (account.restraint, "不爱把话说满", "喜欢什么就直说"),
    )
    value, positive, negative = max(tendencies, key=lambda item: abs(item[0]))
    if abs(value) < 0.1:
        return ""
    return f"你平时{positive if value > 0 else negative}。"
