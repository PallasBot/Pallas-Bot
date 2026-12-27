"""控制台群聊回合列表与分层事件时间线。"""

from __future__ import annotations

import asyncio
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

from packages.pb_webui.console_openapi_models import _ApiOkResponse

TurnState = Literal["sent", "partial", "silent", "failed", "skip", "defer", "low_engagement", "incomplete"]
TurnLayer = Literal["perception", "cognition", "motivation", "decision", "expression", "execution", "feedback"]


class ChatTurnEvent(BaseModel):
    ts: str
    layer: TurnLayer
    stage: str
    decision: str
    reason: str | None = None
    merged_into: str | None = None
    speak_trigger: str | None = None
    failure_class: str | None = None
    output_filter_action: str | None = None
    delivery_status: str | None = None
    provider: str | None = None
    model: str | None = None
    requested_provider: str | None = None
    requested_model: str | None = None
    reported_model: str | None = None
    score: int | None = None
    factors: list[str] = Field(default_factory=list)
    signals: list[str] = Field(default_factory=list)
    metrics: dict[str, int]


class ChatTurnTriggerPreview(BaseModel):
    text: str
    expires_at: float
    reply_text: str | None = None


class ChatTurnSummary(BaseModel):
    turn_id: str
    bot_id: int | None = None
    group_id: int | None = None
    user_id: int | None = None
    state: TurnState
    started_at: str
    updated_at: str
    last_event: ChatTurnEvent
    event_count: int
    trigger_preview: ChatTurnTriggerPreview | None = None


class ChatTurnBody(BaseModel):
    input_text: str | None = None
    output_text: str | None = None
    expires_at: float


class ChatTurnDetail(ChatTurnSummary):
    events: list[ChatTurnEvent]
    truncated: bool
    body: ChatTurnBody | None = None


class ChatTurnPage(BaseModel):
    items: list[ChatTurnSummary]
    total: int
    count: int
    offset: int
    counts: dict[str, int]
    truncated: bool


async def load_turns(**filters: object) -> dict:
    from pallas.product.llm.turn_history import query_turns

    try:
        return await asyncio.to_thread(query_turns, **filters, include_scope_metadata=True)
    except OSError as exc:
        raise HTTPException(status_code=503, detail="回合事件暂不可用") from exc


def register_chat_turns_router(router: APIRouter, *, x: str) -> None:
    @router.get(f"{x}/llm/chat-turns", response_model=_ApiOkResponse[ChatTurnPage])
    async def chat_turns_list(
        response: Response,
        bot_id: Annotated[int | None, Query(ge=1)] = None,
        group_id: Annotated[int | None, Query(ge=1)] = None,
        state: TurnState | Literal["all"] = "all",
        layer: TurnLayer | None = None,
        reason: Annotated[str | None, Query(pattern=r"^[a-z0-9_-]{1,64}$")] = None,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        include_content: bool = False,
    ) -> dict:
        """最近聊天回合，按最后事件时间倒序。统计仅覆盖当前读取窗口。"""
        page = await load_turns(
            bot_id=bot_id, group_id=group_id, state=state, layer=layer, reason=reason, offset=offset, limit=limit
        )
        if include_content:
            from pallas.core.foundation.task_body_observation import read_task_body_previews

            previews = await asyncio.to_thread(
                read_task_body_previews,
                "turn",
                [item["turn_id"] for item in page["items"]],
                reply_ids={item["turn_id"] for item in page["items"] if item["state"] in {"sent", "partial"}},
            )
            for item in page["items"]:
                item["trigger_preview"] = previews.get(item["turn_id"])
        response.headers["Cache-Control"] = "private, no-store"
        return {"ok": True, "data": page}

    @router.get(f"{x}/llm/chat-turns/{{turn_id}}", response_model=_ApiOkResponse[ChatTurnDetail])
    async def chat_turn_detail(
        turn_id: str,
        response: Response,
        bot_id: Annotated[int | None, Query(ge=1)] = None,
        group_id: Annotated[int | None, Query(ge=1)] = None,
    ) -> dict:
        """返回已观测到的阶段事件及显式开启时记录的短期群聊正文；不含记忆或模型提示词。"""
        from pallas.core.foundation.task_body_observation import read_task_body

        page = await load_turns(turn_id=turn_id, bot_id=bot_id, group_id=group_id)
        if not page["items"]:
            raise HTTPException(status_code=404, detail="未在最近记录中找到该回合")
        body = await asyncio.to_thread(read_task_body, "turn", turn_id)
        response.headers["Cache-Control"] = "private, no-store"
        return {"ok": True, "data": {**page["items"][0], "truncated": page["truncated"], "body": body}}
