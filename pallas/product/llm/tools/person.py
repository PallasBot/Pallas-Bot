"""人物关系档案工具。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pallas.product.llm.memory.inject import affinity_level
from pallas.product.llm.memory.member_aliases import get_member_alias_record
from pallas.product.llm.memory.member_context import redact_sensitive_note_text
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
from pallas.product.llm.tools.social import (
    ResolvedGroupMember,
    _bot_for,
    _fetch_member_info_names,
    resolve_group_member_by_name,
)

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext


def _fact_view(fact: PersonFact) -> dict[str, Any]:
    return {
        "fact_id": fact.fact_id,
        "content": redact_sensitive_note_text(fact.content, max_len=240),
        "status": fact.status,
        "version": fact.version,
        "scope": fact.scope,
        "source": fact.source,
    }


def _sanitized_profile_view(profile: Any) -> dict[str, Any]:
    return {
        "content": redact_sensitive_note_text(getattr(profile, "content", ""), max_len=240),
        "affinity_level": affinity_level(float(getattr(profile, "affinity", 0.0) or 0.0)),
        "source": str(getattr(profile, "source", "") or "auto"),
    }


def register_person_tools() -> None:
    base = frozenset({ToolCapability.REQUIRES_GROUP_CONTEXT.value})
    register_tool(
        LlmToolSpec(
            name="person.profile.query",
            description=(
                "按群友称呼（群名片、QQ昵称、常用称呼或历史别名）查询本群某人的人物档案、"
                "关系备注与稳定偏好；查不到或重名时如实说明，切勿猜测或暴露 QQ 号。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "群友的群名片、QQ昵称、常用称呼或别名；查询他人时必填此项",
                    },
                    "user_id": {"type": "integer", "description": "已知精确用户 ID 时可选填写；通常直接传 name"},
                    "self_only": {
                        "type": "boolean",
                        "description": "仅当明确查询当前正在说话的群友本人档案时设为 true",
                    },
                },
                "required": [],
            },
            domains=frozenset({"person", "memory", "chat"}),
            handler=handle_person_profile_query,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}) | base,
            hints=frozenset({
                "人物档案",
                "他是谁",
                "她是谁",
                "他的资料",
                "她的资料",
                "关系怎么样",
                "喜欢什么",
                "认不认识",
                "哪位群友",
                "person.profile.query",
            }),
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


async def _resolve_profile_query_target(
    args: dict[str, Any],
    context: ToolInvokeContext,
) -> tuple[int | None, ResolvedGroupMember | None, dict[str, Any] | None]:
    raw_name = str(args.get("name") or args.get("query") or "").strip()
    raw_uid = args.get("user_id")
    self_only = bool(args.get("self_only"))
    explicit_uid = raw_uid is not None and not isinstance(raw_uid, bool) and str(raw_uid).strip().isdigit()
    bot = await _bot_for(context.bot_id)
    if explicit_uid:
        target_uid = int(raw_uid)
        if target_uid != int(context.user_id or 0):
            if bot is None:
                return None, None, {"ok": False, "error": "bot_unavailable"}
            live_names = await _fetch_member_info_names(bot, int(context.group_id or 0), target_uid)
            if live_names is None:
                return (
                    None,
                    None,
                    {
                        "ok": True,
                        "result": {"found": False, "summary": "该成员不在当前群内，无法查询。", "candidates": []},
                    },
                )
            return (
                target_uid,
                ResolvedGroupMember(user_id=target_uid, card=live_names[0], nickname=live_names[1]),
                None,
            )
        return target_uid, None, None
    if raw_name:
        if bot is None:
            return None, None, {"ok": False, "error": "bot_unavailable"}
        resolution = await resolve_group_member_by_name(
            bot=bot,
            bot_id=context.bot_id,
            group_id=int(context.group_id or 0),
            query=raw_name,
            require_live_membership=True,
        )
        if resolution.status == "not_found":
            return (
                None,
                None,
                {
                    "ok": True,
                    "result": {"found": False, "summary": "本群没找到匹配的群友，不要编造。", "candidates": []},
                },
            )
        if resolution.status == "ambiguous" or resolution.member is None:
            return (
                None,
                None,
                {
                    "ok": True,
                    "result": {
                        "found": False,
                        "ambiguous": True,
                        "summary": "本群有多位匹配的群友，请先向对方确认具体是哪一位，不要猜测或混为一谈。",
                        "candidates": [item.display_name for item in resolution.candidates if item.display_name],
                    },
                },
            )
        return resolution.member.user_id, resolution.member, None
    if self_only and context.user_id:
        return int(context.user_id), None, None
    return (
        None,
        None,
        {
            "ok": False,
            "error": "target_required",
            "message": "请提供群友称呼 name，或明确查询当前发言人本人时传 self_only=true。",
        },
    )


async def handle_person_profile_query(
    arguments: dict[str, Any], context: ToolInvokeContext | None = None
) -> dict[str, Any]:
    if context is None or context.group_id is None:
        return {"ok": False, "error": "group_context_required"}
    args = arguments if isinstance(arguments, dict) else {}
    target_uid, resolved, early_response = await _resolve_profile_query_target(args, context)
    if early_response is not None or target_uid is None:
        return early_response or {"ok": False, "error": "target_required"}

    person_facts = await asyncio.to_thread(
        list_person_facts,
        bot_id=context.bot_id,
        group_id=context.group_id,
        user_id=target_uid,
        limit=8,
    )
    fact_items = [_fact_view(fact) for fact in person_facts]
    facts = [item["content"] for item in fact_items if item["content"]]
    profile = await retrieve_relationship_profile(context.bot_id, context.group_id, target_uid)
    alias_record = get_member_alias_record(context.bot_id, context.group_id, target_uid)

    card = resolved.card if resolved is not None else (alias_record.card if alias_record is not None else "")
    nickname = (
        resolved.nickname if resolved is not None else (alias_record.nickname if alias_record is not None else "")
    )
    display_name = (
        (resolved.display_name if resolved is not None else "")
        or card
        or nickname
        or (alias_record.display_name if alias_record is not None else "")
    )
    known_aliases = list(
        dict.fromkeys(
            item
            for item in (
                *(resolved.aliases if resolved is not None else ()),
                *(alias_record.aliases if alias_record is not None else ()),
            )
            if item
        )
    )[:5]
    is_current_speaker = bool(context.user_id and target_uid == int(context.user_id))
    summary = (
        f"找到本群成员「{display_name}」（正是当前正在跟你说话的这位群友）"
        if display_name and is_current_speaker
        else (f"找到本群成员「{display_name}」" if display_name else "已获取该群友档案")
    )
    result: dict[str, Any] = {
        "found": True,
        "summary": summary,
        "is_current_speaker": is_current_speaker,
        "display_name": display_name,
        "facts": facts,
        "fact_items": fact_items,
    }
    if card:
        result["card"] = card
    if nickname and nickname.casefold() != card.casefold():
        result["nickname"] = nickname
    if known_aliases:
        result["known_aliases"] = known_aliases
    if resolved is not None and resolved.matched_via:
        result["matched_via"] = resolved.matched_via
    if profile is not None:
        result["profile"] = _sanitized_profile_view(profile)
    return {"ok": True, "result": result}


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
