"""社交型 Agent 平台控制台 API：人物、同意、任务与工具目录。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from packages.pb_webui.config import Config


class ObservationAction(BaseModel):
    bot_id: int = Field(gt=0)
    group_id: int = Field(gt=0)
    id: str
    version: int
    action: Literal["confirm", "forget", "merge"]
    target: str = ""
    content: str = Field(default="", max_length=500)


class AgentTaskOwner(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: int = Field(strict=True, ge=1)
    group_id: int = Field(strict=True, ge=0)
    user_id: int = Field(strict=True, ge=1)


class AgentTaskCancel(AgentTaskOwner):
    task_id: str = Field(min_length=1)


class AgentTaskPause(AgentTaskCancel):
    paused: bool = Field(strict=True)


class AgentReminderCreate(AgentTaskOwner):
    text: str = Field(min_length=1, max_length=200)
    run_at: int = Field(strict=True, ge=1)


def active_research(bot_id: int | None, group_id: int | None) -> list[dict[str, Any]]:
    from pallas.product.llm.tools.background_store import list_recoverable_background_tool_tasks

    items = []
    for task in list_recoverable_background_tool_tasks():
        if task.get("tool_name") != "agent.delegate":
            continue
        bot, group, user = task.get("bot_id"), task.get("group_id"), task.get("user_id")
        if group is None:
            group = 0
        if not all(type(n) is int for n in (bot, group, user)) or bot <= 0 or group < 0 or user <= 0:
            continue
        if (bot_id is not None and bot != bot_id) or (group_id is not None and group != group_id):
            continue
        args = task.get("arguments")
        steps = args.get("steps") if isinstance(args, dict) else None
        if not isinstance(steps, list) or not 2 <= len(steps) <= 3:
            continue
        statuses = ["pending"] * len(steps)
        progress = task.get("progress", [])
        if not isinstance(progress, list) or not task.get("task_id"):
            continue
        for index, entry in enumerate(progress[: len(steps)]):
            if isinstance(entry, dict) and entry.get("status") in ("completed", "timeout", "empty"):
                statuses[index] = entry["status"]
        items.append({
            "task_id": task["task_id"],
            "bot_id": bot,
            "group_id": group,
            "user_id": user,
            "statuses": statuses,
            "queued": task["status"] == "pending",
        })
    return items


def task_view(
    bot_id: int | None, group_id: int | None, state: str = "all", offset: int = 0, limit: int = 0
) -> dict[str, Any]:
    from pallas.product.llm.orchestration.task_store import (
        OPEN_TASK_STATES,
        PAUSABLE_TASK_NAMES,
        TaskStoreError,
        list_tasks,
    )

    try:
        tasks = list_tasks()
    except TaskStoreError as exc:
        raise HTTPException(status_code=503, detail="任务存储暂不可用") from exc
    if bot_id is not None or group_id is not None:
        tasks = [
            item
            for item in tasks
            if (item.bot_id or 0) > 0
            and (item.user_id or 0) > 0
            and item.group_id is not None
            and item.group_id >= 0
            and (bot_id is None or item.bot_id == bot_id)
            and (group_id is None or item.group_id == group_id)
        ]
    result = {
        "scope": {"bot_id": bot_id, "group_id": group_id},
        "task_count": len(tasks),
        "open_tasks": sum(item.status in OPEN_TASK_STATES for item in tasks),
    }
    if not limit:
        return result
    if state != "all":
        tasks = [item for item in tasks if (item.status in OPEN_TASK_STATES) == (state == "open")]
    tasks.reverse()
    rows = [item.model_dump() for item in tasks[offset : offset + limit]]
    for row in rows:
        if row["status"] == "paused" and row["run_at"]:
            row["remaining_sec"] = row["run_at"] - row["updated_at"]
    result.update(items=rows, count=len(rows), total=len(tasks), pausable_names=sorted(PAUSABLE_TASK_NAMES))
    if state != "closed" and not offset:
        result["research"] = active_research(bot_id, group_id)
    return result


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
        from pallas.product.llm.tools.registry import build_tools_catalog_ui, ensure_tools_loaded

        ensure_tools_loaded()
        catalog = build_tools_catalog_ui()
        summary = await asyncio.to_thread(task_view, bot_id, group_id)
        tools = catalog.get("items") if isinstance(catalog, dict) else None
        return JSONResponse({
            "ok": True,
            "data": {
                "tool_count": len(tools) if isinstance(tools, list) else int(catalog.get("count") or 0),
                **summary,
            },
        })

    @router.get(f"{x}/llm/agent-platform/observations")
    async def observations(bot_id: int = Query(..., ge=1), group_id: int = Query(..., ge=1)) -> JSONResponse:
        from pallas.product.llm.memory.observation import records

        items = await asyncio.to_thread(records, (bot_id, group_id))
        return JSONResponse({"ok": True, "data": items})

    @router.post(f"{x}/llm/agent-platform/observations")
    async def review_observation(
        body: ObservationAction,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.memory.observation import review

        try:
            await review((body.bot_id, body.group_id), body.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return JSONResponse({"ok": True})

    @router.get(f"{x}/llm/agent-platform/person-facts", include_in_schema=True)
    async def person_facts_list(
        bot_id: int = Query(..., ge=1),
        group_id: int | None = Query(default=None, ge=0),
        user_id: int | None = Query(default=None, ge=1),
        limit: int = Query(default=50, ge=1, le=500),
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
            get_person_fact,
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

        fact_id = str(body.get("fact_id") or "")
        old_fact = None if preview_only else await asyncio.to_thread(get_person_fact, fact_id)
        try:
            correction = preview_person_fact_correction if preview_only else correct_person_fact
            item = await asyncio.to_thread(
                correction,
                fact_id,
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
        should_invalidate = old_fact is not None and (
            old_fact.content != item.content or (item.status == "forgotten" and old_fact.status != "forgotten")
        )
        if should_invalidate and old_fact is not None:
            try:
                from pallas.product.llm.memory.graph.service import invalidate_edges_for_fact

                await invalidate_edges_for_fact(
                    bot_id=old_fact.bot_id,
                    group_id=old_fact.group_id if old_fact.scope == "group" else None,
                    content=old_fact.content,
                )
            except Exception:  # noqa: BLE001
                pass
        return JSONResponse({"ok": True, "data": item.model_dump()})

    @router.post(f"{x}/llm/agent-platform/person-facts/forget", include_in_schema=True)
    async def person_facts_forget(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.memory.person_facts import forget_person_fact

        fact_id = str(body.get("fact_id") or "").strip()
        if not fact_id:
            raise HTTPException(status_code=400, detail="fact_id required")
        item = await asyncio.to_thread(forget_person_fact, fact_id)
        if item is None:
            raise HTTPException(status_code=404, detail="fact not found")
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
        bot_id: int | None = Query(default=None, ge=1),
        group_id: int | None = Query(default=None, ge=0),
        state: Literal["all", "open", "closed"] = "all",
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> JSONResponse:
        data = await asyncio.to_thread(task_view, bot_id, group_id, state, offset, limit)
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/llm/agent-platform/tasks/reminder", include_in_schema=True)
    async def create_agent_reminder(
        body: AgentReminderCreate,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.orchestration.task_store import TaskStoreError, create_reminder

        try:
            item = await asyncio.to_thread(create_reminder, **body.model_dump())
        except TaskStoreError as exc:
            raise HTTPException(status_code=503, detail="任务存储暂不可用") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="请输入提醒内容，并选择未来 7 天内的时间") from exc
        return JSONResponse({"ok": True, "data": item.model_dump()})

    @router.post(f"{x}/llm/agent-platform/tasks/pause", include_in_schema=True)
    async def tasks_pause(
        body: AgentTaskPause,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.orchestration.task_store import TaskStoreError, set_task_paused

        try:
            item = await asyncio.to_thread(
                set_task_paused, body.task_id, owner=(body.bot_id, body.group_id, body.user_id), paused=body.paused
            )
        except TaskStoreError as exc:
            raise HTTPException(status_code=503, detail="任务存储暂不可用") from exc
        if item is None:
            raise HTTPException(status_code=404, detail="任务已到期、状态已变更或不属于当前范围")
        return JSONResponse({"ok": True, "data": item.model_dump()})

    @router.post(f"{x}/llm/agent-platform/tasks/cancel", include_in_schema=True)
    async def tasks_cancel(
        body: AgentTaskCancel,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.orchestration.task_store import TaskStoreError, cancel_task

        try:
            item = await asyncio.to_thread(cancel_task, body.task_id, owner=(body.bot_id, body.group_id, body.user_id))
        except TaskStoreError as exc:
            raise HTTPException(status_code=503, detail="任务存储暂不可用") from exc
        if item is None:
            raise HTTPException(status_code=404, detail="未找到该范围内可取消的任务")
        return JSONResponse({"ok": True, "data": item.model_dump()})

    @router.get(f"{x}/llm/agent-platform/tools", include_in_schema=True)
    async def tools_catalog() -> JSONResponse:
        from pallas.product.llm.tools.registry import build_tools_catalog_ui, ensure_tools_loaded

        ensure_tools_loaded()
        return JSONResponse({"ok": True, "data": build_tools_catalog_ui()})
