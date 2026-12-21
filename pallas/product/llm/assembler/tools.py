"""Tool metadata assembly for LLM tasks."""

from __future__ import annotations

from typing import Any

from pallas.product.llm.kernel import plan_direct_chat_stages
from pallas.product.llm.tools import registry as tool_registry


def assemble_turn_tools(
    scope: tuple[int, int | None, int], text: str, *, source: object, is_to_me: bool
) -> tuple[dict[str, Any], bool]:
    """按当前发言者恢复补参状态，明确唤醒优先于旧草稿确认。"""
    from pallas.product.llm.tools.pending_args import (
        clear_pending_tool_draft_for_text,
        is_confirm_followup_text,
        pending_tool_draft,
    )
    from pallas.product.llm.tools.wake_consent import wake_request

    bot_id, group_id, user_id = scope
    clear_pending_tool_draft_for_text(*scope, text)
    pending = pending_tool_draft(*scope)
    wake = wake_request(source, group_id, user_id) if is_to_me else None
    metadata = assemble_tool_bundle(
        task="llm_chat",
        user_text=text,
        wake_tool=wake[0] if wake else None,
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
    )
    if metadata.get("tools_enabled"):
        if wake:
            metadata["wake_consent"] = {wake[0]: wake[1]}
        elif pending is not None and pending.requires_confirmation and is_confirm_followup_text(text):
            metadata["approval_consent"] = {pending.tool_name: dict(pending.arguments)}
    return metadata, pending is not None


def assemble_tool_bundle(
    *,
    task: str,
    user_text: str,
    tool_metadata: dict[str, Any] | None = None,
    bot_id: int | None = None,
    group_id: int | None = None,
    user_id: int | None = None,
    wake_tool: str | None = None,
) -> dict[str, Any]:
    metadata = (
        dict(tool_metadata)
        if tool_metadata is not None
        else tool_registry.tool_metadata_for_chat(
            task=task,
            user_text=user_text,
            bot_id=bot_id,
            group_id=group_id,
            user_id=user_id,
            wake_tool=wake_tool,
        )
    )
    if task == "llm_chat":
        metadata["agent_stage_plan"] = plan_direct_chat_stages(tools_enabled=bool(metadata.get("tools_enabled")))
        metadata["tool_schema_count"] = len(metadata.get("tool_schemas") or [])
    return metadata
