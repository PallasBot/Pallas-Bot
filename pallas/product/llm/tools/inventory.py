"""盘点意图：口语触发 + 查询类工具判定。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.discovery import TOOLS_FIND_NAME

if TYPE_CHECKING:
    from nonebot.adapters import Bot, Event

    from pallas.product.llm.tools.registry import LlmToolSpec

_QUERY_NAME_ACTIONS = frozenset({"list", "search", "info", "find", "catalog", "keys"})

_ABILITY_PHRASES = (
    "都会啥",
    "都会哪些",
    "会哪些",
    "会啥",
    "你会啥",
    "你会哪些",
    "能做什么",
    "能做啥",
    "都能啥",
    "都能做什么",
    "有什么功能",
    "有哪些功能",
    "有啥功能",
    "功能列表",
    "功能清单",
)
_INVENTORY_PHRASES = (*_ABILITY_PHRASES, "有哪些", "有啥", "有没有", "有么", "之类", "列表", "清单", "目录")
_OVERVIEW = re.compile(r"(?:牛牛[，, ]*)?你?(?:都)?(?:" + "|".join(_ABILITY_PHRASES) + r")[呀呢啊吗？?！!。]*")
_PUBLIC_LABELS = {
    "web.search": "联网搜索",
    "arknights.operator.get": "明日方舟干员查询",
    "prts.search": "剧情检索",
    "sticker.send": "发表情包",
    "time.now": "时间查询",
    "task.list": "查看提醒",
}


def is_inventory_intent(user_text: str) -> bool:
    text = (user_text or "").strip().lower()
    if not text:
        return False
    return any(phrase in text for phrase in _INVENTORY_PHRASES)


async def capability_summary(text: str, bot: Bot, event: Event) -> list[str]:
    """只向明确询问能力的群友展示公开名称，不拼接命令模板或工具描述。"""
    if not _OVERVIEW.fullmatch(text.strip()) or not (group_id := getattr(event, "group_id", None)):
        return []
    from pallas.product.llm.tools.discovery import discovery_candidates
    from pallas.product.llm.tools.overrides import effective_tool_visibility
    from pallas.product.llm.tools.registry import LlmToolSource

    labels: list[str] = []
    command_checks = 0
    for spec in discovery_candidates(None):
        if not spec.visible_in_ui or effective_tool_visibility(spec) != "visible":
            continue
        label = ""
        if spec.source == LlmToolSource.BUILTIN:
            label = _PUBLIC_LABELS.get(spec.name, "")
        elif spec.source == LlmToolSource.PLUGIN_COMMAND and spec.plugin_name and spec.command_id:
            label = spec.plugin_title.strip()[:24]
            if not label or label in labels or command_checks >= 16:
                continue
            command_checks += 1
            try:
                from packages.help.plugin_manager import is_plugin_disabled_for_help_display
                from pallas.core.perm import satisfies_command_permission

                if await is_plugin_disabled_for_help_display(
                    spec.plugin_name, group_id, int(bot.self_id), bot=bot, event=event
                ) or not await satisfies_command_permission(bot, event, spec.command_id):
                    continue
            except Exception:
                continue
        if label and label not in labels:
            labels.append(label)
        if len(labels) >= 16:
            break
    return labels


def tool_name_action(name: str) -> str:
    raw = str(name or "").strip()
    if not raw:
        return ""
    return raw.rsplit(".", 1)[-1].strip().lower()


def is_query_tool(spec: LlmToolSpec) -> bool:
    if ToolCapability.SIDE_EFFECTING in spec.capabilities:
        return False
    if spec.name == TOOLS_FIND_NAME:
        return True
    caps = spec.capabilities or frozenset()
    if ToolCapability.READ_ONLY.value in caps:
        return True
    return tool_name_action(spec.name) in _QUERY_NAME_ACTIONS


def is_query_tool_name(name: str) -> bool:
    raw = str(name or "").strip()
    if raw == TOOLS_FIND_NAME:
        return True
    return tool_name_action(raw) in _QUERY_NAME_ACTIONS


def merge_inventory_overlay_specs(
    base_specs: list[LlmToolSpec] | tuple[LlmToolSpec, ...],
    *,
    user_text: str,
    domains: frozenset[str] | None,
    soft_recall_min_score: int = 6,
    soft_recall_max_candidates: int = 3,
) -> list[LlmToolSpec]:
    """盘点意图：确保 tools.find；硬域内查询类忽略 deferred；无硬域则查询类 soft-recall。"""
    from pallas.product.llm.tools.registry import iter_eligible_tool_specs
    from pallas.product.llm.tools.soft_recall import select_soft_recall_hits

    by_name: dict[str, LlmToolSpec] = {spec.name: spec for spec in base_specs}
    for spec in iter_eligible_tool_specs():
        if spec.name == TOOLS_FIND_NAME:
            by_name[spec.name] = spec
            break
    if domains:
        for spec in iter_eligible_tool_specs(domains=domains):
            if is_query_tool(spec):
                by_name[spec.name] = spec
    else:
        query_pool = tuple(
            spec for spec in iter_eligible_tool_specs() if is_query_tool(spec) and spec.name != TOOLS_FIND_NAME
        )
        if query_pool:
            hits = select_soft_recall_hits(
                user_text,
                min_score=soft_recall_min_score,
                max_candidates=soft_recall_max_candidates,
                eligible_specs=query_pool,
            )
            for hit in hits:
                by_name[hit.spec.name] = hit.spec
    return list(by_name.values())
