"""Pallas-Bot WebUI console API: LLM product routes."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from pallas.product.llm.injection_feedback import list_injection_governance_status, undo_negative_outcome_status
from pallas.product.llm.memory.relationship import clamp_affinity
from pallas.product.llm.ops_api import (
    build_conversation_kernel_status,
    clear_rage_state,
    correct_memory_entry,
    delete_relationship_note,
    forget_memory_entry,
    list_active_knowledge_sources,
    list_memory_entries,
    list_recent_conversation_traces,
    list_relationship_notes,
    set_affinity,
    set_relationship_note_content,
)
from pallas.product.llm.search_providers import WebSearchProvider  # noqa: TC001

from .console_openapi_models import LlmToolsCatalogData, McpProbeResultData, _ApiOkResponse
from .extended_common import check_pallas_write_token

if TYPE_CHECKING:
    from .config import Config


class SearchServiceHealth(BaseModel):
    requests: int
    successes: int
    average_ms: int
    last_status: str
    last_ms: int
    consecutive_failures: int
    cooldown_seconds: int


class SearchProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: WebSearchProvider


class SearchProbeResult(BaseModel):
    status: str
    count: int
    elapsed_ms: int


class McpProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server_id: str = Field(min_length=1, max_length=128)
    confirm_stdio: bool = Field(default=False, strict=True)


class InjectionGovernanceManageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["undo_outcome"]
    bot_id: str
    group_id: str
    outcome_id: str | None = None
    entry_id: str | None = None


def _injection_governance_scope(*, bot_id: str, group_id: str) -> tuple[int, int]:
    try:
        parsed_bot_id = int(str(bot_id).strip())
        parsed_group_id = int(str(group_id).strip())
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail="bot_id 和 group_id 必须为正整数") from e
    if parsed_bot_id <= 0 or parsed_group_id <= 0:
        raise HTTPException(status_code=400, detail="bot_id 和 group_id 必须为正整数")
    return parsed_bot_id, parsed_group_id


def register_llm_product_router(
    router: APIRouter,
    *,
    x: str,
    plugin_config: Config,
    router_pub: APIRouter | None = None,
) -> None:
    """Register console routes."""

    @router.get(f"{x}/llm/repeater-feedback/governance", include_in_schema=True)
    async def _llm_repeater_feedback_governance_get(
        bot_id: str | None = Query(default=None, description="Bot QQ"),
        group_id: str | None = Query(default=None, description="群号"),
    ) -> JSONResponse:
        parsed_bot_id, parsed_group_id = _injection_governance_scope(
            bot_id=bot_id or "",
            group_id=group_id or "",
        )
        try:
            status, data = await asyncio.to_thread(
                list_injection_governance_status,
                bot_id=parsed_bot_id,
                group_id=parsed_group_id,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if status == "storage_error":
            raise HTTPException(status_code=500, detail="治理账本读取失败")
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/llm/repeater-feedback/governance/manage", include_in_schema=True)
    async def _llm_repeater_feedback_governance_manage(
        body: InjectionGovernanceManageRequest,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        bot_id, group_id = _injection_governance_scope(bot_id=body.bot_id, group_id=body.group_id)
        outcome_id = str(body.outcome_id or "").strip()
        if not outcome_id:
            raise HTTPException(status_code=400, detail="outcome_id 必填")
        try:
            undo_status = await asyncio.to_thread(
                undo_negative_outcome_status,
                outcome_id=outcome_id,
                bot_id=bot_id,
                group_id=group_id,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if undo_status == "storage_error":
            raise HTTPException(status_code=500, detail="治理账本写入失败")
        if undo_status != "undone":
            raise HTTPException(status_code=404, detail="未找到该群治理结果")
        data: dict[str, bool | str] = {"undone": True, "outcome_id": outcome_id}
        return JSONResponse({"ok": True, "data": data})

    @router.get(f"{x}/llm/conversation-kernel/status", include_in_schema=True)
    async def _llm_conversation_kernel_status_get() -> JSONResponse:
        try:
            data = build_conversation_kernel_status()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.get(f"{x}/llm/conversation-kernel/traces", include_in_schema=True)
    async def _llm_conversation_kernel_traces_get(
        group_id: int | None = Query(default=None, ge=1, description="群号"),
        bot_id: int | None = Query(default=None, ge=1, description="Bot QQ"),
        kind: str | None = Query(
            default="decision",
            description="trace kind；decision=conversation_decision_trace",
        ),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> JSONResponse:
        try:
            items = list_recent_conversation_traces(
                group_id=group_id,
                bot_id=bot_id,
                kind=kind,
                limit=limit,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": {"items": items, "limit": limit}})

    @router.get(f"{x}/llm/conversation-kernel/memory", include_in_schema=True)
    async def _llm_conversation_kernel_memory_get(
        bot_id: int = Query(..., ge=1, description="Bot QQ"),
        group_id: int | None = Query(default=None, ge=1, description="群号"),
        query: str | None = Query(default=None, description="内容/关键词搜索"),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> JSONResponse:
        try:
            items = await list_memory_entries(
                int(bot_id),
                group_id,
                query=str(query or "").strip(),
                limit=limit,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": {"items": items, "count": len(items), "limit": limit}})

    @router.post(f"{x}/llm/conversation-kernel/memory", include_in_schema=True)
    async def _llm_conversation_kernel_memory_create(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        bot_id = int(body.get("bot_id") or 0)
        group_id = body.get("group_id")
        content = str(body.get("content") or "").strip()
        if bot_id <= 0 or not content:
            raise HTTPException(status_code=400, detail="bot_id and content required")
        gid = int(group_id) if group_id is not None else None
        try:
            from pallas.product.llm.ops_api import save_memory_entry

            ok = await save_memory_entry(bot_id, gid, content, source="teach")
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if not ok:
            raise HTTPException(status_code=400, detail="memory save rejected or unavailable")
        return JSONResponse({"ok": True, "data": {"bot_id": bot_id, "group_id": gid}})

    @router.get(f"{x}/llm/knowledge/sources", include_in_schema=True)
    async def _llm_knowledge_sources_list() -> JSONResponse:
        try:
            from pallas.product.llm.ops_api import list_active_knowledge_sources

            rows = list_active_knowledge_sources()
            items = [
                {
                    "source_id": row.source_id,
                    "title": row.decl.title,
                    "origin": str(row.origin),
                    "plugin_name": row.plugin_name,
                    "chunk_count": len(row.decl.chunks or []),
                }
                for row in rows
            ]
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": {"items": items, "count": len(items)}})

    @router.get(f"{x}/llm/tools", include_in_schema=True, response_model=_ApiOkResponse[LlmToolsCatalogData])
    async def _llm_tools_list() -> JSONResponse:
        try:
            from pallas.product.llm.ops_api import build_tools_catalog_ui

            data = build_tools_catalog_ui()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.get(f"{x}/llm/tools/search/health", response_model=_ApiOkResponse[dict[str, SearchServiceHealth]])
    async def search_service_health() -> JSONResponse:
        from pallas.product.llm.search_health import search_health

        return JSONResponse({"ok": True, "data": search_health.snapshot()})

    @router.post(f"{x}/llm/tools/search/probe", response_model=_ApiOkResponse[SearchProbeResult])
    async def search_probe(
        body: SearchProbeRequest,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.tools.web import probe_web_search

        return JSONResponse({"ok": True, "data": await probe_web_search(body.provider)})

    @router.post(f"{x}/llm/tools/mcp/probe", include_in_schema=True, response_model=_ApiOkResponse[McpProbeResultData])
    async def _llm_mcp_probe(
        body: McpProbeRequest,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.tools.mcp_probe import probe_mcp_server

        data = await probe_mcp_server(body.server_id, confirm_stdio=body.confirm_stdio)
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/llm/tools/preview", include_in_schema=True)
    async def _llm_tools_preview(body: dict[str, Any]) -> JSONResponse:
        try:
            from pallas.product.llm.ops_api import preview_tool_intent

            text = str(body.get("text") or body.get("user_text") or "").strip()
            task = str(body.get("task") or "llm_chat").strip() or "llm_chat"
            data = preview_tool_intent(text, task=task)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.put(f"{x}/llm/tools/overrides", include_in_schema=True, response_model=_ApiOkResponse[LlmToolsCatalogData])
    async def _llm_tools_overrides_put(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        try:
            from pallas.product.llm.ops_api import build_tools_catalog_ui, save_tool_overrides

            raw = body.get("overrides") if isinstance(body.get("overrides"), dict) else body
            if not isinstance(raw, dict):
                raise HTTPException(status_code=400, detail="overrides must be an object")
            saved = save_tool_overrides(raw)
            data = build_tools_catalog_ui()
            data["overrides"] = saved
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.patch(
        f"{x}/llm/tools/overrides/{{tool_name}}",
        include_in_schema=True,
        response_model=_ApiOkResponse[LlmToolsCatalogData],
    )
    async def _llm_tools_override_patch(
        tool_name: str,
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        try:
            from pallas.product.llm.ops_api import build_tools_catalog_ui, upsert_tool_override

            entry = upsert_tool_override(tool_name, body if isinstance(body, dict) else {})
            data = build_tools_catalog_ui()
            data["patched"] = {"name": tool_name, "override": entry}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/llm/conversation-kernel/memory/delete", include_in_schema=True)
    async def _llm_conversation_kernel_memory_delete(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        entry_id = int(body.get("id") or 0)
        bot_id = int(body.get("bot_id") or 0)
        if entry_id <= 0 or bot_id <= 0:
            raise HTTPException(status_code=400, detail="id and bot_id required")
        dry_run = bool(body.get("dry_run") or body.get("preview_only"))
        try:
            data = await forget_memory_entry(entry_id, bot_id=bot_id, dry_run=dry_run)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if data is None:
            raise HTTPException(status_code=404, detail="未找到该记忆条目")
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/llm/conversation-kernel/memory/correct", include_in_schema=True)
    async def _llm_conversation_kernel_memory_correct(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        entry_id = int(body.get("id") or 0)
        bot_id = int(body.get("bot_id") or 0)
        content = str(body.get("content") or "").strip()
        if entry_id <= 0 or bot_id <= 0 or not content:
            raise HTTPException(status_code=400, detail="id, bot_id and content required")
        dry_run = bool(body.get("dry_run") or body.get("preview_only"))
        try:
            data = await correct_memory_entry(entry_id, content, bot_id=bot_id, dry_run=dry_run)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if data is None:
            raise HTTPException(status_code=404, detail="未找到该记忆条目")
        return JSONResponse({"ok": True, "data": data})

    @router.get(f"{x}/llm/conversation-kernel/relationship-notes", include_in_schema=True)
    async def _llm_conversation_kernel_relationship_notes_get(
        bot_id: int = Query(..., ge=1, description="Bot QQ"),
        group_id: int | None = Query(default=None, ge=1, description="群号"),
        query: str | None = Query(default=None, description="内容搜索"),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> JSONResponse:
        try:
            items = await list_relationship_notes(
                int(bot_id),
                group_id,
                query=str(query or "").strip(),
                limit=limit,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": {"items": items, "count": len(items), "limit": limit}})

    @router.post(f"{x}/llm/conversation-kernel/relationship-notes/delete", include_in_schema=True)
    async def _llm_conversation_kernel_relationship_notes_delete(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        note_id = int(body.get("id") or 0)
        bot_id = int(body.get("bot_id") or 0)
        if note_id <= 0 or bot_id <= 0:
            raise HTTPException(status_code=400, detail="id and bot_id required")
        try:
            ok = await delete_relationship_note(note_id, bot_id=bot_id)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if not ok:
            raise HTTPException(status_code=404, detail="未找到该关系备注")
        return JSONResponse({"ok": True, "data": {"id": note_id}})

    @router.post(f"{x}/llm/conversation-kernel/relationship-notes/set-affinity", include_in_schema=True)
    async def _llm_conversation_kernel_relationship_notes_set_affinity(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        try:
            bot_id = int(body.get("bot_id") or 0)
            group_id = int(body.get("group_id") or 0)
            user_id = int(body.get("user_id") or 0)
            affinity = float(body.get("affinity") or 0.0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="invalid numeric fields") from None
        if bot_id <= 0 or user_id <= 0:
            raise HTTPException(status_code=400, detail="bot_id and user_id required")
        try:
            ok = await set_affinity(bot_id, group_id or None, user_id, affinity)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if not ok:
            raise HTTPException(status_code=404, detail="设置好感度失败")
        clamped = clamp_affinity(affinity)
        return JSONResponse({"ok": True, "data": {"affinity": clamped}})

    @router.post(f"{x}/llm/conversation-kernel/relationship-notes/clear-rage", include_in_schema=True)
    async def _llm_conversation_kernel_relationship_notes_clear_rage(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        try:
            bot_id = int(body.get("bot_id") or 0)
            user_id = int(body.get("user_id") or 0)
            group_id = int(body.get("group_id") or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="invalid numeric fields") from None
        if bot_id <= 0 or user_id <= 0:
            raise HTTPException(status_code=400, detail="bot_id and user_id required")
        ok = await clear_rage_state(bot_id, group_id or None, user_id)
        return JSONResponse({"ok": True, "data": {"cleared": bool(ok)}})

    @router.post(f"{x}/llm/conversation-kernel/relationship-notes/set-content", include_in_schema=True)
    async def _llm_conversation_kernel_relationship_notes_set_content(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        try:
            bot_id = int(body.get("bot_id") or 0)
            group_id = int(body.get("group_id") or 0)
            user_id = int(body.get("user_id") or 0)
            content = str(body.get("content") or "").strip()
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="invalid numeric fields") from None
        if bot_id <= 0 or user_id <= 0:
            raise HTTPException(status_code=400, detail="bot_id and user_id required")
        if not content:
            raise HTTPException(status_code=400, detail="content required")
        try:
            ok = await set_relationship_note_content(bot_id, group_id or None, user_id, content)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if not ok:
            raise HTTPException(status_code=404, detail="未找到该关系备注")
        return JSONResponse({"ok": True, "data": {"bot_id": bot_id, "user_id": user_id}})

    @router.get(f"{x}/llm/conversation-kernel/knowledge-sources", include_in_schema=True)
    async def _llm_conversation_kernel_knowledge_sources_get() -> JSONResponse:
        try:
            items = [
                {
                    "source_id": row.source_id,
                    "title": row.decl.title,
                    "description": row.decl.description,
                    "scope": row.decl.scope.value,
                    "retrieval_mode": row.decl.retrieval_mode.value,
                    "origin": row.origin.value,
                    "plugin_name": row.plugin_name,
                    "plugin_title": row.plugin_title,
                    "default": bool(row.decl.default),
                    "chunk_count": len(row.decl.chunks),
                }
                for row in list_active_knowledge_sources()
            ]
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": {"items": items, "count": len(items)}})

    @router.get(f"{x}/llm/conversation-kernel/knowledge-sources/{{source_id}}", include_in_schema=True)
    async def _llm_conversation_kernel_knowledge_source_detail_get(
        source_id: str,
        preview_limit: int = Query(default=30, ge=1, le=100),
        preview_content_len: int = Query(default=240, ge=32, le=2000),
    ) -> JSONResponse:
        try:
            from pallas.product.llm.ops_api import build_knowledge_source_detail_ui

            data = build_knowledge_source_detail_ui(
                source_id,
                preview_limit=preview_limit,
                preview_content_len=preview_content_len,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if data is None:
            raise HTTPException(status_code=404, detail="未找到该语料源")
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/llm/conversation-kernel/knowledge-sources/retrieve", include_in_schema=True)
    async def _llm_conversation_kernel_knowledge_sources_retrieve_post(
        body: dict[str, Any],
    ) -> JSONResponse:
        from pallas.product.llm.ops_api import probe_knowledge_source_retrieve

        query = str(body.get("query") or "").strip()
        if not query:
            raise HTTPException(status_code=400, detail="query required")
        source_id = str(body.get("source_id") or "").strip() or None
        top_k_raw = body.get("top_k")
        top_k = int(top_k_raw) if top_k_raw is not None and str(top_k_raw).strip() != "" else None
        try:
            data = probe_knowledge_source_retrieve(query, source_id=source_id, top_k=top_k)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if data is None:
            raise HTTPException(status_code=404, detail="未找到该语料源")
        return JSONResponse({"ok": True, "data": data})
