"""人物关系档案工具。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pallas.product.llm.memory.person_facts import (
    PersonFact,
    PersonFactCorrectionConflictError,
    correct_person_fact,
    list_person_facts,
    update_person_fact_status,
)
from pallas.product.llm.memory.relationship_store import retrieve_relationship_profile
from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.registry import LlmToolSpec, register_tool

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext


def _fact_view(fact: PersonFact) -> dict[str, Any]:
    return {
        "fact_id": fact.fact_id,
        "content": fact.content,
        "status": fact.status,
        "version": fact.version,
        "scope": fact.scope,
        "source": fact.source,
    }


def register_person_tools() -> None:
    base = frozenset({ToolCapability.REQUIRES_GROUP_CONTEXT.value})
    register_tool(
        LlmToolSpec(
            name="person.profile.query",
            description="查询群内某用户的人物档案：关系备注、好感度与稳定偏好（含 fact_id，可用于纠正）。",
            parameters={"type": "object", "properties": {"user_id": {"type": "integer"}}, "required": ["user_id"]},
            domains=frozenset({"person", "memory", "chat"}),
            handler=handle_person_profile_query,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}) | base,
            hints=frozenset({"人物档案", "他是谁", "她的资料", "关系怎么样", "喜欢什么", "person.profile.query"}),
            visibility="deferred",
        )
    )
    register_tool(
        LlmToolSpec(
            name="person.profile.correct",
            description="更正或标记群内用户的稳定人物事实。须先用 person.profile.query 取得 fact_id。",
            parameters={
                "type": "object",
                "properties": {
                    "fact_id": {"type": "string", "minLength": 1},
                    "content": {"type": "string", "minLength": 1, "maxLength": 240},
                    "status": {"type": "string", "enum": ["active", "frozen", "forgotten"]},
                    "user_id": {"type": "integer"},
                },
                "required": ["fact_id"],
                "additionalProperties": False,
            },
            domains=frozenset({"person", "memory", "chat"}),
            handler=handle_person_profile_correct,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value}) | base,
            hints=frozenset({"更正人物", "纠正资料", "改掉这个偏好", "忘掉这个偏好", "person.profile.correct"}),
            visibility="deferred",
            approval_required=True,
        )
    )


async def handle_person_profile_query(
    arguments: dict[str, Any], context: ToolInvokeContext | None = None
) -> dict[str, Any]:
    if context is None or context.group_id is None:
        return {"ok": False, "error": "group_context_required"}
    user_id = int((arguments or {}).get("user_id") or context.user_id)
    person_facts = await asyncio.to_thread(
        list_person_facts,
        bot_id=context.bot_id,
        group_id=context.group_id,
        user_id=user_id,
        limit=8,
    )
    facts = [fact.content for fact in person_facts]
    fact_items = [_fact_view(fact) for fact in person_facts]
    profile = await retrieve_relationship_profile(context.bot_id, context.group_id, user_id)
    if profile is None:
        return {"ok": True, "result": {"user_id": user_id, "facts": facts, "fact_items": fact_items}}
    return {
        "ok": True,
        "result": {
            "user_id": user_id,
            "profile": profile.model_dump(mode="json") if hasattr(profile, "model_dump") else vars(profile),
            "facts": facts,
            "fact_items": fact_items,
        },
    }


async def handle_person_profile_correct(
    arguments: dict[str, Any], context: ToolInvokeContext | None = None
) -> dict[str, Any]:
    if context is None or context.group_id is None:
        return {"ok": False, "error": "group_context_required"}
    args = arguments if isinstance(arguments, dict) else {}
    fact_id = str(args.get("fact_id") or "").strip()
    content = str(args.get("content") or "").strip()
    status = str(args.get("status") or "").strip()
    if not fact_id:
        return {"ok": False, "error": "fact_id_required"}
    if not content and not status:
        return {"ok": False, "error": "content_or_status_required"}
    user_id = int(args.get("user_id") or context.user_id)
    try:
        owned_facts = await asyncio.to_thread(
            list_person_facts,
            bot_id=context.bot_id,
            group_id=context.group_id,
            user_id=user_id,
            status=None,
            limit=500,
        )
        target = next((fact for fact in owned_facts if fact.fact_id == fact_id), None)
        if target is None:
            return {"ok": False, "error": "fact_not_found"}
        if content:
            old_content = target.content
            updated = await asyncio.to_thread(
                correct_person_fact,
                fact_id,
                content,
                expected_version=target.version,
                expected_bot_id=context.bot_id,
                expected_group_id=context.group_id,
                expected_user_id=user_id,
                expected_scope=target.scope,
            )
            if updated is None:
                return {"ok": False, "error": "fact_not_found"}
            if updated.content != old_content:
                try:
                    from pallas.product.llm.memory.graph.service import invalidate_edges_for_fact

                    await invalidate_edges_for_fact(
                        bot_id=context.bot_id,
                        group_id=context.group_id,
                        content=old_content,
                    )
                except Exception:  # noqa: BLE001
                    pass
            return {"ok": True, "result": _fact_view(updated)}
        if status not in {"active", "frozen", "forgotten"}:
            return {"ok": False, "error": "invalid_status"}
        old_content = target.content
        updated = await asyncio.to_thread(update_person_fact_status, fact_id, status)
        if updated is None:
            return {"ok": False, "error": "fact_not_found"}
        if status == "forgotten":
            try:
                from pallas.product.llm.memory.graph.service import invalidate_edges_for_fact

                await invalidate_edges_for_fact(
                    bot_id=context.bot_id,
                    group_id=context.group_id,
                    content=old_content,
                )
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "result": _fact_view(updated)}
    except PersonFactCorrectionConflictError as exc:
        return {"ok": False, "error": "fact_conflict", "message": str(exc)}
    except ValueError as exc:
        return {"ok": False, "error": "invalid_arguments", "message": str(exc)}
