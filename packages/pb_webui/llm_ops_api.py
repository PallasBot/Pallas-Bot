"""LLM 会话 / 记忆 / Persona 运维控制台 API。"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Path, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from packages.pb_webui.console_openapi_models import LlmOpsConfigData as _LlmOpsConfigData
from packages.pb_webui.console_openapi_models import _ApiOkResponse
from pallas.product.persona.group_expression_profile import GroupExpressionProfile

if TYPE_CHECKING:
    from packages.pb_webui.config import Config


class _StickerLabelStatsData(BaseModel):
    total: int = 0
    sticker: int = 0
    not_sticker: int = 0
    current_version: int = 0
    low_confidence: int = 0


class _StickerLabelJobErrorData(BaseModel):
    job_id: str = ""
    created_at: float = 0
    state: str = ""
    error: str = ""


class _StickerLabelJobStatsData(BaseModel):
    pending: int = 0
    failed: int = 0
    recent_errors: list[_StickerLabelJobErrorData] = Field(default_factory=list)


class _StickerSelectionStats(BaseModel):
    requests: int
    selected: int
    no_match: int
    skipped: int
    failed: int


class _StickerLabelOverviewData(BaseModel):
    labels: _StickerLabelStatsData
    jobs: _StickerLabelJobStatsData
    vision: _StickerSelectionStats | None = None
    lazy_labels_paused: bool = False
    label_circuit_open: bool = False
    vlm_refine_avoided: int = 0
    vlm_refine_actual: int = 0
    send_hits: int = 0


class _StickerCatalogItemData(BaseModel):
    content_hash: str
    kind: Literal["sticker", "not_sticker"]
    description: str
    emotions: list[str]
    actions: list[str]
    tones: list[str]
    usage: list[str]
    avoid: list[str]
    confidence: float
    updated_at: int
    needs_review: bool
    has_preview: bool


class _StickerCatalogData(BaseModel):
    items: list[_StickerCatalogItemData]
    has_more: bool


class _StickerLabelRequeueBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["requeue"]


class _StickerLabelPauseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["pause"]
    paused: bool


class _StickerLabelClearBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["clear"]
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


StickerLabelMaintenanceBody = Annotated[
    _StickerLabelRequeueBody | _StickerLabelPauseBody | _StickerLabelClearBody,
    Field(discriminator="action"),
]


class _StickerLabelRequeueResult(BaseModel):
    requeued: int = 0
    queued: int = 0
    skipped: int = 0
    missing_cache: int = 0


class _StickerLabelPauseResult(BaseModel):
    lazy_labels_paused: bool


class _StickerLabelClearResult(BaseModel):
    cleared: bool


StickerLabelMaintenanceResult = _StickerLabelRequeueResult | _StickerLabelPauseResult | _StickerLabelClearResult


class _GroupStyleManageBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["collection", "injection", "clear", "rebuild"]
    bot_id: int | None = None
    group_id: int | None = None
    enabled: bool | None = None
    continue_learning: bool | None = None


class _GroupStyleGovernanceData(BaseModel):
    collection_enabled: bool
    injection_enabled: bool


class _SemanticStyleLabelData(BaseModel):
    interaction_actions: list[str] = Field(default_factory=list)
    semantic_relations: list[str] = Field(default_factory=list)
    intensity: str = "neutral"
    forms: list[str] = Field(default_factory=list)


class _SemanticStyleBehaviorStrategyData(BaseModel):
    scene: str = ""
    action: str = ""
    outcome: str = ""
    learning_type: Literal["observed", "self_reflection"] = "observed"
    count: int = 1


class _SemanticStyleExampleData(BaseModel):
    example_id: str
    created_at: int
    pair_relation: Literal["quoted", "adjacent"]
    trigger_text: str
    reply_text: str
    learning_type: Literal["observed", "self_reflection"] | None = None
    label: _SemanticStyleLabelData
    behavior_strategy: _SemanticStyleBehaviorStrategyData | None = None


class _SemanticStyleExamplesData(BaseModel):
    items: list[_SemanticStyleExampleData] = Field(default_factory=list)
    total: int = 0


class _SemanticStyleBehaviorPatternData(BaseModel):
    interaction_action: str = "agree"
    semantic_relation: str = "echo"
    form: str = "short"
    intensity: str = "neutral"
    count: int = 0
    representative_triggers: list[str] = Field(default_factory=list)
    injectable: bool = False


class _SemanticStyleContinuationPatternData(BaseModel):
    semantic_relation: str = "echo"
    form: str = "short"
    intensity: str = "neutral"
    count: int = 0
    representative_triggers: list[str] = Field(default_factory=list)
    injectable: bool = False


class _SemanticStyleGroupLearningData(BaseModel):
    bot_id: int
    group_id: int
    scene: str
    updated_at: int = 0
    sample_count: int = 0
    direct_example_count: int = 0
    direct_pair_count: int = 0
    rewrite_seed_count: int = 0
    intensity_counts: dict[str, int] = Field(default_factory=dict)
    form_counts: dict[str, int] = Field(default_factory=dict)
    rhythm_distribution: dict[str, float] = Field(default_factory=dict)
    style_anchor: str = ""
    behavior_strategies: list[_SemanticStyleBehaviorStrategyData] = Field(default_factory=list)
    behavior_patterns: list[_SemanticStyleBehaviorPatternData] = Field(default_factory=list)
    continuation_patterns: list[_SemanticStyleContinuationPatternData] = Field(default_factory=list)


class _SemanticStyleLearningGroupsData(BaseModel):
    items: list[_SemanticStyleGroupLearningData] = Field(default_factory=list)
    total: int = 0


class _SemanticStyleExampleUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: int = Field(ge=1)
    group_id: int = Field(ge=1)
    scene: str = Field(default="group_chat", min_length=1, max_length=64)
    trigger_text: str = Field(min_length=1, max_length=500)
    reply_text: str = Field(min_length=1, max_length=500)

    @field_validator("trigger_text", "reply_text")
    @classmethod
    def _require_non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class _BasePromptPreviewVersion(BaseModel):
    id: str
    mode: str = "append"
    builtin_sha256: str = ""
    updated_at: str = ""


class _BasePromptPreviewData(BaseModel):
    enabled: bool = False
    mode: str = "append"
    builtin_sha256: str = ""
    builtin_updated: bool = False
    updated_at: str = ""
    text_preview: str = ""
    versions: list[_BasePromptPreviewVersion] = Field(default_factory=list)


class _BasePromptSaveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["append", "replace"]
    text: str


class _BasePromptRestoreBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_id: str = Field(min_length=1)


class _BasePromptEnabledBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class _PromptPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: int = Field(ge=1)
    group_id: int | None = Field(default=None, ge=0)
    user_id: int = Field(default=0, ge=0)
    query_text: str = Field(default="", max_length=4000)


class _PromptTrialBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: int = Field(ge=1)
    group_id: int = Field(ge=1)
    user_id: int = Field(ge=0)
    system_prompt: str = Field(min_length=1)
    query_text: str = Field(min_length=1, max_length=4000)

    @field_validator("system_prompt", "query_text")
    @classmethod
    def _require_non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


def _assistant_text_from_provider_response(response: Any) -> str:
    message: Any = response
    if isinstance(response, dict):
        choices = response.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0]
            message = first.get("message") if isinstance(first, dict) else first
        if isinstance(message, dict):
            message = message.get("content", "")
    if isinstance(message, list):
        message = "".join(
            str(item.get("text") or "") if isinstance(item, dict) else str(item or "") for item in message
        )
    text = str(message or "").strip()
    if not text:
        raise ValueError("empty provider assistant content")
    return text


class _PromptOverrideBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["replace", "append", "disable"]
    content: str = Field(max_length=12000)


class _PromptOverridesBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: int = Field(ge=1)
    group_id: int = Field(ge=1)
    sections: dict[str, _PromptOverrideBody] = Field(default_factory=dict)


def _base_prompt_preview_summary(status: dict[str, Any]) -> dict[str, Any]:
    """把 base prompt 状态压成不含原文的预览安全摘要。"""
    text = str(status.get("text") or "")
    preview = text[:120] + ("…" if len(text) > 120 else "")
    versions = [
        {key: value for key, value in version.items() if key != "text"}
        for version in status.get("versions") or []
        if isinstance(version, dict)
    ]
    return {
        "enabled": bool(status.get("enabled", False)),
        "mode": str(status.get("mode") or "append"),
        "builtin_sha256": str(status.get("builtin_sha256") or ""),
        "builtin_updated": bool(status.get("builtin_updated", False)),
        "updated_at": str(status.get("updated_at") or ""),
        "text_preview": preview,
        "versions": versions,
    }


def semantic_style_example_response_item(example: Any) -> _SemanticStyleExampleData:
    strategy = getattr(example, "behavior_strategy", None)
    strategy_data = (
        _SemanticStyleBehaviorStrategyData.model_validate(strategy.model_dump(mode="json"))
        if strategy is not None
        else None
    )
    learning_type = strategy_data.learning_type if strategy_data is not None else None
    if bool(getattr(example, "bot_style_positive", False)):
        learning_type = "self_reflection"
        if strategy_data is not None:
            strategy_data = strategy_data.model_copy(update={"learning_type": learning_type})
    label = getattr(example, "label", None)
    label_data = _SemanticStyleLabelData(
        interaction_actions=list(getattr(label, "interaction_actions", []) or []),
        semantic_relations=list(getattr(label, "semantic_relations", []) or []),
        intensity=str(getattr(label, "intensity", "neutral") or "neutral"),
        forms=list(getattr(label, "forms", []) or []),
    )
    return _SemanticStyleExampleData(
        example_id=str(example.example_id),
        created_at=int(example.created_at),
        pair_relation=example.pair_relation,
        trigger_text=str(example.trigger_text),
        reply_text=str(example.reply_text),
        learning_type=learning_type,
        label=label_data,
        behavior_strategy=strategy_data,
    )


def semantic_style_examples_response_data(examples: list[Any]) -> dict[str, Any]:
    items = [semantic_style_example_response_item(example) for example in examples]
    return _SemanticStyleExamplesData(items=items, total=len(items)).model_dump(mode="json")


def register_llm_ops_router(
    router: APIRouter,
    *,
    x: str,
    plugin_config: Config,
    check_write_token,
) -> None:
    @router.get(f"{x}/common-config/llm/history/stats", include_in_schema=True)
    async def _llm_history_stats_get(
        bot_id: int | None = Query(default=None, ge=1),
        group_id: int | None = Query(default=None, ge=0),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> JSONResponse:
        from pallas.product.llm.ops_api import build_llm_history_stats

        try:
            data = await build_llm_history_stats(bot_id=bot_id, group_id=group_id, limit=limit)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/common-config/llm/history/session/clear", include_in_schema=True)
    async def _llm_history_session_clear(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.ops_api import clear_llm_history_session

        bot_id = int(body.get("bot_id") or 0)
        if bot_id <= 0:
            raise HTTPException(status_code=400, detail="bot_id required")
        group_id = body.get("group_id")
        user_id = body.get("user_id")
        try:
            data = await clear_llm_history_session(
                bot_id=bot_id,
                group_id=int(group_id) if group_id is not None else None,
                user_id=int(user_id) if user_id is not None else None,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/common-config/llm/history/session/inject", include_in_schema=True)
    async def _llm_history_session_inject(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.ops_api import inject_llm_history_message

        bot_id = int(body.get("bot_id") or 0)
        user_id = int(body.get("user_id") or 0)
        content = str(body.get("content") or "").strip()
        role = str(body.get("role") or "user").strip().lower()
        if bot_id <= 0 or user_id <= 0 or not content:
            raise HTTPException(status_code=400, detail="bot_id, user_id, content required")
        if role not in {"user", "assistant"}:
            raise HTTPException(status_code=400, detail="role must be user or assistant")
        try:
            data = await inject_llm_history_message(
                bot_id=bot_id,
                group_id=int(body["group_id"]) if body.get("group_id") is not None else None,
                user_id=user_id,
                content=content,
                role=role,  # type: ignore[arg-type]
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if not data.get("ok"):
            raise HTTPException(status_code=400, detail="session inject rejected or unavailable")
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/common-config/llm/history/session/compact", include_in_schema=True)
    async def _llm_history_session_compact(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.ops_api import compact_llm_history_session

        bot_id = int(body.get("bot_id") or 0)
        user_id = int(body.get("user_id") or 0)
        summary = str(body.get("summary") or "").strip()
        if bot_id <= 0 or user_id <= 0 or not summary:
            raise HTTPException(status_code=400, detail="bot_id, user_id, summary required")
        keep = body.get("keep_messages")
        try:
            data = await compact_llm_history_session(
                bot_id=bot_id,
                group_id=int(body["group_id"]) if body.get("group_id") is not None else None,
                user_id=user_id,
                summary=summary,
                keep_messages=int(keep) if keep is not None else None,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if not data.get("ok"):
            raise HTTPException(status_code=400, detail="compact rejected or unavailable")
        return JSONResponse({"ok": True, "data": data})

    @router.get(f"{x}/common-config/llm/session", include_in_schema=True)
    async def _llm_session_ops_config_get() -> JSONResponse:
        from pallas.product.llm.ops_api import get_llm_session_ops_config

        return JSONResponse({"ok": True, "data": get_llm_session_ops_config().model_dump()})

    @router.put(
        f"{x}/common-config/llm/session",
        include_in_schema=True,
        response_model=_ApiOkResponse[_LlmOpsConfigData],
    )
    async def _llm_session_ops_config_put(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.console.webui.env_sections import apply_webui_env_section_patch
        from pallas.product.llm.ops_api import get_llm_session_ops_config, session_ops_patch_dict

        try:
            patch = session_ops_patch_dict(dict(body or {}))
            application = apply_webui_env_section_patch("llm", patch)["application"]
            data = get_llm_session_ops_config().model_dump()
            data["application"] = application
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.get(f"{x}/common-config/llm/memory", include_in_schema=True)
    async def _llm_memory_ops_config_get() -> JSONResponse:
        from pallas.product.llm.ops_api import get_llm_memory_ops_config

        return JSONResponse({"ok": True, "data": get_llm_memory_ops_config().model_dump()})

    @router.put(
        f"{x}/common-config/llm/memory",
        include_in_schema=True,
        response_model=_ApiOkResponse[_LlmOpsConfigData],
    )
    async def _llm_memory_ops_config_put(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.console.webui.env_sections import apply_webui_env_section_patch
        from pallas.product.llm.ops_api import get_llm_memory_ops_config, memory_ops_patch_dict

        try:
            patch = memory_ops_patch_dict(dict(body or {}))
            application = apply_webui_env_section_patch("llm", patch)["application"]
            data = get_llm_memory_ops_config().model_dump()
            data["application"] = application
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.get(f"{x}/llm/conversation-kernel/memory/stats", include_in_schema=True)
    async def _llm_memory_stats_get(
        bot_id: int | None = Query(default=None, ge=1),
        group_id: int | None = Query(default=None, ge=0),
    ) -> JSONResponse:
        from pallas.product.llm.ops_api import build_memory_stats

        try:
            data = await build_memory_stats(bot_id=bot_id, group_id=group_id)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.get(f"{x}/llm/conversation-kernel/memory/timeline", include_in_schema=True)
    async def _llm_memory_timeline_get(
        bot_id: int = Query(..., ge=1),
        group_id: int | None = Query(default=None, ge=0),
        category: str = Query(default="", max_length=32),
        query: str = Query(default="", max_length=160),
        limit: int = Query(default=100, ge=1, le=300),
        changes_only: bool = Query(default=False),
    ) -> JSONResponse:
        from pallas.product.llm.memory.timeline import build_memory_timeline

        try:
            data = await build_memory_timeline(
                bot_id=bot_id,
                group_id=group_id,
                category=category.strip(),
                query=query.strip(),
                limit=limit,
                changes_only=changes_only,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.get(f"{x}/llm/conversation-kernel/memory/trash", include_in_schema=True)
    async def _llm_memory_trash_get(
        bot_id: int = Query(..., ge=1),
        group_id: int | None = Query(default=None, ge=0),
    ) -> JSONResponse:
        from pallas.product.llm.memory.trash import list_memory_trash

        try:
            items = await asyncio.to_thread(list_memory_trash, bot_id, group_id)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": {"items": items, "count": len(items)}})

    @router.post(f"{x}/llm/conversation-kernel/memory/trash/restore", include_in_schema=True)
    async def _llm_memory_trash_restore(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.memory.timeline import record_memory_event
        from pallas.product.llm.memory.trash import restore_memory_trash

        trash_id = str(body.get("trash_id") or "").strip()
        bot_id = int(body.get("bot_id") or 0)
        if not trash_id or bot_id <= 0:
            raise HTTPException(status_code=400, detail="trash_id and bot_id required")
        data = await restore_memory_trash(trash_id, bot_id=bot_id)
        if data is None:
            raise HTTPException(status_code=404, detail="未找到可恢复的记忆条目或恢复失败")
        entry = data.get("entry") or {}
        group_id = int(body.get("group_id") or entry.get("group_id") or 0)
        record_memory_event(
            bot_id=bot_id,
            group_id=group_id,
            category="memory",
            action="restored",
            title=str(entry.get("content") or "")[:160],
            summary=str(entry.get("content") or ""),
            metadata={"trash_id": trash_id, "source": str(entry.get("source") or "")},
        )
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/llm/conversation-kernel/memory/trash/purge", include_in_schema=True)
    async def _llm_memory_trash_purge(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.memory.trash import purge_memory_trash

        trash_id = str(body.get("trash_id") or "").strip()
        bot_id = int(body.get("bot_id") or 0)
        if not trash_id or bot_id <= 0:
            raise HTTPException(status_code=400, detail="trash_id and bot_id required")
        ok = await asyncio.to_thread(purge_memory_trash, trash_id, bot_id=bot_id)
        if not ok:
            raise HTTPException(status_code=404, detail="未找到回收站条目")
        return JSONResponse({"ok": True, "data": {"purged": True}})

    @router.post(f"{x}/llm/conversation-kernel/memory/retrieve", include_in_schema=True)
    async def _llm_memory_retrieve_post(body: dict[str, Any]) -> JSONResponse:
        from pallas.product.llm.ops_api import preview_memory_retrieve

        bot_id = int(body.get("bot_id") or 0)
        query = str(body.get("query") or "").strip()
        if bot_id <= 0 or not query:
            raise HTTPException(status_code=400, detail="bot_id and query required")
        try:
            data = await preview_memory_retrieve(
                bot_id,
                int(body["group_id"]) if body.get("group_id") is not None else None,
                query,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/llm/conversation-kernel/memory/clear", include_in_schema=True)
    async def _llm_memory_clear_post(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.ops_api import clear_memory_entries

        bot_id = int(body.get("bot_id") or 0)
        if bot_id <= 0:
            raise HTTPException(status_code=400, detail="bot_id required")
        try:
            data = await clear_memory_entries(
                bot_id=bot_id,
                group_id=int(body["group_id"]) if body.get("group_id") is not None else None,
                dry_run=bool(body.get("dry_run")),
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/llm/conversation-kernel/memory/lifecycle", include_in_schema=True)
    async def _llm_memory_lifecycle_post(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.ops_api import apply_memory_lifecycle

        entry_id = int(body.get("id") or 0)
        action = str(body.get("action") or "").strip().lower()
        if entry_id <= 0:
            raise HTTPException(status_code=400, detail="id required")
        if action not in {"reinforce", "weaken", "freeze", "unfreeze", "forget"}:
            raise HTTPException(status_code=400, detail="invalid action")
        if action == "forget":
            from pallas.product.llm.ops_api import forget_memory_entry

            bot_id = int(body.get("bot_id") or 0) or None
            dry_run = bool(body.get("dry_run") or body.get("preview_only"))
            try:
                forgotten = await forget_memory_entry(entry_id, bot_id=bot_id, dry_run=dry_run)
            except Exception as e:  # noqa: BLE001
                raise HTTPException(status_code=500, detail=str(e)) from e
            if forgotten is None:
                raise HTTPException(status_code=404, detail="未找到该记忆条目")
            return JSONResponse({"ok": True, "data": forgotten})
        tags = body.get("entity_tags")
        try:
            data = apply_memory_lifecycle(
                entry_id,
                action=action,  # type: ignore[arg-type]
                entity_tags=[str(t) for t in tags] if isinstance(tags, list) else None,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.get(f"{x}/llm/conversation-kernel/memory/preferences", include_in_schema=True)
    async def _llm_memory_preferences_get(
        bot_id: int | None = Query(default=None, ge=1),
        group_id: int | None = Query(default=None, ge=0),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> JSONResponse:
        from pallas.product.llm.ops_api import list_memory_preferences

        items = list_memory_preferences(bot_id=bot_id, group_id=group_id, limit=limit)
        return JSONResponse({"ok": True, "data": {"items": items, "count": len(items)}})

    @router.post(f"{x}/llm/conversation-kernel/memory/preferences", include_in_schema=True)
    async def _llm_memory_preferences_upsert(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.ops_api import upsert_memory_preference

        bot_id = int(body.get("bot_id") or 0)
        rule = str(body.get("rule") or "").strip()
        if bot_id <= 0 or not rule:
            raise HTTPException(status_code=400, detail="bot_id and rule required")
        try:
            data = upsert_memory_preference(
                bot_id=bot_id,
                group_id=int(body["group_id"]) if body.get("group_id") is not None else None,
                rule=rule,
                polarity=str(body.get("polarity") or "do"),
                context=str(body.get("context") or ""),
                pref_id=str(body.get("id") or "").strip() or None,
                is_active=bool(body.get("is_active", True)),
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/llm/conversation-kernel/memory/preferences/delete", include_in_schema=True)
    async def _llm_memory_preferences_delete(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.ops_api import delete_memory_preference

        pref_id = str(body.get("id") or "").strip()
        if not pref_id:
            raise HTTPException(status_code=400, detail="id required")
        ok = delete_memory_preference(pref_id)
        if not ok:
            raise HTTPException(status_code=404, detail="preference not found")
        return JSONResponse({"ok": True, "data": {"id": pref_id}})

    @router.get(f"{x}/llm/conversation-kernel/memory/entities", include_in_schema=True)
    async def _llm_memory_entities_get(
        bot_id: int = Query(..., ge=1),
        group_id: int | None = Query(default=None, ge=0),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> JSONResponse:
        from pallas.product.llm.ops_api import list_memory_entity_summaries_async

        try:
            items = await list_memory_entity_summaries_async(bot_id=bot_id, group_id=group_id, limit=limit)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": {"items": items, "count": len(items)}})

    @router.get(f"{x}/llm/conversation-kernel/mid-term", include_in_schema=True)
    async def _llm_mid_term_get(
        bot_id: int = Query(..., ge=1),
        group_id: int | None = Query(default=None, ge=0),
        user_id: int | None = Query(default=None, ge=1),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> JSONResponse:
        from pallas.product.llm.ops_api import list_mid_term_summaries

        try:
            items = await list_mid_term_summaries(
                bot_id=bot_id,
                group_id=group_id,
                user_id=user_id,
                limit=limit,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": {"items": items, "count": len(items)}})

    @router.post(f"{x}/llm/conversation-kernel/mid-term/delete", include_in_schema=True)
    async def _llm_mid_term_delete(
        body: dict[str, Any],
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        try:
            bot_id = int(body.get("bot_id") or 0)
            group_id = int(body.get("group_id") or 0)
            user_id = int(body.get("user_id") or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="invalid numeric fields") from None
        message_id = str(body.get("message_id") or "").strip()
        if bot_id <= 0 or user_id <= 0 or not message_id:
            raise HTTPException(status_code=400, detail="bot_id, user_id and message_id required")
        from pallas.product.llm.ops_api import delete_mid_term_summary

        ok = await delete_mid_term_summary(
            bot_id=bot_id, group_id=group_id or None, user_id=user_id, message_id=message_id
        )
        if not ok:
            raise HTTPException(status_code=404, detail="未找到该会话摘要")
        return JSONResponse({"ok": True, "data": {"deleted": True}})

    @router.get(f"{x}/common-config/llm/persona/export", include_in_schema=True)
    async def _llm_persona_export_get(
        bot_id: int = Query(..., ge=1),
        group_id: int | None = Query(default=None, ge=0),
        plain_text: str = Query(default="", description="编译用人设原文；可空"),
        mode: str = Query(default="normal"),
    ) -> JSONResponse:
        from pallas.product.persona.bundle_export import build_persona_asset_bundle_v1

        try:
            data = await build_persona_asset_bundle_v1(
                bot_id,
                group_id,
                plain_text,
                mode=mode,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data.model_dump(mode="json")})

    @router.post(f"{x}/common-config/llm/persona/prompt-preview", include_in_schema=True)
    async def _llm_persona_prompt_preview_post(body: _PromptPreviewBody) -> JSONResponse:
        from pallas.product.llm.prompt_preview import build_prompt_preview

        try:
            data = await build_prompt_preview(
                bot_id=body.bot_id,
                group_id=body.group_id,
                user_id=body.user_id,
                query_text=body.query_text,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/common-config/llm/persona/prompt-preview/try", include_in_schema=True)
    async def _llm_persona_prompt_preview_try_post(
        body: _PromptTrialBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.config import get_llm_config
        from pallas.product.llm.provider_client import LlmProviderError, complete_chat_message

        cfg = get_llm_config()
        model = str(cfg.llm_model or "").strip()
        started = time.monotonic()
        try:
            response = await complete_chat_message(
                messages=[
                    {"role": "system", "content": body.system_prompt},
                    {"role": "user", "content": body.query_text},
                ],
                model=model,
                options={"temperature": 0.2, "max_tokens": 512},
                tools=None,
                cfg=cfg,
                task="llm_prompt_preview",
            )
            text = _assistant_text_from_provider_response(response)
        except LlmProviderError as e:
            raise HTTPException(status_code=502, detail=str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({
            "ok": True,
            "data": {
                "text": text,
                "model": model,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "test_call": True,
            },
        })

    @router.get(f"{x}/common-config/llm/persona/prompt-overrides", include_in_schema=True)
    async def _llm_persona_prompt_overrides_get(
        bot_id: int = Query(..., ge=1),
        group_id: int = Query(..., ge=1),
    ) -> JSONResponse:
        from pallas.product.llm.assembler.prompt_overrides import load_prompt_overrides

        sections = load_prompt_overrides(bot_id=bot_id, group_id=group_id)
        return JSONResponse({"ok": True, "data": sections})

    @router.put(f"{x}/common-config/llm/persona/prompt-overrides", include_in_schema=True)
    async def _llm_persona_prompt_overrides_put(
        body: _PromptOverridesBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.assembler.prompt_overrides import save_prompt_overrides

        saved = save_prompt_overrides(
            bot_id=body.bot_id,
            group_id=body.group_id,
            sections=body.sections,
        )
        response_sections = {
            section_id: (value.model_dump() if hasattr(value, "model_dump") else value)
            for section_id, value in saved.items()
        }
        return JSONResponse({"ok": True, "data": response_sections})

    @router.delete(
        f"{x}/common-config/llm/persona/prompt-overrides/persona",
        include_in_schema=True,
        response_model=_ApiOkResponse[dict[str, _PromptOverrideBody]],
    )
    async def _llm_persona_prompt_override_delete(
        bot_id: int = Query(..., ge=1),
        group_id: int = Query(..., ge=1),
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm.assembler.prompt_overrides import clear_core_persona_override

        data = clear_core_persona_override(bot_id=bot_id, group_id=group_id)
        return JSONResponse({"ok": True, "data": data})

    @router.get(
        f"{x}/common-config/llm/persona/semantic-style-examples",
        include_in_schema=True,
        response_model=_ApiOkResponse[_SemanticStyleExamplesData],
    )
    async def _llm_persona_semantic_style_examples_get(
        bot_id: int = Query(..., ge=1),
        group_id: int = Query(..., ge=1),
        scene: str = Query(default="group_chat", min_length=1, max_length=64),
        limit: int = Query(default=20, ge=1, le=50),
    ) -> JSONResponse:
        from pallas.product.llm import repeater_semantic_style

        try:
            examples = await asyncio.to_thread(
                repeater_semantic_style.list_semantic_style_examples,
                bot_id=bot_id,
                group_id=group_id,
                scene=scene,
                limit=limit,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": semantic_style_examples_response_data(examples)})

    @router.get(
        f"{x}/common-config/llm/persona/semantic-style-groups",
        include_in_schema=True,
        response_model=_ApiOkResponse[_SemanticStyleLearningGroupsData],
    )
    async def _llm_persona_semantic_style_groups_get(
        query: str = Query(default="", max_length=200),
        limit: int = Query(default=50, ge=1, le=100),
    ) -> JSONResponse:
        from pallas.product.llm import repeater_semantic_style

        try:
            items = await asyncio.to_thread(
                repeater_semantic_style.list_semantic_style_learning_groups,
                query=query,
                limit=limit,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": {"items": items, "total": len(items)}})

    @router.put(
        f"{x}/common-config/llm/persona/semantic-style-examples/{{example_id}}",
        include_in_schema=True,
        response_model=_ApiOkResponse[_SemanticStyleExampleData],
    )
    async def _llm_persona_semantic_style_example_put(
        example_id: str,
        body: _SemanticStyleExampleUpdateBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm import repeater_semantic_style

        try:
            updated = await asyncio.to_thread(
                repeater_semantic_style.update_semantic_style_example,
                example_id,
                bot_id=body.bot_id,
                group_id=body.group_id,
                scene=body.scene,
                trigger_text=body.trigger_text,
                reply_text=body.reply_text,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if updated is None:
            raise HTTPException(status_code=404, detail="semantic style example not found")
        return JSONResponse({"ok": True, "data": semantic_style_example_response_item(updated).model_dump(mode="json")})

    @router.delete(
        f"{x}/common-config/llm/persona/semantic-style-examples/{{example_id}}",
        include_in_schema=True,
    )
    async def _llm_persona_semantic_style_example_delete(
        example_id: str,
        bot_id: int = Query(..., ge=1),
        group_id: int = Query(..., ge=1),
        scene: str = Query(default="group_chat", min_length=1, max_length=64),
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm import repeater_semantic_style

        try:
            deleted = await asyncio.to_thread(
                repeater_semantic_style.delete_semantic_style_example,
                example_id,
                bot_id=bot_id,
                group_id=group_id,
                scene=scene,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        if not deleted:
            raise HTTPException(status_code=404, detail="semantic style example not found")
        return JSONResponse({"ok": True, "data": {"deleted": True, "example_id": example_id}})

    @router.get(
        f"{x}/common-config/llm/persona/group-style",
        include_in_schema=True,
        response_model=_ApiOkResponse[GroupExpressionProfile],
    )
    async def _llm_persona_group_style_get(
        bot_id: int | None = Query(
            default=None,
            ge=1,
            description="Bot QQ；提供后合并对应 bot/group/scene 的 semantic snapshot",
        ),
        group_id: int = Query(..., ge=1),
        scene: str = Query(default="group_chat", min_length=1, max_length=64),
    ) -> dict[str, Any]:
        from pallas.core.foundation.db import make_group_config_repository
        from pallas.product.llm import repeater_semantic_style
        from pallas.product.persona.group_expression_profile import resolve_group_expression_profile

        try:
            config = await make_group_config_repository().get(group_id)
            style_profile = getattr(config, "style_profile", None) if config is not None else None
            semantic_profile = None
            if bot_id is not None:
                await asyncio.to_thread(repeater_semantic_style.refresh_semantic_style_cache)
                semantic_profile = repeater_semantic_style.cached_semantic_style_profile(
                    bot_id,
                    group_id,
                    scene,
                )
            profile = resolve_group_expression_profile(
                style_profile if isinstance(style_profile, dict) else None,
                semantic_profile,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return {"ok": True, "data": profile.model_dump(mode="json")}

    @router.get(
        f"{x}/common-config/llm/persona/group-style/manage",
        include_in_schema=True,
        response_model=_ApiOkResponse[_GroupStyleGovernanceData],
    )
    async def _llm_persona_group_style_manage_get(
        bot_id: int = Query(..., ge=1, description="Bot QQ"),
        group_id: int = Query(..., ge=1, description="群号"),
    ) -> JSONResponse:
        from pallas.product.persona.style_governance import group_style_status

        try:
            data = group_style_status(bot_id=bot_id, group_id=group_id)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.post(
        f"{x}/common-config/llm/persona/group-style/manage",
        include_in_schema=True,
        response_model=_ApiOkResponse[_GroupStyleGovernanceData],
    )
    async def _llm_persona_group_style_manage_post(
        body: _GroupStyleManageBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        bot_id = body.bot_id
        group_id = body.group_id
        if bot_id is None or group_id is None or bot_id <= 0 or group_id <= 0:
            raise HTTPException(status_code=422, detail="bot_id 和 group_id 必须同时提供")
        from pallas.product.persona import style_governance

        try:
            if body.action == "collection":
                if body.enabled is None:
                    raise HTTPException(status_code=422, detail="enabled 必填")
                data = await style_governance.set_group_style_collection(
                    group_id=group_id,
                    enabled=body.enabled,
                )
            elif body.action == "injection":
                if body.enabled is None:
                    raise HTTPException(status_code=422, detail="enabled 必填")
                data = await style_governance.set_group_style_injection(
                    bot_id=bot_id,
                    group_id=group_id,
                    enabled=body.enabled,
                )
            else:
                if body.action == "clear":
                    data = await style_governance.clear_group_style(
                        group_id=group_id,
                        continue_learning=True if body.continue_learning is None else body.continue_learning,
                    )
                else:
                    from pallas.product.persona.group_style_refresh import refresh_group_style_profile

                    await refresh_group_style_profile(group_id)
                    data = style_governance.group_style_status(bot_id=bot_id, group_id=group_id)
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.get(
        f"{x}/common-config/llm/persona/base-prompt",
        include_in_schema=True,
        response_model=_ApiOkResponse[_BasePromptPreviewData],
    )
    async def _llm_persona_base_prompt_get() -> JSONResponse:
        from pallas.product.persona.base_prompt_override import base_prompt_override_status

        try:
            data = _base_prompt_preview_summary(base_prompt_override_status())
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/common-config/llm/persona/base-prompt/content", include_in_schema=True)
    async def _llm_persona_base_prompt_content(
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.persona.base_prompt_override import base_prompt_override_status

        try:
            data = base_prompt_override_status(include_builtin=True)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/common-config/llm/persona/base-prompt/save", include_in_schema=True)
    async def _llm_persona_base_prompt_save(
        body: _BasePromptSaveBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.persona.base_prompt_override import save_base_prompt_override
        from pallas.product.persona.compile_persona_prompt import resolve_base_system_prompt_path

        baseline = ""
        path = resolve_base_system_prompt_path()
        try:
            baseline = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        except OSError:
            baseline = ""
        try:
            data = save_base_prompt_override(mode=body.mode, text=body.text, builtin_text=baseline)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/common-config/llm/persona/base-prompt/restore", include_in_schema=True)
    async def _llm_persona_base_prompt_restore(
        body: _BasePromptRestoreBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.persona.base_prompt_override import restore_base_prompt_override

        try:
            data = restore_base_prompt_override(version_id=body.version_id)
        except KeyError as e:
            raise HTTPException(status_code=404, detail="未找到该版本") from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/common-config/llm/persona/base-prompt/clear", include_in_schema=True)
    async def _llm_persona_base_prompt_clear(
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.persona.base_prompt_override import clear_base_prompt_override

        try:
            clear_base_prompt_override()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": {"cleared": True}})

    @router.post(f"{x}/common-config/llm/persona/base-prompt/enabled", include_in_schema=True)
    async def _llm_persona_base_prompt_enabled(
        body: _BasePromptEnabledBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.persona.base_prompt_override import set_base_prompt_override_enabled

        try:
            data = set_base_prompt_override_enabled(enabled=body.enabled)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.get(
        f"{x}/common-config/llm/persona/sticker-labels",
        include_in_schema=True,
        response_model=_ApiOkResponse[_StickerLabelOverviewData],
    )
    async def _sticker_label_overview_get() -> JSONResponse:
        from pallas.product.llm.sticker_label_observability import build_sticker_label_overview

        try:
            data = await build_sticker_label_overview()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(e)) from e
        return JSONResponse({"ok": True, "data": data})

    @router.get(
        f"{x}/common-config/llm/persona/sticker-labels/items",
        include_in_schema=True,
        response_model=_ApiOkResponse[_StickerCatalogData],
    )
    async def _sticker_catalog_get(
        status: Literal["review", "sticker", "not_sticker", "all"] = Query(default="review"),
        q: str = Query(default="", max_length=100),
        limit: int = Query(default=24, ge=1, le=48),
        offset: int = Query(default=0, ge=0, le=10000),
    ) -> _ApiOkResponse[_StickerCatalogData]:
        from pallas.product.llm.sticker_catalog import list_sticker_catalog

        result = await list_sticker_catalog(status=status, query=q, limit=limit, offset=offset)
        return _ApiOkResponse(ok=True, data=_StickerCatalogData.model_validate(result))

    @router.get(
        f"{x}/common-config/llm/persona/sticker-labels/items/{{content_hash}}/preview",
        include_in_schema=True,
        response_class=Response,
        responses={200: {"content": {"image/png": {"schema": {"type": "string", "format": "binary"}}}}},
    )
    async def _sticker_catalog_preview_get(
        content_hash: str = Path(pattern=r"^[0-9a-f]{64}$"),
    ) -> Response:
        from pallas.product.llm.sticker_catalog import get_sticker_catalog_preview

        preview = await get_sticker_catalog_preview(content_hash)
        if preview is None:
            raise HTTPException(status_code=404, detail="没有可预览的本地表情")
        return Response(
            content=preview,
            media_type="image/png",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.post(
        f"{x}/common-config/llm/persona/sticker-labels/manage",
        include_in_schema=True,
        response_model=_ApiOkResponse[StickerLabelMaintenanceResult],
    )
    async def _sticker_label_maintenance_post(
        body: StickerLabelMaintenanceBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.product.llm import sticker_label_observability

        action = body.action
        if action == "requeue":
            return JSONResponse({"ok": True, "data": await sticker_label_observability.requeue_stale_sticker_labels()})
        if action == "pause":
            paused = sticker_label_observability.set_lazy_sticker_labels_paused(body.paused)
            return JSONResponse({"ok": True, "data": {"lazy_labels_paused": paused}})
        if action == "clear":
            cleared = await sticker_label_observability.clear_sticker_label(body.content_hash)
            return JSONResponse({"ok": True, "data": {"cleared": cleared}})
        raise HTTPException(status_code=400, detail="action must be requeue, pause, or clear")
