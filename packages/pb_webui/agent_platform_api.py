"""社交型 Agent 平台控制台 API：人物、观察队列、任务、口癖、工具目录。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse

if TYPE_CHECKING:
    from packages.pb_webui.config import Config


def register_agent_platform_router(
    router: APIRouter,
    *,
    x: str,
    plugin_config: Config,
    check_write_token,
) -> None:
    @router.get(f"{x}/llm/agent-platform/overview", include_in_schema=True)
    async def agent_platform_overview(
        bot_id: int | None = Query(default=None, ge=1),
        group_id: int | None = Query(default=None, ge=0),
    ) -> JSONResponse:
        from pallas.product.llm.orchestration.task_store import list_tasks
        from pallas.product.llm.tools.registry import build_tools_catalog_ui, ensure_tools_loaded

        ensure_tools_loaded()
        catalog = build_tools_catalog_ui()
        tasks = [item for item in list_tasks() if group_id is None or item.group_id in (None, int(group_id))][:50]
        tools = catalog.get("items") if isinstance(catalog, dict) else None
        return JSONResponse({
            "ok": True,
            "data": {
                "tool_count": len(tools) if isinstance(tools, list) else int(catalog.get("count") or 0),
                "task_count": len(tasks),
                "open_tasks": sum(1 for item in tasks if item.status not in {"done", "cancelled"}),
                "scope": {"bot_id": bot_id, "group_id": group_id},
            },
        })

    @router.get(f"{x}/llm/agent-platform/person-facts", include_in_schema=True)
    async def person_facts_list(
        bot_id: int = Query(..., ge=1),
        group_id: int | None = Query(default=None, ge=0),
        user_id: int | None = Query(default=None, ge=1),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> JSONResponse:
        from pallas.product.llm.memory.person_facts import list_person_facts

        items = await asyncio.to_thread(
            list_person_facts, bot_id=bot_id, group_id=group_id, user_id=user_id, limit=limit
        )
        return JSONResponse({
            "ok": True,
            "data": {
                "items": [item.model_dump() for item in items],
                "count": len(items),
                "supports_correction_preview": True,
            },
        })

    @router.post(f"{x}/llm/agent-platform/person-facts", include_in_schema=True)
    async def person_facts_save(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.memory.person_facts import save_person_fact

        bot_id = int(body.get("bot_id") or 0)
        user_id = int(body.get("user_id") or 0)
        content = str(body.get("content") or "").strip()
        if bot_id <= 0 or user_id <= 0 or not content:
            raise HTTPException(status_code=400, detail="bot_id, user_id, content required")
        try:
            item = await asyncio.to_thread(
                save_person_fact,
                bot_id=bot_id,
                group_id=int(body.get("group_id") or 0),
                user_id=user_id,
                content=content,
                source=str(body.get("source") or "manual"),
                scope=str(body.get("scope") or "group"),  # type: ignore[arg-type]
                confidence=float(body.get("confidence") or 0.6),
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"ok": True, "data": item.model_dump()})

    @router.post(f"{x}/llm/agent-platform/person-facts/correct", include_in_schema=True)
    async def person_facts_correct(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.memory.person_facts import (
            PersonFactCorrectionConflictError,
            PersonFactsStoreError,
            correct_person_fact,
            preview_person_fact_correction,
        )

        content = body.get("content")
        if not isinstance(content, str) or not content.strip():
            raise HTTPException(status_code=400, detail="content must be a non-empty string")
        preview_only = body.get("preview_only", False)
        if not isinstance(preview_only, bool):
            raise HTTPException(status_code=400, detail="preview_only must be a boolean")
        expected_version = None
        if "expected_version" in body:
            raw_version = body.get("expected_version")
            if isinstance(raw_version, bool) or not isinstance(raw_version, int):
                raise HTTPException(status_code=400, detail="expected_version must be a positive integer")
            expected_version = raw_version
            if expected_version < 1:
                raise HTTPException(status_code=400, detail="expected_version must be a positive integer")

        scope_fields = ("bot_id", "group_id", "user_id", "scope")
        supplied_scope_fields = [field for field in scope_fields if field in body]
        expected_scope: dict[str, Any] = {}
        if supplied_scope_fields:
            if len(supplied_scope_fields) != len(scope_fields):
                raise HTTPException(
                    status_code=400,
                    detail="bot_id, group_id, user_id, scope must be supplied together",
                )
            try:
                for field in ("bot_id", "group_id", "user_id"):
                    raw_id = body.get(field)
                    if isinstance(raw_id, bool) or not isinstance(raw_id, int):
                        raise ValueError
                    expected_scope[field] = raw_id
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="invalid correction scope") from None
            scope = body.get("scope")
            if (
                expected_scope["bot_id"] < 1
                or expected_scope["group_id"] < 0
                or expected_scope["user_id"] < 1
                or not isinstance(scope, str)
                or scope not in {"group", "global"}
            ):
                raise HTTPException(status_code=400, detail="invalid correction scope")
            expected_scope["scope"] = scope

        try:
            correction = preview_person_fact_correction if preview_only else correct_person_fact
            item = await asyncio.to_thread(
                correction,
                str(body.get("fact_id") or ""),
                content.strip(),
                expected_version=expected_version,
                expected_bot_id=expected_scope.get("bot_id"),
                expected_group_id=expected_scope.get("group_id"),
                expected_user_id=expected_scope.get("user_id"),
                expected_scope=expected_scope.get("scope"),
            )
        except PersonFactCorrectionConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PersonFactsStoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="fact not found")
        if preview_only:
            return JSONResponse({"ok": True, "data": item})
        return JSONResponse({"ok": True, "data": item.model_dump()})

    @router.get(f"{x}/llm/agent-platform/consent", include_in_schema=True)
    async def consent_get(user_id: int = Query(..., ge=1), platform: str = Query(default="qq")) -> JSONResponse:
        from pallas.product.llm.memory.consent import get_consent

        item = get_consent(user_id, platform=platform)
        return JSONResponse({"ok": True, "data": item.model_dump()})

    @router.post(f"{x}/llm/agent-platform/consent", include_in_schema=True)
    async def consent_set(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.memory.consent import set_consent

        user_id = int(body.get("user_id") or 0)
        if user_id <= 0:
            raise HTTPException(status_code=400, detail="user_id required")
        item = set_consent(
            user_id,
            platform=str(body.get("platform") or "qq"),
            granted=bool(body.get("granted")),
            scopes=list(body.get("scopes") or ["stable_preferences"]),
        )
        return JSONResponse({"ok": True, "data": item.model_dump()})

    @router.get(f"{x}/llm/agent-platform/tasks", include_in_schema=True)
    async def tasks_list(
        group_id: int | None = Query(default=None, ge=0),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> JSONResponse:
        from pallas.product.llm.orchestration.task_store import list_tasks

        items = [
            item.model_dump() for item in list_tasks() if group_id is None or item.group_id in (None, int(group_id))
        ][:limit]
        return JSONResponse({"ok": True, "data": {"items": items, "count": len(items)}})

    @router.post(f"{x}/llm/agent-platform/tasks/cancel", include_in_schema=True)
    async def tasks_cancel(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.orchestration.task_store import cancel_task

        item = cancel_task(str(body.get("task_id") or ""))
        if item is None:
            raise HTTPException(status_code=404, detail="task not found")
        return JSONResponse({"ok": True, "data": item.model_dump()})

    @router.get(f"{x}/llm/agent-platform/tools", include_in_schema=True)
    async def tools_catalog() -> JSONResponse:
        from pallas.product.llm.tools.registry import build_tools_catalog_ui, ensure_tools_loaded

        ensure_tools_loaded()
        return JSONResponse({"ok": True, "data": build_tools_catalog_ui()})
