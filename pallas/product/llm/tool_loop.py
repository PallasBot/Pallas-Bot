"""Bot 内核：本地 tool 多轮补全。"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from nonebot import logger

from pallas.product.llm.availability import LlmChatExitGateError
from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.event_observation import record_provider_prompt_hit
from pallas.product.llm.message_guard import with_system_instruction
from pallas.product.llm.provider_client import complete_chat_message
from pallas.product.llm.provider_client.errors import LlmProviderError
from pallas.product.llm.tools.arguments import (
    MAX_TOOL_CALLS_PER_RESPONSE,
    normalize_and_validate_tool_arguments,
    parse_tool_arguments_strict,
)
from pallas.product.llm.tools.context import ToolInvokeContext
from pallas.product.llm.tools.contracts import tool_result_delivered
from pallas.product.llm.tools.registry import execute_tool_async
from pallas.product.llm.tools.retry_history import retry_skip_reason
from pallas.product.llm.turn_budget import (
    LlmTurnBudget,
    LlmTurnBudgetExceeded,
    await_within_budget,
    budget_trace_fields,
)
from pallas.product.llm.turn_telemetry import telemetry_metadata

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def parse_tool_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def tool_result_message(call_id: str, name: str, result: dict[str, Any]) -> dict[str, Any]:
    content = json.dumps({"tool": name, "result": result}, ensure_ascii=False)
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def assistant_history_message(message: dict[str, Any]) -> dict[str, Any]:
    """把 provider 助手消息压成下一轮 messages；保留 reasoning_content 供 thinking 模式回传。"""
    out: dict[str, Any] = {
        "role": "assistant",
        "content": message.get("content") or "",
    }
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        out["tool_calls"] = tool_calls
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning.strip():
        out["reasoning_content"] = reasoning
    return out


def tool_names_from_schemas(schemas: list[Any]) -> list[str]:
    names: list[str] = []
    for item in schemas:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else {}
        name = str(fn.get("name") or item.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names[:24]


def offered_tool_names(schemas: list[Any]) -> set[str]:
    """本轮开放集合的 registry 名（兼容 provider 名与 registry 名两种写法，不截断）。"""
    from pallas.product.llm.tools.registry import from_provider_tool_name

    names: set[str] = set()
    for item in schemas:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else {}
        raw = str(fn.get("name") or item.get("name") or "").strip()
        if not raw:
            continue
        names.add(raw)
        names.add(from_provider_tool_name(raw))
    return names


def _activate_names_from_tool_result(
    tool_name: str, result: dict[str, Any], context: ToolInvokeContext | None = None
) -> list[str]:
    from pallas.product.llm.tools.registry import LlmToolSource, tool_can_activate

    if tool_name != "tools.find" or result.get("ok") is not True:
        return []
    source = _tool_spec_by_name(tool_name)
    if source is None or source.source != LlmToolSource.BUILTIN or not tool_can_activate(source, context):
        return []
    payload = result.get("result")
    if not isinstance(payload, dict):
        return []
    raw = payload.get("activate")
    matches = payload.get("matches")
    if not isinstance(raw, list) or not isinstance(matches, list):
        return []
    matched = [row.get("name") for row in matches if isinstance(row, dict)]
    names: list[str] = []
    for item in raw:
        name = str(item or "").strip()
        if not name or name == tool_name or name not in matched or name in names:
            continue
        spec = _tool_spec_by_name(name)
        if spec and tool_can_activate(spec, context):
            names.append(name)
    return names


def _merge_activated_tool_schemas(
    schemas: list[Any],
    activated: list[str],
) -> list[Any]:
    from pallas.product.llm.tools.contracts import ToolCatalogSelection, ToolCatalogSnapshot
    from pallas.product.llm.tools.registry import (
        catalog_entry_for_spec,
        list_registered_tools,
        openai_schemas_from_catalog,
        to_provider_tool_name,
        tool_spec_is_eligible,
    )

    if not activated:
        return schemas
    existing = {to_provider_tool_name(name) for name in tool_names_from_schemas(schemas)}
    existing.update(tool_names_from_schemas(schemas))
    wanted = {str(name).strip() for name in activated if str(name).strip()}
    specs = [spec for spec in list_registered_tools() if spec.name in wanted and tool_spec_is_eligible(spec)]
    if not specs:
        return schemas
    extra = openai_schemas_from_catalog(
        ToolCatalogSnapshot(
            tools=[catalog_entry_for_spec(spec) for spec in specs],
            selection=ToolCatalogSelection(tools_enabled=True, schema_count=len(specs)),
        )
    )
    merged = list(schemas)
    for item in extra:
        fn = item.get("function") if isinstance(item.get("function"), dict) else {}
        name = str(fn.get("name") or "").strip()
        if name and name not in existing:
            merged.append(item)
            existing.add(name)
    return merged


def _tool_spec_by_name(name: str):
    from pallas.product.llm.tools.registry import list_registered_tools

    for spec in list_registered_tools():
        if spec.name == name:
            return spec
    return None


def _is_side_effecting_tool(name: str) -> bool:
    from pallas.product.llm.tools.contracts import ToolCapability

    spec = _tool_spec_by_name(name)
    if spec is None:
        return False
    return ToolCapability.SIDE_EFFECTING.value in (spec.capabilities or frozenset())


def _is_query_tool(name: str) -> bool:
    from pallas.product.llm.tools.inventory import is_query_tool
    from pallas.product.llm.tools.registry import from_provider_tool_name

    spec = _tool_spec_by_name(from_provider_tool_name(name))
    return bool(spec is not None and is_query_tool(spec))


def _tool_call_signature(name: str, args: dict[str, Any]) -> str:
    return json.dumps(
        {"name": str(name or "").strip(), "args": args},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


_TOOL_FAILURE_CONTRACT = (
    "【工具结果约束】上一轮有工具调用失败或未执行。不要声称已成功、已完成或已派发；"
    "按工具结果如实说明，缺少必填参数时先自然追问，必要时修正参数后重试一次。"
)
_FINAL_ANSWER_INSTRUCTION = (
    "根据已经取得的工具结果，按你平时的说话语气直接回答当前问题；"
    "有依据就给结论，没查全或工具失败就自然直说，不要用客服腔或系统报错口吻；"
    "不要继续调用工具，也不要输出 PASS。"
)
_CLOSING_NARROW_INSTRUCTION = (
    "当前已接近最后一轮收口，不要再发起查询或动作工具；"
    "请基于已有结果按平时语气直接回复，必要时仅使用 chat.reply 收尾，不要用客服腔。"
)
_FALLBACK_MEDIA_UNAVAILABLE = "这下没唤起来，过会儿再叫我吧。"
_FALLBACK_SOCIAL_UNAVAILABLE = "刚没查上群里这边的名单，晚点再看吧。"
_FALLBACK_EMPTY_TOOL_CLOSURE = "刚查了一圈还没捞全，你换个问法或者等会儿再问我。"


class _SameUserDriftCancelError(LlmChatExitGateError):
    """同用户在等待模型或工具期间明确取消，用于立即打断 provider 重试链。"""


def narrow_schemas_for_closing_round(schemas: list[Any], reply_tool_name: str) -> list[Any]:
    """临近收口轮时收窄工具集：仅保留显式回复工具，关闭继续查询与动作。"""
    from pallas.product.llm.tools.registry import from_provider_tool_name

    narrowed: list[Any] = []
    for item in schemas:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else {}
        raw = str(fn.get("name") or item.get("name") or "").strip()
        if raw and from_provider_tool_name(raw) == reply_tool_name:
            narrowed.append(item)
    return narrowed


_RETRYABLE_TOOL_ERRORS = frozenset({
    "tool_timeout",
    "timeout",
    "network_error",
    "temporarily_unavailable",
    "rate_limited",
    "web_search_failed",
})
_RETRYABLE_TOOL_ERROR_MARKERS = ("timeout", "timed out", "temporarily unavailable", "rate limit")


def is_retryable_tool_failure(spec: Any, result: Any) -> bool:
    if spec is None or not isinstance(result, dict) or bool(result.get("ok", True)):
        return False
    from pallas.product.llm.tools.contracts import ToolCapability

    capabilities = getattr(spec, "capabilities", None) or frozenset()
    if ToolCapability.READ_ONLY.value not in capabilities or ToolCapability.SIDE_EFFECTING.value in capabilities:
        return False
    error = str(result.get("error") or "").strip().lower()
    if not error:
        return False
    return error in _RETRYABLE_TOOL_ERRORS or any(marker in error for marker in _RETRYABLE_TOOL_ERROR_MARKERS)


def _query_result_stats(result: dict[str, Any]) -> tuple[bool, bool]:
    payload = result.get("result") if isinstance(result.get("result"), dict) else result
    if "count" not in payload:
        for key in ("matches", "items", "results"):
            rows = payload.get(key)
            if isinstance(rows, list):
                return bool(rows), not rows
        return False, False
    try:
        count = int(payload.get("count") or 0)
    except (TypeError, ValueError):
        return False, False
    return count > 0, count == 0


def has_query_content(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(has_query_content(item) for item in value.values())
    if isinstance(value, list):
        return any(has_query_content(item) for item in value)
    return bool(value)


def has_query_evidence(name: str, payload: dict[str, Any]) -> bool:
    if (
        payload.get("found") is False
        or payload.get("ambiguous") is True
        or payload.get("count") in (0, "0")
        or payload.get("message_count") in (0, "0")
    ):
        return False
    if name == "web.fetch":
        return isinstance(payload.get("text"), str) and bool(payload["text"].strip())
    if name == "web.search":
        results = payload.get("results")
        return isinstance(results, list) and any(
            isinstance(row, dict) and (has_query_content(row.get("title")) or has_query_content(row.get("snippet")))
            for row in results
        )
    if name == "social.master.info" and isinstance(payload.get("master_in_group"), bool):
        return True
    if name == "person.profile.query":
        return bool(
            has_query_content(payload.get("profile"))
            or has_query_content(payload.get("display_name"))
            or has_query_content(payload.get("facts"))
        )
    for key in ("results", "items", "matches", "hits", "messages", "facts", "masters", "operators", "enemies", "lines"):
        if key in payload:
            rows = payload[key]
            return isinstance(rows, list) and has_query_content(rows)
    fields = (
        "text",
        "content",
        "summary",
        "value",
        "version",
        "iso",
        "message",
        "answer",
        "operator",
        "enemy",
        "skill",
    )
    return any(has_query_content(payload.get(key)) for key in fields)


def record_query_evidence(signals: dict[str, bool], name: str, payload: Any) -> None:
    if name.startswith(("tools.", "task.")) or name in {"chat.reply", "agent.delegate"}:
        return
    if not isinstance(payload, dict) or payload.get("dispatched"):
        return
    # False 仅允许如实报告查无结果；同一轮后续空查询不覆盖已有资料。
    hit = has_query_evidence(name, payload)
    signals["query_evidence"] = hit or signals.get("query_evidence", False)
    if name in {"web.search", "web.fetch"}:
        signals["web_evidence"] = hit or signals.get("web_evidence", False)


def resolve_visible_reply_after_tools(
    *,
    freeform_content: str,
    reply_texts: list[str],
    side_effect_ok: bool,
    visible_delivery_ok: bool = False,
    tool_call_count: int,
) -> tuple[str, str]:
    """动作与开口拆分：有 chat.reply 用其文本；仅明确投递用户后才抑制自由文本。"""
    if tool_call_count <= 0:
        return freeform_content, "generate"
    if reply_texts:
        # 最后一次 chat.reply；空串表示显式静默。
        text = str(reply_texts[-1] or "").strip()
        if not text:
            if visible_delivery_ok or side_effect_ok:
                return "", "silence_after_side_effect"
            return "", "chat.reply"
        return text, "chat.reply"
    if visible_delivery_ok:
        return "", "silence_after_side_effect"
    if side_effect_ok and not str(freeform_content or "").strip():
        return "", "silence_after_side_effect"
    return freeform_content, "generate"


def summarize_tool_result(result: dict[str, Any]) -> dict[str, Any]:
    ok = bool(result.get("ok", True)) if isinstance(result, dict) else True
    error = str(result.get("error") or "").strip() if isinstance(result, dict) else ""
    payload = result.get("result") if isinstance(result, dict) else result
    preview = ""
    if isinstance(payload, dict):
        summary = str(payload.get("summary") or "").strip()
        command_text = str(payload.get("command_text") or "").strip()
        if summary:
            preview = summary
        elif command_text:
            preview = f"已执行「{command_text}」"
        else:
            preview = json.dumps(payload, ensure_ascii=False)
    elif payload is None:
        preview = ""
    else:
        preview = str(payload)
    if len(preview) > 160:
        preview = preview[:159].rstrip() + "…"
    return {
        "ok": ok,
        "error": error or None,
        "result_preview": preview or None,
    }


def build_working_messages(
    *,
    system_prompt: str | None,
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    working: list[dict[str, Any]] = []
    system_parts = [str(system_prompt or "").strip()]
    for item in messages:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip()
        content = item.get("content")
        if not role:
            continue
        if role.lower() == "system":
            system_parts.append(str(content or "").strip())
            continue
        working.append({"role": role, "content": content if content is not None else ""})
    system = "\n\n".join(part for part in system_parts if part)
    if system:
        working.insert(0, {"role": "system", "content": system})
    return working


def inference_options_from_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    meta = metadata if isinstance(metadata, dict) else {}
    options: dict[str, Any] = {}
    if meta.get("temperature") is not None:
        try:
            options["temperature"] = float(meta["temperature"])
        except (TypeError, ValueError):
            pass
    if meta.get("token_count") is not None:
        try:
            options["num_predict"] = int(meta["token_count"])
        except (TypeError, ValueError):
            pass
    effort = str(meta.get("model_effort") or "").strip().lower()
    if effort:
        options["model_effort"] = effort
    return options


def resolve_model(metadata: dict[str, Any] | None, *, cfg: LlmConfig) -> str:
    meta = metadata if isinstance(metadata, dict) else {}
    for key in ("resolved_model", "model"):
        raw = str(meta.get(key) or "").strip()
        if raw:
            return raw
    from pallas.product.llm.providers_store import resolve_endpoint_for_task

    task = str(meta.get("task") or "llm_chat").strip() or "llm_chat"
    endpoint = resolve_endpoint_for_task(task)
    if endpoint is not None and endpoint.model:
        return endpoint.model
    return str(cfg.llm_model or "").strip()


async def complete_with_tool_loop(
    *,
    system_prompt: str | None,
    messages: list[dict[str, Any]],
    metadata: dict[str, Any] | None = None,
    cfg: LlmConfig | None = None,
    exit_gate: Callable[..., Awaitable[None]] | None = None,
    turn_budget: LlmTurnBudget | None = None,
) -> tuple[str, dict[str, Any]]:
    c = cfg or get_llm_config()
    meta = metadata if isinstance(metadata, dict) else {}
    tool_schemas = meta.get("tool_schemas") if isinstance(meta.get("tool_schemas"), list) else []
    tools_enabled = bool(meta.get("tools_enabled")) and bool(tool_schemas) and bool(c.llm_tools_enabled)
    working = build_working_messages(system_prompt=system_prompt, messages=messages)
    task = str(meta.get("task") or "llm_chat").strip() or "llm_chat"
    side_effect_started = False
    candidate_vision: dict[str, str] = {}
    query_signals: dict[str, bool] = {}
    reply_inputs: dict[str, object] = {}
    reply_texts: list[str] = []
    agent_trace: dict[str, Any] = {}

    async def check_exit_gate() -> None:
        if exit_gate is not None:
            await exit_gate(side_effect_started=side_effect_started)
        if cancel_reason := current_user_cancel_reason():
            raise _SameUserDriftCancelError(cancel_reason, side_effect_started=side_effect_started)

    async def complete_active_chat_message(*args, **kwargs):
        nonlocal reply_inputs
        await check_exit_gate()
        if exit_gate is not None or drift_enabled:
            kwargs["exit_gate"] = check_exit_gate
        if turn_budget is not None:
            kwargs["turn_budget"] = turn_budget
        result = await complete_chat_message(*args, **kwargs)
        await check_exit_gate()
        # 同批工具尚未执行，不能为本次生成的对白背书；已选中的 chat.reply 保留生成时的输入。
        reply_inputs = {**candidate_vision, **query_signals}
        if not reply_texts:
            agent_trace.update(reply_inputs)
        return result

    from pallas.product.llm.providers_store import find_provider, resolve_endpoint_for_task
    from pallas.product.llm.tools.registry import from_provider_tool_name
    from pallas.product.llm.vision_messages import metadata_has_vision, prepare_messages_for_provider_capabilities

    # 只在原始提问处注图，保留后续工具结果。
    has_image = metadata_has_vision(meta)
    original_end = len(working)
    user_text = ""
    if original_end > 0:
        last = working[original_end - 1]
        content = last.get("content")
        if isinstance(content, str):
            user_text = content
        elif isinstance(meta.get("vision_plain_text"), str):
            user_text = str(meta.get("vision_plain_text") or "")
    model = resolve_model(meta, cfg=c)
    primary_endpoint = resolve_endpoint_for_task(task)
    provider_row = find_provider(primary_endpoint.provider_id) if primary_endpoint is not None else None

    async def prepare_candidate_messages(candidate_messages, endpoint, candidate_model):
        row = find_provider(endpoint.provider_id) if endpoint is not None else None
        candidate_vision.clear()
        prepared = await prepare_messages_for_provider_capabilities(
            candidate_messages[:original_end] if has_image else candidate_messages,
            metadata=meta,
            provider_row=row,
            model=candidate_model,
            user_text=user_text,
            turn_budget=turn_budget,
            vision_trace=candidate_vision,
        )
        return prepared + candidate_messages[original_end:] if has_image else prepared

    if primary_endpoint is None:
        working = await await_within_budget(
            lambda: prepare_candidate_messages(working, None, model),
            turn_budget,
        )
        prepare_candidate = None
    else:
        prepare_candidate = prepare_candidate_messages

    if isinstance(metadata, dict) and provider_row is not None:
        from pallas.product.llm.providers_store import provider_capabilities

        metadata.setdefault("provider_capabilities", provider_capabilities(provider_row, model))

    # 在选定实际请求模型后读取档位，避免备用模型继承主模型配置。
    options = inference_options_from_metadata(meta)
    telemetry_context = telemetry_metadata(meta)
    telemetry_kwargs = {"telemetry_context": telemetry_context} if telemetry_context else {}
    if provider_row is not None:
        from pallas.product.llm.providers_store import provider_request_method

        method = provider_request_method(provider_row)
        if method:
            options["request_method"] = method
    context = ToolInvokeContext.from_payload(meta, turn_budget=turn_budget)
    drift_enabled = bool(
        context is not None
        and context.group_id is not None
        and context.group_id > 0
        and context.user_id > 0
        and not meta.get("offline_replay")
        and not meta.get("notification_kind")
    )
    drift_anchor: tuple[int, int] | None = None
    last_injected_drift_seq: int | None = None
    if drift_enabled and context is not None:
        from pallas.product.llm.group_activity import capture_turn_drift_anchor

        raw_anchor = meta.get("turn_drift_anchor")
        if (
            isinstance(raw_anchor, (tuple, list))
            and len(raw_anchor) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in raw_anchor)
        ):
            drift_anchor = (raw_anchor[0], raw_anchor[1])
        else:
            drift_anchor = capture_turn_drift_anchor(context.group_id, source_message_id=context.message_id)
        if drift_anchor is not None:
            last_injected_drift_seq = drift_anchor[1]

    def current_user_cancel_reason() -> str:
        if not drift_enabled or context is None:
            return ""
        from pallas.product.llm.group_activity import same_user_cancel_reason

        return same_user_cancel_reason(
            context.group_id,
            user_id=context.user_id,
            source_message_id=context.message_id,
            anchor=drift_anchor,
        )

    def finish_user_cancelled(reason: str) -> tuple[str, dict[str, Any]]:
        agent_trace["status"] = "skipped"
        agent_trace["user_cancel_reason"] = reason
        agent_trace["reply_source"] = "generate"
        agent_trace["final_stage"] = "generate"
        logger.info(
            "LLM tool loop stopped early due to same-user cancel [{}] in group [{}]",
            reason,
            context.group_id if context is not None else None,
        )
        return "", {"role": "assistant", "content": "", "_agent_trace": agent_trace}

    def inject_same_user_drift_note() -> None:
        nonlocal last_injected_drift_seq
        if not drift_enabled or context is None or drift_anchor is None:
            return
        from pallas.product.llm.group_activity import (
            format_same_user_drift_note,
            same_user_messages_after_anchor,
        )

        newer = same_user_messages_after_anchor(
            context.group_id,
            user_id=context.user_id,
            source_message_id=context.message_id,
            anchor=drift_anchor,
            after_seq=last_injected_drift_seq,
        )
        if not newer:
            return
        last_injected_drift_seq = newer[-1].seq
        note = format_same_user_drift_note(newer)
        if not note:
            return
        working.append({"role": "user", "content": note})
        agent_trace["drift_notes_injected"] = int(agent_trace.get("drift_notes_injected") or 0) + 1

    if tools_enabled and context is not None:
        from pallas.product.llm.tools.pending_args import (
            pending_tool_draft,
            remember_pending_tool_draft,
        )

        missing_map = meta.get("missing_required_params")
        if (
            isinstance(missing_map, dict)
            and len(missing_map) == 1
            and pending_tool_draft(context.bot_id, context.group_id, context.user_id) is None
        ):
            missing_tool, fields = next(iter(missing_map.items()))
            missing_fields = (
                tuple(str(item).strip() for item in fields if str(item).strip())
                if isinstance(fields, (list, tuple))
                else ()
            )
            if missing_fields and missing_tool in offered_tool_names(tool_schemas):
                remember_pending_tool_draft(
                    context,
                    str(missing_tool).strip(),
                    {},
                    missing_required=missing_fields,
                    source_text=user_text,
                )
    from pallas.product.llm.tools.background import drain_background_tool_events

    background_events = drain_background_tool_events(context)
    if background_events:
        from pallas.product.llm.assembler import ChatPromptAssembler, ToolPromptContext

        if working and str(working[0].get("role") or "") == "system":
            working[0] = {
                **working[0],
                "content": ChatPromptAssembler.with_tool_context(
                    str(working[0].get("content") or ""), ToolPromptContext(background_events=background_events)
                ),
            }
        else:
            original_end += 1
            working.insert(
                0,
                {
                    "role": "system",
                    "content": ChatPromptAssembler.with_tool_context(
                        "", ToolPromptContext(background_events=background_events)
                    ),
                },
            )

    if not tools_enabled:
        record_provider_prompt_hit(working)
        try:
            last_message = await complete_active_chat_message(
                working,
                model=model,
                options=options,
                tools=None,
                cfg=c,
                task=task,
                prepare_candidate_messages=prepare_candidate,
                **telemetry_kwargs,
            )
        except _SameUserDriftCancelError as exc:
            return finish_user_cancelled(exc.reason)
        if cancel_reason := current_user_cancel_reason():
            return finish_user_cancelled(cancel_reason)
        content = str(last_message.get("content", "") or "").strip()
        assistant_message = dict(last_message)
        assistant_message.pop("_agent_trace", None)
        assistant_message.setdefault("role", "assistant")
        assistant_message["content"] = content
        provider_trace = last_message.get("_provider_trace")
        if isinstance(provider_trace, dict):
            agent_trace["provider_calls"] = [provider_trace]
        if agent_trace:
            assistant_message["_agent_trace"] = agent_trace
        return content, assistant_message

    from pallas.product.llm.task_metrics import record_bot_llm_task, record_tool_outcome

    max_rounds = max(1, int(c.llm_tools_max_rounds))
    last_message: dict[str, Any] = {}
    from pallas.product.llm.tools.patterns import MEDIA_REQUESTS, restore_song_qualifier
    from pallas.product.llm.tools.pending_args import remember_tool_input

    schema_names = tool_names_from_schemas(tool_schemas)
    prefer_required = str(meta.get("tool_choice_prefer") or "").strip().lower() == "required"
    required_media = (
        prefer_required
        and len(schema_names) == 1
        and from_provider_tool_name(schema_names[0]) in (*MEDIA_REQUESTS, "sing.play")
    )
    social_tool_required = prefer_required and any(name.startswith(("social.", "social__")) for name in schema_names)
    ask_before_call = bool(meta.get("ask_before_call"))
    selection_source = str(meta.get("selection_source") or "").strip().lower()
    direct_wake = None
    if selection_source == "wake" and task == "llm_chat" and not meta.get("offline_replay"):
        from pallas.product.llm.tools.wake_consent import direct_wake_message

        direct_wake = direct_wake_message(meta.get("wake_consent"), schema_names)
        if direct_wake is None:
            content = "未能设置提醒，请检查提醒内容和时间。"
            return content, {"role": "assistant", "content": content}
    # 命令类工具：动作与开口拆分
    if schema_names and working and str(working[0].get("role") or "") == "system":
        from pallas.product.llm.assembler import ChatPromptAssembler, ToolPromptContext

        mention_tokens_enabled = any(from_provider_tool_name(str(name)).startswith("social.") for name in schema_names)
        pending_payload = None
        stored_summaries: list[dict[str, Any]] = []
        if context is not None:
            from pallas.product.llm.tools.pending_args import pending_tool_draft, pending_tool_payload
            from pallas.product.llm.tools.result_store import stored_tool_result_summaries

            pending_payload = pending_tool_payload(
                pending_tool_draft(context.bot_id, context.group_id, context.user_id)
            )
            stored_summaries = stored_tool_result_summaries(context.bot_id, context.group_id, context.user_id)
        working[0] = {
            **working[0],
            "content": ChatPromptAssembler.with_tool_context(
                str(working[0].get("content") or ""),
                ToolPromptContext(
                    action_tools_enabled=True,
                    ask_before_call=ask_before_call or selection_source == "soft_recall",
                    missing_required_params=dict(meta.get("missing_required_params") or {}),
                    mention_tokens_enabled=mention_tokens_enabled,
                    pending_tool_call=pending_payload,
                    media_correction=meta.get("media_correction"),
                    query_followup=meta.get("query_followup"),
                    implicit_query=selection_source == "implicit_query",
                    stored_tool_results=stored_summaries,
                ),
            ),
        }
    tool_selection = {
        "source": selection_source,
        "soft_recall_confidence": int(meta.get("soft_recall_confidence") or 0),
        "semantic_recall_confidence": int(meta.get("semantic_recall_confidence") or 0),
        "semantic_recall_candidates": list(meta.get("semantic_recall_candidates") or []),
    }
    missing_required_params = dict(meta.get("missing_required_params") or {})
    if missing_required_params:
        tool_selection["missing_required_params"] = missing_required_params
    agent_trace.update({
        "final_stage": "generate",
        "tool_call_count": 0,
        "proposed_tool_call_count": 0,
        "rounds": [],
        "status": "success",
        "tool_loop_enabled": True,
        "tool_schema_count": len(tool_schemas),
        "tool_names": schema_names,
        "activated_tools": list(meta.get("activated_tools") or []),
        "background_results": background_events,
        "tool_selection": tool_selection,
        "successful_query_call_count": 0,
        "successful_side_effect_call_count": 0,
        "dispatched_command_count": 0,
        "successful_delivery_call_count": 0,
        "failed_tool_call_count": 0,
        "query_tool_failed_count": 0,
        "query_tool_empty_count": 0,
        "query_tool_hit_count": 0,
        "duplicate_tool_call_blocked": 0,
        "query_budget_blocked": 0,
        "tool_call_limit_blocked": 0,
        "invalid_arguments_rejected": 0,
        "tool_retry_count": 0,
        "provider_calls": [],
    })
    side_effect_ok = False
    visible_delivery_ok = False
    chat_reply_injected = False
    social_tool_succeeded = False
    tool_call_signatures: set[str] = set()
    completed_side_effect_signatures: set[str] = set()
    query_call_counts: dict[str, int] = {}
    retried_tools: set[str] = set()
    last_query_previews: dict[str, str] = {}
    force_final_answer = False
    completed_tool_calls = 0
    non_reply_tool_calls = 0
    turn_action_untrusted = False
    turn_truncated = False
    turn_action_ambiguous = False
    failure_notice_sent = False
    budget_stop_reason = "deadline_exceeded"

    from pallas.product.llm.tools.reply import CHAT_REPLY_NAME, extract_chat_reply_text

    def colloquial_empty_fallback(*, stage: str) -> str:
        logger.warning(
            "LLM tool loop got empty closing reply at [{}] after [{}] tool call(s), using colloquial fallback",
            stage,
            int(agent_trace.get("tool_call_count") or 0),
        )
        return _FALLBACK_EMPTY_TOOL_CLOSURE

    def required_tool_closed_reply(
        *,
        status: str,
        message_source: dict[str, Any],
        round_trace_item: dict[str, Any] | None = None,
        is_media: bool = False,
        record_no_call: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        content = _FALLBACK_MEDIA_UNAVAILABLE if is_media else _FALLBACK_SOCIAL_UNAVAILABLE
        logger.info(
            "LLM tool loop closed fail-closed with status [{}] for task [{}]",
            status,
            task,
        )
        agent_trace["status"] = status
        agent_trace["reply_source"] = status
        agent_trace["final_stage"] = status
        if round_trace_item is not None:
            agent_trace["rounds"].append(round_trace_item)
        assistant_message = dict(message_source)
        assistant_message.setdefault("role", "assistant")
        assistant_message["content"] = content
        assistant_message["_agent_trace"] = agent_trace
        if record_no_call:
            record_bot_llm_task(task, "tool_session_no_call")
        return content, assistant_message

    def budget_allow_reply() -> bool:
        """保守降级：本 turn 有未执行拒绝/失败 / 截断 / 结果不明时不复用既有 chat.reply。"""
        return not (turn_action_untrusted or turn_truncated or turn_action_ambiguous)

    def finish_without_llm(*, reason: str = "deadline_exceeded") -> tuple[str, dict[str, Any]]:
        """预算耗尽时不再请求模型：只用可信的 chat.reply 或诚实沉默收尾。"""
        if social_tool_required and not social_tool_succeeded:
            content, reply_source = "", "required_tool_missing"
        elif budget_allow_reply():
            content, reply_source = resolve_visible_reply_after_tools(
                freeform_content="",
                reply_texts=reply_texts,
                side_effect_ok=side_effect_ok,
                visible_delivery_ok=visible_delivery_ok,
                tool_call_count=int(agent_trace.get("tool_call_count") or 0),
            )
        else:
            content, reply_source = "", "budget_truncated"
        agent_trace["status"] = "budget_exhausted"
        agent_trace["reply_source"] = reply_source
        agent_trace["final_stage"] = "budget_exhausted"
        agent_trace["budget_completed_tool_calls"] = completed_tool_calls
        agent_trace.update(budget_trace_fields(turn_budget, reason=reason, side_effect_started=side_effect_started))
        assistant_message = {"role": "assistant", "content": content, "_agent_trace": agent_trace}
        return content, assistant_message

    def handle_post_tool_no_output(round_number: int) -> tuple[str, dict[str, Any]]:
        tool_calls_done = int(agent_trace.get("tool_call_count") or 0)
        content, reply_source = resolve_visible_reply_after_tools(
            freeform_content="",
            reply_texts=reply_texts,
            side_effect_ok=side_effect_ok,
            visible_delivery_ok=visible_delivery_ok,
            tool_call_count=tool_calls_done,
        )
        final_stage = reply_source
        if not content and reply_source == "generate" and tool_calls_done > 0:
            content = colloquial_empty_fallback(stage="provider_no_output")
            reply_source = "max_rounds_fallback"
            final_stage = "max_rounds_fallback"
        agent_trace["rounds"].append({"round": round_number, "tool_calls": [], "calls": []})
        agent_trace["reply_source"] = reply_source
        agent_trace["final_stage"] = final_stage
        assistant_message = {"role": "assistant", "content": content, "_agent_trace": agent_trace}
        record_bot_llm_task(task, "tool_session_called")
        return content, assistant_message

    def add_system_instruction(instruction: str) -> None:
        nonlocal original_end, working
        updated = with_system_instruction(working, instruction)
        original_end += len(updated) - len(working)
        working = updated

    async def complete_final_answer(round_number: int) -> tuple[str, dict[str, Any]]:
        if social_tool_required and not social_tool_succeeded:
            return required_tool_closed_reply(
                status="required_tool_missing",
                message_source=last_message,
                record_no_call=True,
            )
        if cancel_reason := current_user_cancel_reason():
            return finish_user_cancelled(cancel_reason)
        closing_messages = with_system_instruction(working, _FINAL_ANSWER_INSTRUCTION)
        record_provider_prompt_hit(closing_messages)
        try:
            final_message = await complete_active_chat_message(
                closing_messages,
                model=model,
                options=dict(options),
                tools=None,
                cfg=c,
                task=task,
                prepare_candidate_messages=prepare_candidate,
                **telemetry_kwargs,
            )
        except _SameUserDriftCancelError as exc:
            return finish_user_cancelled(exc.reason)
        except LlmTurnBudgetExceeded as exc:
            budget_stop_reason = exc.reason
            return finish_without_llm(reason=budget_stop_reason)
        except LlmProviderError as exc:
            if exc.failure_class == "no_output" and int(agent_trace.get("tool_call_count") or 0) > 0:
                return handle_post_tool_no_output(round_number)
            raise
        if cancel_reason := current_user_cancel_reason():
            return finish_user_cancelled(cancel_reason)
        provider_trace = final_message.get("_provider_trace")
        if isinstance(provider_trace, dict):
            agent_trace["provider_calls"].append(provider_trace)
        final_round = {"round": round_number, "tool_calls": [], "calls": []}
        freeform = str(final_message.get("content", "") or "").strip()
        tool_calls_done = int(agent_trace.get("tool_call_count") or 0)
        content, reply_source = resolve_visible_reply_after_tools(
            freeform_content=freeform,
            reply_texts=reply_texts,
            side_effect_ok=side_effect_ok,
            visible_delivery_ok=visible_delivery_ok,
            tool_call_count=tool_calls_done,
        )
        final_stage = "final_answer"
        if not content and reply_source == "generate" and not freeform and tool_calls_done > 0:
            content = colloquial_empty_fallback(stage="final_answer")
            reply_source = "max_rounds_fallback"
            final_stage = "max_rounds_fallback"
        agent_trace["rounds"].append(final_round)
        agent_trace["reply_source"] = reply_source
        agent_trace["final_stage"] = final_stage
        assistant_message = dict(final_message)
        assistant_message.setdefault("role", "assistant")
        assistant_message["content"] = content
        assistant_message["_agent_trace"] = agent_trace
        record_bot_llm_task(task, "tool_session_called")
        return content, assistant_message

    total_rounds = max(2, max_rounds)
    for round_idx in range(total_rounds):
        if turn_budget is not None and (turn_budget.expired() or turn_budget.http_attempts_exhausted()):
            budget_stop_reason = "deadline_exceeded" if turn_budget.expired() else "http_attempts_exhausted"
            return finish_without_llm(reason=budget_stop_reason)
        if cancel_reason := current_user_cancel_reason():
            return finish_user_cancelled(cancel_reason)
        if force_final_answer:
            return await complete_final_answer(round_idx + 1)
        round_options = dict(options)
        if prefer_required and round_idx == 0:
            round_options["tool_choice"] = "required"
        # provider 请求前冻结独立快照：等待期间外部改写 metadata schema 不影响本次请求与开放集合
        round_tool_schemas = copy.deepcopy(tool_schemas)
        request_messages = working
        approaching_last_round = (
            round_idx == total_rounds - 1
            and non_reply_tool_calls > 0
            and not direct_wake
            and not (social_tool_required and not social_tool_succeeded)
        )
        if approaching_last_round:
            narrowed = narrow_schemas_for_closing_round(round_tool_schemas, CHAT_REPLY_NAME)
            if not narrowed:
                return await complete_final_answer(round_idx + 1)
            round_tool_schemas = narrowed
            request_messages = with_system_instruction(working, _CLOSING_NARROW_INSTRUCTION)
        round_offered_names = offered_tool_names(round_tool_schemas)
        if direct_wake:
            last_message = direct_wake
        else:
            record_provider_prompt_hit(request_messages)
            try:
                last_message = await complete_active_chat_message(
                    request_messages,
                    model=model,
                    options=round_options,
                    tools=round_tool_schemas,
                    cfg=c,
                    task=task,
                    prepare_candidate_messages=prepare_candidate,
                    **telemetry_kwargs,
                )
            except _SameUserDriftCancelError as exc:
                return finish_user_cancelled(exc.reason)
            except LlmTurnBudgetExceeded as exc:
                budget_stop_reason = exc.reason
                return finish_without_llm(reason=budget_stop_reason)
            except LlmProviderError as exc:
                if exc.failure_class == "no_output" and int(agent_trace.get("tool_call_count") or 0) > 0:
                    if social_tool_required and not social_tool_succeeded:
                        return required_tool_closed_reply(
                            status="required_tool_missing",
                            message_source=last_message,
                            record_no_call=True,
                        )
                    return handle_post_tool_no_output(round_idx + 1)
                raise
        if cancel_reason := current_user_cancel_reason():
            return finish_user_cancelled(cancel_reason)
        provider_trace = last_message.get("_provider_trace")
        if isinstance(provider_trace, dict):
            agent_trace["provider_calls"].append(provider_trace)
        tool_calls = last_message.get("tool_calls")
        round_trace: dict[str, Any] = {"round": round_idx + 1, "tool_calls": [], "calls": []}
        if not isinstance(tool_calls, list) or not tool_calls:
            if (social_tool_required and not social_tool_succeeded) or (required_media and round_idx == 0):
                return required_tool_closed_reply(
                    status="required_tool_missing",
                    message_source=last_message,
                    round_trace_item=round_trace,
                    is_media=bool(required_media and round_idx == 0),
                    record_no_call=True,
                )
            freeform = str(last_message.get("content", "") or "").strip()
            if round_idx == 0 and selection_source == "implicit_query" and "web.search" in round_offered_names:
                from pallas.product.llm.tools.pending_args import remember_weather_question

                remember_weather_question(context, user_text, freeform)
            tool_calls_done = int(agent_trace.get("tool_call_count") or 0)
            content, reply_source = resolve_visible_reply_after_tools(
                freeform_content=freeform,
                reply_texts=reply_texts,
                side_effect_ok=side_effect_ok,
                visible_delivery_ok=visible_delivery_ok,
                tool_call_count=tool_calls_done,
            )
            if not content and reply_source == "generate" and not freeform and tool_calls_done > 0:
                content = colloquial_empty_fallback(stage="no_tool_calls")
                reply_source = "max_rounds_fallback"
            agent_trace["reply_source"] = reply_source
            if force_final_answer:
                agent_trace["final_stage"] = "final_answer"
            if not force_final_answer and reply_source != "generate":
                agent_trace["final_stage"] = reply_source
            assistant_message = dict(last_message)
            assistant_message.setdefault("role", "assistant")
            assistant_message["content"] = content
            agent_trace["rounds"].append(round_trace)
            assistant_message["_agent_trace"] = agent_trace
            if tool_calls_done <= 0:
                record_bot_llm_task(task, "tool_session_no_call")
                if ask_before_call or selection_source == "soft_recall":
                    record_bot_llm_task(task, "soft_recall_ask_no_call")
            else:
                record_bot_llm_task(task, "tool_session_called")
            return content, assistant_message

        working.append(assistant_history_message(last_message))
        budget_stop = False
        user_cancel_stop = ""
        round_had_failure = False
        for call_index, call in enumerate(tool_calls, start=1):
            if not isinstance(call, dict):
                continue
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            tool_name = str(fn.get("name") or call.get("name") or "").strip()
            if not tool_name:
                continue
            # 工具开始前只按 deadline 止损；HTTP 次数用尽不阻止已提出的合法工具。
            if turn_budget is not None and turn_budget.expired():
                turn_truncated = True
                budget_stop_reason = "deadline_exceeded"
                budget_stop = True
                break
            from pallas.product.llm.tools.registry import from_provider_tool_name

            resolved_name = from_provider_tool_name(tool_name)
            call_id = str(call.get("id") or tool_name)
            args, args_error = parse_tool_arguments_strict(fn.get("arguments"))
            effective_args = args
            pending_missing_arguments = False
            restored_pending = False
            call_retry_count = 0
            retry_skipped = ""
            round_trace["tool_calls"].append(resolved_name)
            agent_trace["proposed_tool_call_count"] = int(agent_trace.get("proposed_tool_call_count") or 0) + 1
            is_query = _is_query_tool(resolved_name)
            is_side_effect = _is_side_effecting_tool(resolved_name)
            not_offered = resolved_name not in round_offered_names
            over_response_limit = call_index > MAX_TOOL_CALLS_PER_RESPONSE
            if context is not None and not not_offered and not args_error and not over_response_limit:
                from pallas.product.llm.tools.pending_args import merge_pending_tool_arguments

                effective_args, restored_pending = merge_pending_tool_arguments(
                    context.bot_id,
                    context.group_id,
                    context.user_id,
                    resolved_name,
                    args,
                )
            tool_spec = _tool_spec_by_name(resolved_name) if not not_offered else None
            validation_errors = {}
            if tool_spec is not None and not args_error and not over_response_limit:
                if resolved_name == "sing.request_song":
                    effective_args = restore_song_qualifier(str(meta.get("user_text") or user_text), effective_args)
                effective_args, validation_errors = normalize_and_validate_tool_arguments(
                    tool_spec.parameters, effective_args
                )
            requested_background = False
            if (
                tool_spec is not None
                and not validation_errors
                and tool_spec.background_ok
                and "background" in effective_args
            ):
                requested_background = bool(effective_args.pop("background"))
            call_signature = _tool_call_signature(resolved_name, effective_args)
            query_count = query_call_counts.get(resolved_name, 0)
            blocked_reason = ""
            if over_response_limit:
                blocked_reason = "too_many_tool_calls"
                agent_trace["tool_call_limit_blocked"] = int(agent_trace.get("tool_call_limit_blocked") or 0) + 1
            elif call_signature in tool_call_signatures:
                blocked_reason = "duplicate_tool_call"
                agent_trace["duplicate_tool_call_blocked"] = (
                    int(agent_trace.get("duplicate_tool_call_blocked") or 0) + 1
                )
            elif is_query and (query_count >= 2 or sum(query_call_counts.values()) >= 3):
                blocked_reason = "query_budget_exceeded"
                agent_trace["query_budget_blocked"] = int(agent_trace.get("query_budget_blocked") or 0) + 1
            argument_error_result: dict[str, Any] | None = None
            if not not_offered and not blocked_reason:
                if args_error:
                    agent_trace["invalid_arguments_rejected"] = (
                        int(agent_trace.get("invalid_arguments_rejected") or 0) + 1
                    )
                    argument_error_result = {
                        "ok": False,
                        "error": args_error,
                        "result": {"tool": resolved_name},
                    }
                elif validation_errors:
                    agent_trace["invalid_arguments_rejected"] += 1
                    argument_error_result = {
                        "ok": False,
                        "error": "invalid_tool_arguments",
                        "result": {"tool": resolved_name, "invalid_params": validation_errors},
                    }
            background_names = {str(name).strip() for name in (meta.get("background_tool_names") or [])}
            run_in_background = resolved_name in background_names or requested_background
            already_completed = (
                not not_offered
                and blocked_reason == "duplicate_tool_call"
                and call_signature in completed_side_effect_signatures
            )
            if not_offered:
                tool_result = {"ok": False, "error": "tool_not_offered"}
            elif blocked_reason:
                tool_result = {"ok": False, "error": blocked_reason}
                if already_completed:
                    tool_result["result"] = {"already_completed": True}
                force_final_answer = True
            elif argument_error_result is not None:
                tool_result = argument_error_result
            else:
                from pallas.product.llm.tools.pending_args import (
                    missing_required_arguments,
                    remember_pending_tool_draft,
                )

                validate_required = resolved_name not in {CHAT_REPLY_NAME, "tools.find"}
                missing_args = (
                    missing_required_arguments(tool_spec, effective_args)
                    if tool_spec is not None and validate_required
                    else ()
                )
                if missing_args:
                    pending_missing_arguments = True
                    if context is not None:
                        remember_pending_tool_draft(
                            context,
                            resolved_name,
                            effective_args,
                            missing_required=missing_args,
                            source_text=user_text,
                        )
                    tool_result = {
                        "ok": False,
                        "error": "missing_required_arguments",
                        "result": {
                            "tool": resolved_name,
                            "missing_required": list(missing_args),
                            "provided": sorted(effective_args.keys()),
                        },
                    }
                else:
                    invoke_context = context
                    if context:
                        consent_map: dict[str, Any] = {}
                        for consent_key in ("wake_consent", "approval_consent"):
                            raw_consent = meta.get(consent_key)
                            if isinstance(raw_consent, dict):
                                consent_map.update(raw_consent)
                        if resolved_name in consent_map and consent_map.get(resolved_name) == effective_args:
                            invoke_context = replace(context, approved_tools=frozenset({resolved_name}))
                    execute_kwargs = {"context": invoke_context}
                    if run_in_background:
                        execute_kwargs["background"] = True
                    try:
                        await check_exit_gate()
                    except _SameUserDriftCancelError as exc:
                        user_cancel_stop = exc.reason
                        break
                    # 门禁 await 期间可能已过 deadline：真正执行前再查一次，未启动即 0 调用。
                    if turn_budget is not None and turn_budget.expired():
                        turn_truncated = True
                        budget_stop_reason = "deadline_exceeded"
                        budget_stop = True
                        break
                    # 到这里才算真实启动：去重、计数与副作用标记都反映真实执行。
                    tool_call_signatures.add(call_signature)
                    agent_trace["tool_call_count"] = int(agent_trace.get("tool_call_count") or 0) + 1
                    if resolved_name != CHAT_REPLY_NAME:
                        non_reply_tool_calls += 1
                    if is_query:
                        query_call_counts[resolved_name] = query_count + 1
                    if is_side_effect:
                        side_effect_started = True
                    while True:
                        try:
                            tool_result = await execute_tool_async(resolved_name, effective_args, **execute_kwargs)
                        except LlmTurnBudgetExceeded as exc:
                            # 工具内部独立模型调用耗尽预算：结果不明，保守止损，不撤销已发生的副作用。
                            turn_action_ambiguous = True
                            budget_stop_reason = exc.reason
                            budget_stop = True
                            break
                        try:
                            await check_exit_gate()
                        except _SameUserDriftCancelError as exc:
                            user_cancel_stop = exc.reason
                            break
                        retryable = is_retryable_tool_failure(tool_spec, tool_result)
                        if run_in_background or is_side_effect or resolved_name == "agent.delegate":
                            break
                        if retryable or (is_query and isinstance(tool_result, dict) and tool_result.get("ok")):
                            retry_skipped = retry_skip_reason(
                                context, resolved_name, tool_result, retried=bool(call_retry_count)
                            )
                        if call_retry_count >= 1 or not retryable or retry_skipped:
                            break
                        if resolved_name in retried_tools:
                            retry_skipped = "turn_retry_limit"
                            break
                        if turn_budget is not None and (turn_budget.expired() or turn_budget.http_attempts_exhausted()):
                            break
                        try:
                            await check_exit_gate()
                        except _SameUserDriftCancelError as exc:
                            user_cancel_stop = exc.reason
                            break
                        if turn_budget is not None and turn_budget.expired():
                            turn_truncated = True
                            budget_stop_reason = "deadline_exceeded"
                            budget_stop = True
                            break
                        retried_tools.add(resolved_name)
                        call_retry_count = 1
                        agent_trace["tool_retry_count"] = len(retried_tools)
                    if budget_stop or user_cancel_stop:
                        break
                    completed_tool_calls += 1
                    if not run_in_background and not meta.get("offline_replay") and tool_spec is not None:
                        record_tool_outcome(
                            resolved_name,
                            ok=not isinstance(tool_result, dict) or bool(tool_result.get("ok", True)),
                            retried=bool(call_retry_count),
                        )
            result_dict = tool_result if isinstance(tool_result, dict) else {"ok": True, "result": tool_result}
            if result_dict.get("error") == "approval_required":
                result_dict = {
                    **result_dict,
                    "user_hint": "该操作需要当前用户明确确认；先说明将要执行的内容并询问是否确认，不要声称已完成。",
                }
            summary = summarize_tool_result(result_dict)
            hide_preview = is_query or resolved_name == CHAT_REPLY_NAME
            trace_preview = None if hide_preview else summary["result_preview"]
            payload = result_dict.get("result")
            if (
                (not hide_preview or resolved_name in {"task.status", "task.list"})
                and isinstance(payload, dict)
                and "result_preview" in payload
            ):
                trace_preview = str(payload.get("result_preview") or "")[:160] or None
            round_trace["calls"].append({
                "tool": resolved_name,
                "provider_name": tool_name,
                "args_keys": sorted(effective_args.keys()),
                "ok": summary["ok"],
                "error": summary["error"],
                "result_preview": trace_preview,
                "retry_count": call_retry_count,
                **({"retry_skipped": retry_skipped} if retry_skipped else {}),
                "execution_mode": "background" if run_in_background else "inline",
            })
            if summary["ok"]:
                delivered = tool_result_delivered(result_dict)
                if delivered:
                    visible_delivery_ok = True
                    agent_trace["successful_delivery_call_count"] = (
                        int(agent_trace.get("successful_delivery_call_count") or 0) + 1
                    )
                record_bot_llm_task(task, "tool_call_ok")
                if context is not None:
                    from pallas.product.llm.tools.pending_args import clear_pending_tool_draft

                    clear_pending_tool_draft(
                        context.bot_id,
                        context.group_id,
                        context.user_id,
                        tool_name=resolved_name,
                    )
                if is_query:
                    agent_trace["successful_query_call_count"] = (
                        int(agent_trace.get("successful_query_call_count") or 0) + 1
                    )
                    if not run_in_background:
                        record_query_evidence(query_signals, resolved_name, payload)
                    has_hits, is_empty = _query_result_stats(result_dict)
                    query = effective_args.get("query")
                    if (
                        isinstance(query, str)
                        and resolved_name != "tools.find"
                        and tool_spec is not None
                        and "read_only" in tool_spec.capabilities
                        and not tool_spec.approval_required
                        and not run_in_background
                    ):
                        if has_hits:
                            remember_tool_input(context, resolved_name, query)
                        elif is_empty and query_count == 0 and sum(query_call_counts.values()) < 3:
                            result_dict = {
                                **result_dict,
                                "user_hint": "本次没有结果。可保留关键条件换个关键词再查一次，仍无结果就如实说明。",
                            }
                    if has_hits:
                        agent_trace["query_tool_hit_count"] = int(agent_trace.get("query_tool_hit_count") or 0) + 1
                    if is_empty:
                        agent_trace["query_tool_empty_count"] = int(agent_trace.get("query_tool_empty_count") or 0) + 1
                    previous_preview = last_query_previews.get(resolved_name)
                    if summary["result_preview"] and previous_preview == summary["result_preview"]:
                        force_final_answer = True
                    if summary["result_preview"]:
                        last_query_previews[resolved_name] = str(summary["result_preview"])
                if resolved_name.startswith("social."):
                    social_tool_succeeded = True
                if resolved_name == CHAT_REPLY_NAME:
                    extracted = extract_chat_reply_text(result_dict)
                    if extracted is not None:
                        reply_texts.append(extracted)
                        agent_trace.update(reply_inputs)
                elif (
                    is_side_effect and not delivered and isinstance(payload, dict) and payload.get("dispatched") is True
                ):
                    agent_trace["dispatched_command_count"] += 1
                    turn_action_ambiguous = True
                    if resolved_name in MEDIA_REQUESTS:
                        field = "prompt" if resolved_name == "draw.image" else "song"
                        remember_tool_input(context, resolved_name, str(effective_args.get(field) or ""))
                elif is_side_effect and run_in_background:
                    # 后台受理 ≠ 动作完成：保守标记，不用 side_effect_ok / 成功计数声称完成。
                    turn_action_ambiguous = True
                elif is_side_effect:
                    completed_side_effect_signatures.add(call_signature)
                    side_effect_ok = True
                    agent_trace["successful_side_effect_call_count"] = (
                        int(agent_trace.get("successful_side_effect_call_count") or 0) + 1
                    )
                    if not chat_reply_injected:
                        tool_schemas = _merge_activated_tool_schemas(tool_schemas, [CHAT_REPLY_NAME])
                        schema_names = tool_names_from_schemas(tool_schemas)
                        agent_trace["tool_schema_count"] = len(tool_schemas)
                        agent_trace["tool_names"] = schema_names
                        agent_trace.setdefault("activated_tools", [])
                        if CHAT_REPLY_NAME not in agent_trace["activated_tools"]:
                            agent_trace["activated_tools"].append(CHAT_REPLY_NAME)
                        chat_reply_injected = True
            else:
                round_had_failure = True
                if not pending_missing_arguments and not already_completed:
                    record_bot_llm_task(task, "tool_call_fail")
                    # 未执行（未开放 / duplicate / query 预算拒绝）与真实失败都不再可信；
                    # 但不伪计失败执行数，也不改 duplicate / query 计数原语义。
                    turn_action_untrusted = True
                    if not blocked_reason and not not_offered:
                        agent_trace["failed_tool_call_count"] = int(agent_trace.get("failed_tool_call_count") or 0) + 1
                        if is_query:
                            agent_trace["query_tool_failed_count"] = (
                                int(agent_trace.get("query_tool_failed_count") or 0) + 1
                            )
                    if social_tool_required and resolved_name.startswith("social."):
                        return required_tool_closed_reply(
                            status="required_tool_failed",
                            message_source=last_message,
                            round_trace_item=round_trace,
                        )
                    if is_side_effect:
                        agent_trace.setdefault("reject_reasons", []).append({
                            "tool": resolved_name,
                            "reason": summary["error"] or "side_effect_rejected",
                        })
                    if context is not None and argument_error_result is None and not blocked_reason and not not_offered:
                        from pallas.product.llm.tools.pending_args import (
                            clear_pending_tool_draft,
                            remember_pending_tool_draft,
                        )

                        spec_for_draft = _tool_spec_by_name(resolved_name)
                        if summary["error"] == "tool_not_eligible":
                            clear_pending_tool_draft(
                                context.bot_id,
                                context.group_id,
                                context.user_id,
                                tool_name=resolved_name,
                            )
                        elif summary["error"] == "approval_required" and (
                            spec_for_draft is not None and spec_for_draft.approval_required
                        ):
                            remember_pending_tool_draft(
                                context,
                                resolved_name,
                                effective_args,
                                missing_required=(),
                                source_text=user_text,
                                last_error="approval_required",
                                requires_confirmation=True,
                            )
                        elif restored_pending:
                            remember_pending_tool_draft(
                                context,
                                resolved_name,
                                effective_args,
                                missing_required=(
                                    missing_required_arguments(spec_for_draft, effective_args)
                                    if spec_for_draft is not None
                                    else ()
                                ),
                                source_text=user_text,
                                last_error=summary["error"] or "tool_call_failed",
                            )
            if direct_wake:
                from pallas.product.llm.tools.wake_consent import wake_receipt

                content = wake_receipt(result_dict)
                agent_trace["rounds"].append(round_trace)
                agent_trace.update(reply_source="wake_receipt", final_stage="final_answer")
                if not summary["ok"]:
                    agent_trace["status"] = "required_tool_failed"
                record_bot_llm_task(task, "tool_session_called")
                return content, {"role": "assistant", "content": content, "_agent_trace": agent_trace}
            context_result: Any = result_dict
            stored_record = None
            if context is not None:
                from pallas.product.llm.tools.result_store import prepare_tool_result_context

                context_result, stored_record = prepare_tool_result_context(
                    context,
                    resolved_name,
                    result_dict,
                    user_intent=str(meta.get("user_text") or user_text),
                )
            working.append(tool_result_message(call_id, resolved_name, context_result))
            activated = _activate_names_from_tool_result(resolved_name, result_dict, context)
            find_payload = {}
            if resolved_name == "tools.find":
                record_bot_llm_task(task, "tools_find_call")
                find_payload = result_dict.get("result") if isinstance(result_dict.get("result"), dict) else {}
                if result_dict.get("ok") is not True or not isinstance(find_payload.get("matches"), list):
                    record_bot_llm_task(task, "tools_find_failed")
                elif not find_payload["matches"]:
                    record_bot_llm_task(task, "tools_find_empty")
            if activated:
                record_bot_llm_task(task, "tool_activate")
                if context is not None and find_payload.get("match_source") != "semantic":
                    from pallas.product.llm.tools.activation_cache import remember_activated_tools

                    remember_activated_tools(context.bot_id, context.group_id, context.user_id, activated)
                tool_schemas = _merge_activated_tool_schemas(tool_schemas, activated)
                schema_names = tool_names_from_schemas(tool_schemas)
                agent_trace["tool_schema_count"] = len(tool_schemas)
                agent_trace["tool_names"] = schema_names
                agent_trace.setdefault("activated_tools", [])
                for name in activated:
                    if name not in agent_trace["activated_tools"]:
                        agent_trace["activated_tools"].append(name)
            if stored_record is not None:
                from pallas.product.llm.tools.result_store import (
                    TOOLS_READ_RESULT_NAME,
                    TOOLS_SEND_RESULT_IMAGE_NAME,
                )

                recall_tool_names = [TOOLS_READ_RESULT_NAME]
                if stored_record.image_refs:
                    recall_tool_names.append(TOOLS_SEND_RESULT_IMAGE_NAME)
                tool_schemas = _merge_activated_tool_schemas(tool_schemas, recall_tool_names)
                schema_names = tool_names_from_schemas(tool_schemas)
                agent_trace["tool_schema_count"] = len(tool_schemas)
                agent_trace["tool_names"] = schema_names
                stored_ids = agent_trace.setdefault("stored_result_ids", [])
                if stored_record.result_id not in stored_ids:
                    stored_ids.append(stored_record.result_id)
        if round_had_failure and not failure_notice_sent:
            add_system_instruction(_TOOL_FAILURE_CONTRACT)
            failure_notice_sent = True
        agent_trace["rounds"].append(round_trace)
        if budget_stop:
            return finish_without_llm(reason=budget_stop_reason)
        if user_cancel_stop:
            return finish_user_cancelled(user_cancel_stop)
        if cancel_reason := current_user_cancel_reason():
            return finish_user_cancelled(cancel_reason)
        # 每批完整结果记录后、final / max-rounds 出口前统一检查预算，避免耗尽仍续轮。
        if turn_budget is not None and (turn_budget.expired() or turn_budget.http_attempts_exhausted()):
            budget_stop_reason = "deadline_exceeded" if turn_budget.expired() else "http_attempts_exhausted"
            return finish_without_llm(reason=budget_stop_reason)
        inject_same_user_drift_note()
        if force_final_answer:
            return await complete_final_answer(round_idx + 2)

    if turn_budget is not None and (turn_budget.expired() or turn_budget.http_attempts_exhausted()):
        budget_stop_reason = "deadline_exceeded" if turn_budget.expired() else "http_attempts_exhausted"
        return finish_without_llm(reason=budget_stop_reason)
    if cancel_reason := current_user_cancel_reason():
        return finish_user_cancelled(cancel_reason)
    if social_tool_required and not social_tool_succeeded:
        return required_tool_closed_reply(
            status="required_tool_missing",
            message_source=last_message,
            record_no_call=True,
        )
    tool_calls_done = int(agent_trace.get("tool_call_count") or 0)
    content, reply_source = resolve_visible_reply_after_tools(
        freeform_content="",
        reply_texts=reply_texts,
        side_effect_ok=side_effect_ok,
        visible_delivery_ok=visible_delivery_ok,
        tool_call_count=tool_calls_done,
    )
    if not content and reply_source == "generate":
        if budget_allow_reply() and tool_calls_done > 0:
            return await complete_final_answer(total_rounds + 1)
        content = colloquial_empty_fallback(stage="max_rounds")
        reply_source = "max_rounds_fallback"
    agent_trace["status"] = "max_rounds"
    agent_trace["reply_source"] = reply_source
    if force_final_answer:
        agent_trace["final_stage"] = "final_answer"
    elif reply_source != "generate":
        agent_trace["final_stage"] = reply_source
    assistant_message = dict(last_message)
    assistant_message.setdefault("role", "assistant")
    assistant_message["content"] = content
    assistant_message["_agent_trace"] = agent_trace
    if tool_calls_done > 0:
        record_bot_llm_task(task, "tool_session_called")
    else:
        record_bot_llm_task(task, "tool_session_no_call")
        if ask_before_call or selection_source == "soft_recall":
            record_bot_llm_task(task, "soft_recall_ask_no_call")
    return content, assistant_message
