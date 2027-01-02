"""LLM tool 注册与执行。"""

from __future__ import annotations

import asyncio
import inspect
import json
import operator
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from nonebot import logger

from pallas.core.platform.ingress.plugin_command_plaintext import is_plugin_command_plaintext
from pallas.product.arknights_kb.config import get_arknights_kb_config
from pallas.product.llm.config import configured_mcp_server, get_llm_config
from pallas.product.llm.tools.contracts import (
    ToolAuditInfo,
    ToolCapability,
    ToolCatalogEntry,
    ToolCatalogSelection,
    ToolCatalogSnapshot,
    ToolResultEnvelope,
)
from pallas.product.llm.tools.overrides import (
    effective_tool_hints,
    effective_tool_visibility,
    load_tool_description_overrides,
    load_tool_overrides,
    tool_override_disabled,
)
from pallas.product.llm.tools.patterns import (
    MEDIA_REQUESTS,
    RANDOM_SING,
    asks_about_weather,
    is_capability_question,
    is_direct_request,
    media_request_argument,
    negates_action,
    next_request,
    stopped_media_domain,
)
from pallas.product.llm.tools.select import infer_tool_domains, is_person_lookup_question
from pallas.product.llm.turn_budget import LlmTurnBudgetExceeded

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext

ToolHandler = Callable[..., dict[str, Any] | Awaitable[dict[str, Any]]]


class LlmToolSource(StrEnum):
    BUILTIN = "builtin"
    PLUGIN = "plugin"
    PLUGIN_COMMAND = "plugin_command"
    MCP = "mcp"


@dataclass(frozen=True)
class LlmToolResult:
    ok: bool
    result: dict[str, Any] | None = None
    error: str = ""


@dataclass(frozen=True)
class LlmToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    domains: frozenset[str]
    handler: ToolHandler
    source: LlmToolSource = LlmToolSource.BUILTIN
    command_id: str | None = None
    visible_in_ui: bool = True
    capabilities: frozenset[str] = field(default_factory=frozenset)
    plugin_name: str | None = None
    provider_name: str | None = None
    mcp_server_id: str | None = None
    hints: frozenset[str] = field(default_factory=frozenset)
    visibility: str = "visible"
    estimated_duration_ms: int = 0
    cost_hint: str = ""
    read_only: bool = False
    approval_required: bool = False
    reversible: bool = False
    idempotency_key: str = ""
    max_execution_ms: int = 10000
    background_ok: bool = False
    display_mode: str = "default"
    choice_group: str = ""
    plugin_title: str = ""


_REGISTRY: list[LlmToolSpec] = []
_REGISTERED_NAMES: set[str] = set()
_IDEMPOTENT_RESULTS_MAX = 1024
_IDEMPOTENT_RESULTS: OrderedDict[tuple[str, int | None, int | None, int | None, str], dict[str, Any]] = OrderedDict()


def ensure_tools_loaded() -> None:
    from pallas.product.llm.tools.bootstrap import ensure_llm_tools_bootstrapped

    ensure_llm_tools_bootstrapped()


def clear_tool_registry() -> None:
    from pallas.product.llm.tools.retry_history import clear_retry_history

    clear_retry_history()
    _REGISTRY.clear()
    _REGISTERED_NAMES.clear()
    _IDEMPOTENT_RESULTS.clear()


def register_tool(spec: LlmToolSpec) -> None:
    if spec.name in _REGISTERED_NAMES:
        return
    if ToolCapability.REQUIRES_APPROVAL in spec.capabilities:
        spec = replace(spec, approval_required=True)
    if ToolCapability.SIDE_EFFECTING in spec.capabilities and (spec.read_only or "read_only" in spec.capabilities):
        spec = replace(spec, read_only=False, capabilities=spec.capabilities - {ToolCapability.READ_ONLY})
    elif spec.read_only and ToolCapability.READ_ONLY not in spec.capabilities:
        spec = replace(spec, capabilities=spec.capabilities | {ToolCapability.READ_ONLY.value})
    _REGISTRY.append(spec)
    _REGISTERED_NAMES.add(spec.name)


def iter_registered_tools(
    *,
    domains: frozenset[str] | None = None,
    source: LlmToolSource | None = None,
) -> tuple[LlmToolSpec, ...]:
    ensure_tools_loaded()
    items = tuple(_REGISTRY)
    if domains is not None:
        items = tuple(spec for spec in items if spec.domains.intersection(domains))
    if source is not None:
        items = tuple(spec for spec in items if spec.source == source)
    return items


def list_registered_tools() -> tuple[LlmToolSpec, ...]:
    return iter_registered_tools()


def trim_tool_description(description: str, *, max_len: int) -> str:
    text = (description or "").strip()
    if max_len <= 0 or len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def to_provider_tool_name(name: str) -> str:
    """OpenAI / DeepSeek 等要求 function.name 匹配 ^[a-zA-Z0-9_-]+$，点号改为双下划线。"""
    return str(name or "").strip().replace(".", "__")


def from_provider_tool_name(name: str) -> str:
    """把 provider 侧名称还原为 registry 名；已是 registry 名则原样返回。"""
    raw = str(name or "").strip()
    if not raw:
        return raw
    if raw in _REGISTERED_NAMES:
        return raw
    if "__" not in raw:
        return raw
    dotted = raw.replace("__", ".")
    if dotted in _REGISTERED_NAMES:
        return dotted
    return dotted


def tool_catalog_entry_from_spec(spec: LlmToolSpec, *, description: str | None = None) -> ToolCatalogEntry:
    read_only = spec.read_only or "read_only" in spec.capabilities
    return ToolCatalogEntry(
        name=spec.name,
        description=description if description is not None else spec.description,
        parameters=spec.parameters,
        source=spec.source.value,
        domains=sorted(spec.domains),
        capabilities=sorted(spec.capabilities),
        audit=ToolAuditInfo(
            command_id=spec.command_id,
            plugin_name=spec.plugin_name,
            provider_name=spec.provider_name,
            mcp_server_id=spec.mcp_server_id,
        ),
        estimated_duration_ms=spec.estimated_duration_ms,
        cost_hint=spec.cost_hint,
        read_only=read_only,
        approval_required=spec.approval_required,
        reversible=spec.reversible or read_only,
        idempotency_key=spec.idempotency_key,
        max_execution_ms=spec.max_execution_ms,
        background_ok=spec.background_ok,
        display_mode=spec.display_mode,
    )


def normalize_tool_result(raw: Any, *, spec: LlmToolSpec | None = None) -> dict[str, Any]:
    if isinstance(raw, dict) and "ok" in raw:
        ok = bool(raw.get("ok"))
        result = raw.get("result")
        if result is not None and not isinstance(result, dict):
            result = {"value": result}
        elif result is None:
            # 兼容旧 handler：ok 与细节平铺在顶层时，收拢进 result 供模型阅读
            extras = {
                key: value for key, value in raw.items() if key not in {"ok", "error", "result", "source", "audit"}
            }
            result = extras or None
        error = str(raw.get("error") or "")
    elif isinstance(raw, dict):
        ok = True
        result = raw
        error = ""
    elif raw is None:
        ok = True
        result = None
        error = ""
    else:
        ok = True
        result = {"value": raw}
        error = ""

    envelope = ToolResultEnvelope(
        ok=ok,
        result=result,
        error=error,
        source=spec.source.value if spec is not None else "",
        audit=ToolAuditInfo(
            command_id=spec.command_id if spec is not None else None,
            plugin_name=spec.plugin_name if spec is not None else None,
            provider_name=spec.provider_name if spec is not None else None,
            mcp_server_id=spec.mcp_server_id if spec is not None else None,
        ),
    )
    return envelope.model_dump(mode="json")


def tool_spec_is_eligible(spec: LlmToolSpec) -> bool:
    """单条 tool 的全局准入：总开关、override 禁用、黑名单、方舟 KB 开关。"""
    cfg = get_llm_config()
    if not cfg.llm_tools_enabled:
        return False
    if tool_override_disabled(spec.name):
        return False
    if spec.source == LlmToolSource.MCP:
        server = configured_mcp_server(cfg.mcp_servers, spec.mcp_server_id)
        if server is None or not server.enabled:
            return False
    blacklist = {item.strip().lower() for item in cfg.llm_tools_blacklist if item.strip()}
    if blacklist and (spec.name.lower() in blacklist or spec.domains.intersection(blacklist)):
        return False
    if spec.domains.intersection({"arknights", "prts"}):
        kb = get_arknights_kb_config()
        if not kb.arknights_kb_enabled:
            return False
        if "prts" in spec.domains and not kb.prts_corpus_enabled:
            return False
    return True


def tool_can_activate(spec: LlmToolSpec, context: ToolInvokeContext | None = None) -> bool:
    return tool_spec_is_eligible(spec) and (
        not spec.approval_required or (context is not None and context.is_tool_approved(spec.name))
    )


def iter_eligible_tool_specs(*, domains: frozenset[str] | None = None) -> tuple[LlmToolSpec, ...]:
    cfg = get_llm_config()
    if not cfg.llm_tools_enabled:
        return ()
    ensure_tools_loaded()
    return tuple(spec for spec in iter_registered_tools(domains=domains) if tool_spec_is_eligible(spec))


def catalog_entry_for_spec(spec: LlmToolSpec) -> ToolCatalogEntry:
    cfg = get_llm_config()
    description = trim_tool_description(spec.description, max_len=cfg.llm_tools_desc_max_len)
    override = load_tool_description_overrides().get(spec.name)
    if isinstance(override, dict):
        custom = str(override.get("description") or "").strip()
        if custom:
            description = trim_tool_description(custom, max_len=cfg.llm_tools_desc_max_len)
    return tool_catalog_entry_from_spec(spec, description=description)


def openai_schemas_from_catalog(catalog: ToolCatalogSnapshot) -> list[dict[str, Any]]:
    approval_hint = "明确请求且参数齐全时先调用登记，收到 approval_required 后再询问用户，未确认不会执行。"
    return [
        {
            "type": "function",
            "function": {
                "name": to_provider_tool_name(item.name),
                "description": item.description + (approval_hint if item.approval_required else ""),
                "parameters": item.parameters,
            },
        }
        for item in catalog.tools
    ]


def _merge_specs_unique(base: list[LlmToolSpec], extra: list[LlmToolSpec]) -> list[LlmToolSpec]:
    merged = list(base)
    seen = {spec.name for spec in merged}
    for spec in extra:
        if spec.name in seen:
            continue
        merged.append(spec)
        seen.add(spec.name)
    return merged


def filter_specs_for_chat_visibility(
    specs: tuple[LlmToolSpec, ...],
    *,
    user_text: str = "",
    activated_names: frozenset[str] | None = None,
    matched_domains: frozenset[str] | None = None,
) -> tuple[LlmToolSpec, ...]:
    """visible 随域注入；deferred 仅 hints 命中、已被 activate 或所在域命中。"""
    from pallas.product.llm.tools.select import deferred_tools_matched_by_hints

    activated = activated_names or frozenset()
    hint_hits = deferred_tools_matched_by_hints(user_text) if user_text else frozenset()
    out: list[LlmToolSpec] = []
    for spec in specs:
        vis = effective_tool_visibility(spec)
        if vis != "deferred":
            out.append(spec)
            continue
        if spec.name in activated or spec.name in hint_hits:
            out.append(spec)
            continue
        if matched_domains and spec.domains.intersection(matched_domains):
            out.append(spec)
    return tuple(out)


_PERSON_LOOKUP_ALLOWLIST = frozenset({"social.member.find", "person.profile.query"})
_PERSON_LOOKUP_BYPASS_CUES = ("主人", "更正", "纠正", "忘掉", "改掉")


def narrow_person_lookup_request(
    specs: list[LlmToolSpec],
    text: str,
) -> list[LlmToolSpec]:
    """群友查询问句严格收窄到只读查人白名单，防止 master/correct/无关域混入。"""
    if not is_person_lookup_question(text):
        return specs
    if any(cue in text for cue in _PERSON_LOOKUP_BYPASS_CUES):
        return specs
    return [spec for spec in specs if spec.name in _PERSON_LOOKUP_ALLOWLIST]


def narrow_singing_request(specs: list[LlmToolSpec], text: str) -> list[LlmToolSpec]:
    names = {spec.name for spec in specs}
    if RANDOM_SING.fullmatch(text):
        target = "sing.play" if "sing.play" in names else "sing.sing"
    elif media_request_argument("sing.sing", text) is not None:
        target = "sing.sing"
    else:
        return specs
    if target not in names:
        return specs
    return [spec for spec in specs if "sing" not in spec.domains or spec.name == target]


def tool_catalog_for_chat(
    *,
    task: str | None = None,
    user_text: str = "",
    activated_names: frozenset[str] | None = None,
    force_tool_names: frozenset[str] = frozenset(),
) -> ToolCatalogSnapshot | None:
    from pallas.product.llm.tools.inventory import is_inventory_intent, is_query_tool, merge_inventory_overlay_specs

    normalized = str(task or "").strip().lower()
    if normalized in _NO_TOOL_TASKS:
        return None
    if user_text and is_plugin_command_plaintext(user_text):
        return None
    cfg = get_llm_config()
    if not cfg.llm_tools_enabled:
        return None
    inventory = is_inventory_intent(user_text)
    domains: frozenset[str] | None = None
    inferred_domains: list[str] = []
    selection_source = "all"
    soft_fields: dict[str, Any] = {
        "soft_recall_confidence": 0,
        "soft_recall_candidates": [],
        "semantic_recall_confidence": 0,
        "semantic_recall_candidates": [],
        "ask_before_call": False,
        "missing_required_params": {},
    }
    soft_hits = None
    activated_specs: list[LlmToolSpec] = []
    forced_specs: list[LlmToolSpec] = []
    if force_tool_names:
        ensure_tools_loaded()
        forced_specs = [spec for spec in iter_eligible_tool_specs() if spec.name in force_tool_names]
    if cfg.llm_tools_selective:
        ensure_tools_loaded()
        if activated_names:
            activated_specs = [spec for spec in iter_eligible_tool_specs() if spec.name in activated_names]
        inferred = infer_tool_domains(user_text)
        if inferred:
            domains = inferred
            inferred_domains = sorted(inferred)
            selection_source = "selective"
        elif bool(getattr(cfg, "llm_tools_soft_recall_enabled", True)):
            from pallas.product.llm.tools.soft_recall import (
                select_soft_recall_hits,
                soft_recall_snapshot_fields,
            )

            soft_hits = select_soft_recall_hits(
                user_text,
                min_score=int(getattr(cfg, "llm_tools_soft_recall_min_score", 6) or 6),
                max_candidates=int(getattr(cfg, "llm_tools_soft_recall_max_candidates", 3) or 3),
            )
            if soft_hits:
                selection_source = "soft_recall"
                soft_fields = soft_recall_snapshot_fields(soft_hits)
            elif inventory:
                selection_source = "inventory"
            elif activated_specs or forced_specs:
                selection_source = "activated"
            else:
                selection_source = "discovery"
        elif inventory:
            selection_source = "inventory"
        elif activated_specs or forced_specs:
            selection_source = "activated"
        else:
            selection_source = "discovery"
    if soft_hits:
        specs_list = _merge_specs_unique([hit.spec for hit in soft_hits], activated_specs)
    elif selection_source == "discovery":
        from pallas.product.llm.tools.discovery import TOOLS_FIND_NAME

        if not str(user_text or "").strip():
            return None
        specs_list = [
            spec
            for spec in iter_registered_tools(source=LlmToolSource.BUILTIN)
            if spec.name == TOOLS_FIND_NAME and tool_can_activate(spec)
        ]
    elif selection_source == "inventory":
        specs_list = _merge_specs_unique([], activated_specs)
    elif selection_source == "activated":
        specs_list = activated_specs
    else:
        specs_list = _merge_specs_unique(
            list(
                filter_specs_for_chat_visibility(
                    iter_eligible_tool_specs(domains=domains),
                    user_text=user_text,
                    activated_names=activated_names,
                    matched_domains=domains,
                )
            ),
            activated_specs,
        )
    person_lookup = is_person_lookup_question(user_text)
    if domains and "sing" in domains and not inventory and not force_tool_names:
        specs_list = narrow_singing_request(specs_list, user_text)
    if person_lookup and not inventory:
        specs_list = narrow_person_lookup_request(specs_list, user_text)
    if inventory and cfg.llm_tools_selective:
        specs_list = merge_inventory_overlay_specs(
            specs_list,
            user_text=user_text,
            domains=domains,
            soft_recall_min_score=int(getattr(cfg, "llm_tools_soft_recall_min_score", 6) or 6),
            soft_recall_max_candidates=int(getattr(cfg, "llm_tools_soft_recall_max_candidates", 3) or 3),
        )
        # 盘点口语只留查询类，避免 memes.recommend 直接出图抢答
        specs_list = [spec for spec in specs_list if is_query_tool(spec)]
        if selection_source == "selective":
            selection_source = "selective+inventory"
        elif selection_source == "soft_recall":
            selection_source = "soft_recall+inventory"
    if (
        domains
        and not inventory
        and not person_lookup
        and len(specs_list) > 1
        and bool(getattr(cfg, "llm_tools_soft_recall_enabled", True))
    ):
        from pallas.product.llm.tools.soft_recall import select_soft_recall_hits, soft_recall_snapshot_fields

        ranked_hits = select_soft_recall_hits(
            user_text,
            min_score=int(getattr(cfg, "llm_tools_soft_recall_min_score", 6) or 6),
            max_candidates=int(getattr(cfg, "llm_tools_soft_recall_max_candidates", 3) or 3),
            eligible_specs=tuple(specs_list),
        )
        if ranked_hits:
            specs_list = _merge_specs_unique([hit.spec for hit in ranked_hits], activated_specs)
            soft_fields = soft_recall_snapshot_fields(ranked_hits)
            selection_source = f"{selection_source}+ranked"
        else:
            from pallas.product.llm.tools.semantic_recall import (
                select_semantic_recall_hits,
                semantic_recall_snapshot_fields,
            )

            semantic_hits = select_semantic_recall_hits(
                user_text,
                eligible_specs=tuple(specs_list),
                cfg=cfg,
                max_candidates=int(getattr(cfg, "llm_tools_soft_recall_max_candidates", 3) or 3),
            )
            if semantic_hits:
                specs_list = _merge_specs_unique([hit.spec for hit in semantic_hits], activated_specs)
                soft_fields.update(semantic_recall_snapshot_fields(semantic_hits))
                selection_source = f"{selection_source}+semantic"
    if cfg.llm_tools_selective and not inventory:
        extra = complementary_tools(user_text, cfg)
        if extra:
            specs_list = _merge_specs_unique([] if selection_source == "discovery" else specs_list, extra)
            selection_source = "implicit_query" if asks_about_weather(user_text) else "compound"
    if not specs_list and not forced_specs:
        return None
    from pallas.product.llm.tools.soft_recall import missing_required_params_for_text

    # Missing-parameter prompting follows request-matched tools, not schema visibility.
    ask_specs: list[LlmToolSpec] = []
    if soft_hits is not None:
        ask_specs = [hit.spec for hit in soft_hits]
    elif domains and len(specs_list) == 1 and not inventory:
        ask_specs = specs_list
    elif cfg.llm_tools_selective and selection_source.endswith(("+ranked", "+semantic")):
        ask_specs = specs_list
    elif not cfg.llm_tools_selective and bool(getattr(cfg, "llm_tools_soft_recall_enabled", True)) and not inventory:
        from pallas.product.llm.tools.soft_recall import select_soft_recall_hits

        ask_specs = [
            hit.spec
            for hit in select_soft_recall_hits(
                user_text,
                min_score=int(getattr(cfg, "llm_tools_soft_recall_min_score", 6) or 6),
                max_candidates=int(getattr(cfg, "llm_tools_soft_recall_max_candidates", 3) or 3),
                eligible_specs=tuple(specs_list),
            )
        ]
    missing_required = {
        spec.name: list(missing)
        for spec in ask_specs
        if str(user_text or "").strip() and (missing := missing_required_params_for_text(spec, user_text))
    }
    if missing_required:
        soft_fields["missing_required_params"] = {
            **dict(soft_fields.get("missing_required_params") or {}),
            **missing_required,
        }
        soft_fields["ask_before_call"] = True
    if any(spec.name == "task.cancel" for spec in specs_list):
        forced_specs.extend(spec for spec in iter_eligible_tool_specs() if spec.name == "task.list")
    existing_names = {spec.name for spec in specs_list}
    for spec in forced_specs:
        if spec.name not in existing_names:
            specs_list.append(spec)
            existing_names.add(spec.name)
    if stopped := stopped_media_domain(user_text):
        specs_list = [spec for spec in specs_list if stopped not in spec.domains]
    if person_lookup and not inventory:
        specs_list = narrow_person_lookup_request(specs_list, user_text)
    negated = negates_action(user_text)
    if negated:
        specs_list = [
            spec
            for spec in specs_list
            if spec.name != "tools.find" and is_query_tool(spec) and not spec.approval_required
        ]
    if not specs_list:
        return None
    if is_capability_question(user_text) or negated:
        soft_fields["missing_required_params"] = {}
        soft_fields["ask_before_call"] = False
    if cfg.llm_tools_selective and not (
        inventory or activated_names or force_tool_names or missing_required or negated
    ):
        offer_plugin_alternatives(specs_list, user_text)
    entries = [catalog_entry_for_spec(spec) for spec in specs_list]
    return ToolCatalogSnapshot(
        tools=entries,
        selection=ToolCatalogSelection(
            tools_enabled=True,
            selective_enabled=bool(cfg.llm_tools_selective),
            inferred_domains=inferred_domains,
            schema_count=len(entries),
            selection_source=selection_source,
            soft_recall_confidence=int(soft_fields.get("soft_recall_confidence") or 0),
            soft_recall_candidates=list(soft_fields.get("soft_recall_candidates") or []),
            semantic_recall_confidence=int(soft_fields.get("semantic_recall_confidence") or 0),
            semantic_recall_candidates=list(soft_fields.get("semantic_recall_candidates") or []),
            ask_before_call=bool(soft_fields.get("ask_before_call")),
            missing_required_params=dict(soft_fields.get("missing_required_params") or {}),
            inventory_intent=bool(inventory),
        ),
    )


def offer_plugin_alternatives(specs: list[LlmToolSpec], text: str) -> None:
    """只补同一插件显式声明的同组候选，最多三个选项。"""
    if len(specs) != 1 or not specs[0].choice_group or not specs[0].plugin_name:
        return
    first = specs[0]
    if first.source != LlmToolSource.PLUGIN_COMMAND or first.approval_required or is_capability_question(text):
        return
    if first.name in MEDIA_REQUESTS:
        if media_request_argument(first.name, text) is not None:
            return
    elif is_direct_request(text, effective_tool_hints(first)):
        return
    for spec in iter_registered_tools():
        if spec.plugin_name != first.plugin_name or spec.choice_group != first.choice_group or spec.name == first.name:
            continue
        if (
            spec.source == first.source
            and spec.capabilities == first.capabilities
            and effective_tool_visibility(spec) == "visible"
            and tool_can_activate(spec)
        ):
            specs.append(spec)
            if len(specs) == 3:
                break


def tool_openai_schemas(*, domains: frozenset[str] | None = None) -> list[dict[str, Any]]:
    specs = iter_eligible_tool_specs(domains=domains)
    if not specs:
        return []
    catalog = ToolCatalogSnapshot(
        tools=[catalog_entry_for_spec(spec) for spec in specs],
        selection=ToolCatalogSelection(tools_enabled=True, schema_count=len(specs), selection_source="all"),
    )
    return openai_schemas_from_catalog(catalog)


def _tool_result_preview(normalized: dict[str, Any]) -> str:
    """从归一化工具结果取紧凑预览（供日志，脱敏截断）。"""
    try:
        if not normalized.get("ok"):
            return str(normalized.get("error") or "")[:200]
        payload = normalized.get("result")
        if isinstance(payload, dict):
            if "summary" in payload:
                return str(payload["summary"] or "")[:200]
            if "result_preview" in payload:
                return str(payload["result_preview"] or "")[:200]
        text = json.dumps(payload, ensure_ascii=False) if payload is not None else ""
        return text[:200]
    except Exception:
        return ""


async def execute_tool_async(
    name: str,
    arguments: dict[str, Any] | None,
    *,
    context: ToolInvokeContext | None = None,
    background: bool = False,
) -> dict[str, Any]:
    ensure_tools_loaded()
    args = arguments if isinstance(arguments, dict) else {}
    resolved = from_provider_tool_name(name)
    for spec in _REGISTRY:
        if spec.name != resolved:
            continue
        if not tool_spec_is_eligible(spec):
            logger.info("ToolCall rejected ineligible tool [{}]", resolved)
            return normalize_tool_result({"ok": False, "error": "tool_not_eligible"}, spec=spec)
        if spec.approval_required and (context is None or not context.is_tool_approved(spec.name)):
            return normalize_tool_result({"ok": False, "error": "approval_required"}, spec=spec)
        dedupe_key = str(args.get(spec.idempotency_key) or "").strip() if spec.idempotency_key else ""
        if background:
            if not spec.background_ok:
                return normalize_tool_result({"ok": False, "error": "background_not_supported"}, spec=spec)
            if context is None:
                return normalize_tool_result({"ok": False, "error": "background_context_required"}, spec=spec)
            from pallas.product.llm.tools.background import start_background_tool

            queued = start_background_tool(
                tool_name=spec.name,
                context=context,
                arguments=dict(args),
                max_execution_ms=spec.max_execution_ms,
                idempotency_key=dedupe_key,
            )
            return normalize_tool_result({"ok": True, "result": queued}, spec=spec)
        cache_key = (
            spec.name,
            context.bot_id if context is not None else None,
            context.group_id if context is not None else None,
            context.user_id if context is not None else None,
            dedupe_key,
        )
        if dedupe_key and cache_key in _IDEMPOTENT_RESULTS:
            _IDEMPOTENT_RESULTS.move_to_end(cache_key)
            return _IDEMPOTENT_RESULTS[cache_key]
        logger.info(
            "ToolCall invokes [{}] with args [{}]",
            resolved,
            sorted(args.keys()),
        )
        try:
            current_spec = spec

            async def invoke(current_spec: LlmToolSpec = current_spec) -> Any:
                if current_spec.source == LlmToolSource.MCP:
                    from pallas.product.llm.tools.mcp_bootstrap import execute_mcp_tool_async

                    return await execute_mcp_tool_async(current_spec, args)
                result = current_spec.handler(args, context)
                return await result if inspect.isawaitable(result) else result

            timeout = max(1, int(spec.max_execution_ms)) / 1000 if spec.max_execution_ms > 0 else None
            result = await asyncio.wait_for(invoke(), timeout=timeout) if timeout is not None else await invoke()
            normalized = normalize_tool_result(result, spec=spec)
            if dedupe_key:
                _IDEMPOTENT_RESULTS[cache_key] = normalized
                _IDEMPOTENT_RESULTS.move_to_end(cache_key)
                if len(_IDEMPOTENT_RESULTS) > _IDEMPOTENT_RESULTS_MAX:
                    _IDEMPOTENT_RESULTS.popitem(last=False)
            logger.info(
                "ToolCall got result from [{}]: ok [{}], preview [{}]",
                resolved,
                normalized.get("ok"),
                _tool_result_preview(normalized),
            )
            return normalized
        except TimeoutError:
            logger.warning("ToolCall timed out for [{}]", resolved)
            return normalize_tool_result({"ok": False, "error": "tool_timeout"}, spec=spec)
        except LlmTurnBudgetExceeded:
            # 单轮预算信号：不冒充工具失败，交由 tool_loop 统一止损与记录。
            raise
        except Exception as exc:
            logger.warning("ToolCall failed for [{}]: [{}]", resolved, exc)
            return normalize_tool_result({"ok": False, "error": str(exc)}, spec=spec)
    return normalize_tool_result({"ok": False, "error": f"unknown tool: {name}"})


def execute_tool(name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    """同步入口（无群上下文）；命令类 tool 需走 execute_tool_async。"""
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(execute_tool_async(name, arguments, context=None))
    msg = "execute_tool cannot run async command tools inside event loop; use execute_tool_async"
    raise RuntimeError(msg)


_NO_TOOL_TASKS = frozenset({"drunk"})


def complementary_tools(text: str, cfg) -> list[LlmToolSpec]:
    from pallas.product.llm.tools.soft_recall import select_soft_recall_hits

    extra = []
    if asks_about_weather(text):
        extra = [spec for spec in iter_eligible_tool_specs() if spec.name == "web.search" and tool_can_activate(spec)]
    if getattr(cfg, "llm_tools_soft_recall_enabled", True) and (request := next_request(text)):
        hits = select_soft_recall_hits(
            request,
            min_score=getattr(cfg, "llm_tools_soft_recall_min_score", 6),
            max_candidates=1,
        )
        extra.extend(hit.spec for hit in hits)
    return extra


def prefer_required_tool(catalog: ToolCatalogSnapshot, text: str) -> bool:
    selection = catalog.selection
    if not catalog.tools or selection.ask_before_call:
        return False
    if selection.selection_source in {"activated", "implicit_query", "compound"}:
        return False
    if is_capability_question(text) or negates_action(text):
        return False
    if any(item.approval_required for item in catalog.tools):
        return False
    if selection.inventory_intent:
        return False
    if not selection.selective_enabled:
        return False
    plugins = {LlmToolSource.PLUGIN.value, LlmToolSource.PLUGIN_COMMAND.value}
    only_plugins = all(item.source in plugins for item in catalog.tools)
    if all(item.read_only for item in catalog.tools):
        return only_plugins or any({"web", "social"}.intersection(item.domains) for item in catalog.tools)
    if not only_plugins or len(catalog.tools) != 1 or selection.selection_source.endswith("+semantic"):
        return False
    name = catalog.tools[0].name
    if name == "sing.play":
        return bool(RANDOM_SING.fullmatch(text))
    if name in MEDIA_REQUESTS:
        return bool(media_request_argument(name, text))
    return any(
        spec.name == name and is_direct_request(text, effective_tool_hints(spec)) for spec in list_registered_tools()
    )


def tool_metadata_for_chat(
    *,
    task: str | None = None,
    user_text: str = "",
    bot_id: int | None = None,
    group_id: int | None = None,
    user_id: int | None = None,
    wake_tool: str | None = None,
    offer_followup: bool = False,
) -> dict[str, Any]:
    """写入 Bot 工具 metadata：tool_catalog + 兼容字段 tools_enabled / tool_schemas。"""
    from pallas.product.llm.task_metrics import record_bot_llm_task

    normalized = str(task or "").strip().lower()
    cfg = get_llm_config()
    activated_names = frozenset()
    pending_payload = None
    correction = None
    pending_names = frozenset()
    recall_names = frozenset()
    if bot_id is not None and user_id is not None:
        from pallas.product.llm.tools.activation_cache import activated_tool_names
        from pallas.product.llm.tools.pending_args import pending_tool_draft, pending_tool_payload, tool_followup
        from pallas.product.llm.tools.result_store import result_recall_tool_names

        cached = activated_tool_names(bot_id, group_id, user_id)
        if cached and cfg.llm_tools_enabled:
            activated_names = frozenset(
                spec.name for spec in iter_registered_tools() if spec.name in cached and tool_can_activate(spec)
            )
        pending_payload = pending_tool_payload(pending_tool_draft(bot_id, group_id, user_id))
        if pending_payload is not None:
            pending_names = frozenset({str(pending_payload["tool"])})
        elif normalized == "llm_chat" and not wake_tool:
            correction = tool_followup(bot_id, group_id, user_id, user_text)
            if correction and any(
                spec.name == correction["tool"] and tool_can_activate(spec) for spec in iter_registered_tools()
            ):
                activated_names |= {correction["tool"]}
            else:
                correction = None
        recall_names = result_recall_tool_names(bot_id, group_id, user_id)
    if group_id and normalized == "llm_chat" and wake_tool in {"task.wait", "task.schedule"}:
        specs = [spec for spec in iter_eligible_tool_specs() if spec.name == wake_tool]
        if not specs:
            return {}
        catalog = ToolCatalogSnapshot(
            tools=[catalog_entry_for_spec(specs[0])],
            selection=ToolCatalogSelection(tools_enabled=True, schema_count=1, selection_source="wake"),
        )
        pending_payload = None
        recall_names = frozenset()
    else:
        catalog = tool_catalog_for_chat(
            task=task,
            user_text=user_text,
            activated_names=activated_names | pending_names,
            force_tool_names=recall_names | pending_names | ({"task.followup"} if offer_followup else set()),
        )
    if catalog is None or catalog.selection.selection_source == "discovery":
        # selective 开启且非 no-tool task：空目录 = 口语未命中硬域与软召回
        if (
            normalized not in _NO_TOOL_TASKS
            and cfg.llm_tools_enabled
            and cfg.llm_tools_selective
            and str(user_text or "").strip()
        ):
            record_bot_llm_task(normalized or "llm_chat", "selective_empty")
            if bool(getattr(cfg, "llm_tools_soft_recall_enabled", True)):
                record_bot_llm_task(normalized or "llm_chat", "soft_recall_empty")
        if catalog is None:
            return {}
    source = str(catalog.selection.selection_source or "").strip().lower()
    if catalog.selection.inventory_intent:
        record_bot_llm_task(normalized or "llm_chat", "inventory_hit")
    if source.startswith("soft_recall"):
        record_bot_llm_task(normalized or "llm_chat", "soft_recall_hit")
    elif source.startswith("selective"):
        record_bot_llm_task(normalized or "llm_chat", "selective_hit")
    elif source == "discovery":
        record_bot_llm_task(normalized or "llm_chat", "tools_find_offered")
    elif catalog.selection.selective_enabled and source not in {"inventory", "all", "activated"}:
        record_bot_llm_task(normalized or "llm_chat", "selective_hit")
    schemas = openai_schemas_from_catalog(catalog)
    payload: dict[str, Any] = {
        "tools_enabled": True,
        "tool_catalog": catalog.model_dump(mode="json"),
        "tool_schemas": schemas,
        "tool_schema_count": int(catalog.selection.schema_count),
        "selection_source": source or "all",
        "ask_before_call": bool(catalog.selection.ask_before_call),
        "missing_required_params": dict(catalog.selection.missing_required_params or {}),
        "soft_recall_confidence": int(catalog.selection.soft_recall_confidence or 0),
        "semantic_recall_confidence": int(catalog.selection.semantic_recall_confidence or 0),
        "semantic_recall_candidates": list(catalog.selection.semantic_recall_candidates or []),
        "activated_tools": sorted(activated_names.intersection(item.name for item in catalog.tools)),
        "pending_tool_call": pending_payload,
        "result_recall_tools": sorted(recall_names),
        "inventory_intent": bool(catalog.selection.inventory_intent),
    }
    if correction and any(item.name == correction["tool"] for item in catalog.tools):
        key = "media_correction" if correction["tool"] in MEDIA_REQUESTS else "query_followup"
        payload[key] = correction
        return payload
    from pallas.product.llm.tools.pending_args import is_confirm_followup_text

    if (
        source == "activated"
        and isinstance(pending_payload, dict)
        and bool(pending_payload.get("requires_confirmation"))
        and is_confirm_followup_text(user_text)
        and len(catalog.tools) == 1
        and catalog.tools[0].name == pending_payload["tool"]
    ):
        payload["tool_choice_prefer"] = "required"
    elif source == "wake":
        payload["tool_choice_prefer"] = "required"
    elif pending_payload is None and prefer_required_tool(catalog, user_text):
        payload["tool_choice_prefer"] = "required"
    return payload


def build_tools_catalog_ui() -> dict[str, Any]:
    """WebUI 工具清单：全量可见 tool + 策略门闸 + 覆写字段。"""
    from pallas.product.llm.tools.metadata import iter_package_declared_llm_tools

    cfg = get_llm_config()
    kb = get_arknights_kb_config()
    ensure_tools_loaded()
    blacklist = {item.strip().lower() for item in cfg.llm_tools_blacklist if item.strip()}
    eligible_names = {spec.name for spec in iter_eligible_tool_specs()}
    overrides = load_tool_overrides()
    items: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for spec in iter_registered_tools():
        if not spec.visible_in_ui:
            continue
        entry = catalog_entry_for_spec(spec)
        override = overrides.get(spec.name) or {}
        disabled_reason: str | None = None
        if tool_override_disabled(spec.name):
            disabled_reason = "override_disabled"
        elif not cfg.llm_tools_enabled:
            disabled_reason = "tools_disabled"
        elif spec.source == LlmToolSource.MCP and (
            (server := configured_mcp_server(cfg.mcp_servers, spec.mcp_server_id)) is None or not server.enabled
        ):
            disabled_reason = "mcp_server_disabled"
        elif spec.name.lower() in blacklist or spec.domains.intersection(blacklist):
            disabled_reason = "blacklisted"
        elif spec.domains.intersection({"arknights", "prts"}) and not kb.arknights_kb_enabled:
            disabled_reason = "arknights_kb_disabled"
        elif "prts" in spec.domains and not kb.prts_corpus_enabled:
            disabled_reason = "prts_corpus_disabled"
        declared_hints = sorted(str(h) for h in (spec.hints or frozenset()) if str(h).strip())
        effective_hints = sorted(effective_tool_hints(spec))
        items.append({
            "name": entry.name,
            "description": entry.description,
            "parameters": entry.parameters,
            "source": entry.source,
            "domains": list(entry.domains),
            "capabilities": list(entry.capabilities),
            "command_id": entry.audit.command_id,
            "plugin_name": entry.audit.plugin_name,
            "provider_name": entry.audit.provider_name,
            "mcp_server_id": entry.audit.mcp_server_id,
            "estimated_duration_ms": entry.estimated_duration_ms,
            "cost_hint": entry.cost_hint,
            "read_only": entry.read_only,
            "approval_required": entry.approval_required,
            "reversible": entry.reversible,
            "idempotency_key": entry.idempotency_key,
            "max_execution_ms": entry.max_execution_ms,
            "background_ok": entry.background_ok,
            "display_mode": entry.display_mode,
            "eligible": spec.name in eligible_names and disabled_reason is None,
            "disabled_reason": disabled_reason,
            "hints": declared_hints,
            "effective_hints": effective_hints,
            "visibility": effective_tool_visibility(spec),
            "declared_visibility": str(spec.visibility or "visible"),
            "override": {
                "description": str(override.get("description") or "") or None,
                "hints": list(override["hints"]) if isinstance(override.get("hints"), list) else None,
                "visibility": override.get("visibility"),
                "disabled": bool(override.get("disabled")) if "disabled" in override else None,
            },
        })
        seen_names.add(entry.name)
    # 分片 hub 不加载 drink/llm_chat：把 packages 声明补进只读清单，便于对照
    for plugin_name, _title, decl in iter_package_declared_llm_tools():
        if decl.name in seen_names:
            continue
        disabled_reason = "plugin_not_in_process"
        if not cfg.llm_tools_enabled:
            disabled_reason = "tools_disabled"
        elif decl.name.lower() in blacklist:
            disabled_reason = "blacklisted"
        override = overrides.get(decl.name) or {}
        declared_hints = [str(h).strip() for h in (getattr(decl, "hints", None) or []) if str(h).strip()]
        items.append({
            "name": decl.name,
            "description": decl.description,
            "parameters": decl.parameters or {"type": "object", "properties": {}},
            "source": LlmToolSource.PLUGIN_COMMAND.value,
            "domains": ["command", plugin_name],
            "capabilities": ["side_effecting", "requires_group_context"],
            "command_id": decl.command_id,
            "plugin_name": plugin_name,
            "provider_name": None,
            "mcp_server_id": None,
            "eligible": False,
            "disabled_reason": disabled_reason,
            "hints": declared_hints,
            "effective_hints": declared_hints,
            "visibility": str(getattr(decl, "visibility", "visible") or "visible"),
            "declared_visibility": str(getattr(decl, "visibility", "visible") or "visible"),
            "override": {
                "description": str(override.get("description") or "") or None,
                "hints": list(override["hints"]) if isinstance(override.get("hints"), list) else None,
                "visibility": override.get("visibility"),
                "disabled": bool(override.get("disabled")) if "disabled" in override else None,
            },
        })
        seen_names.add(decl.name)
    items.sort(key=operator.itemgetter("name"))
    from pallas.product.llm.tools.mcp_bootstrap import mcp_registration_snapshot

    return {
        "items": items,
        "count": len(items),
        "policy": {
            "tools_enabled": bool(cfg.llm_tools_enabled),
            "selective_enabled": bool(cfg.llm_tools_selective),
            "max_rounds": int(cfg.llm_tools_max_rounds),
            "blacklist": [str(item) for item in (cfg.llm_tools_blacklist or []) if str(item).strip()],
            "arknights_kb_enabled": bool(kb.arknights_kb_enabled),
            "prts_corpus_enabled": bool(kb.prts_corpus_enabled),
            "desc_max_len": int(cfg.llm_tools_desc_max_len),
            "mcp": mcp_registration_snapshot(),
        },
        "overrides": overrides,
    }


def build_tools_ui_rows() -> list[dict[str, Any]]:
    return list(build_tools_catalog_ui().get("items") or [])
