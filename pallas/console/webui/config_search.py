"""Metadata-only index of console settings (never read values or defaults)."""

from __future__ import annotations

from typing import Any

from .env_sections import _base_section_by_id
from .field_labels import webui_field_label
from .plugin_api import (
    plugin_config_field_groups,
    plugin_config_model_by_name,
    plugin_field_env_key,
    plugin_nested_field_leaves,
)

_MAX_PLUGINS = 160
_MAX_FIELDS = 6000


def _field(name: str, field: Any, env_key: str) -> dict[str, Any] | None:
    extra = field.json_schema_extra
    extra = extra if isinstance(extra, dict) else {}
    if extra.get("ui_hidden"):
        return None
    return {
        "name": name,
        "label": str(extra.get("label") or webui_field_label(name) or name)[:200],
        "description": str(field.description or "").strip()[:1200],
        "env_key": env_key,
        "group": str(extra.get("ui_group") or "")[:100],
        "surface": str(extra.get("ui_surface") or "")[:100],
    }


def _model_rows(model: Any, fields: dict[str, str]) -> list[dict[str, Any]]:
    return [
        row
        for name, env_key in fields.items()
        if name in model.model_fields and (row := _field(name, model.model_fields[name], env_key)) is not None
    ]


def _core_rows() -> list[dict[str, Any]]:
    from .control_plane_section import _FIELD_ORDER, _FIELD_TO_ENV, ControlPlaneWebuiConfig
    from .corpus_federation_section import (
        _FIELD_TO_ENV_ALL,
        _WEBUI_FIELD_NAMES,
        CorpusFederationWebuiConfig,
        CorpusReplyPerfConfig,
    )

    rows = []
    for section_id in ("command_start", "message_scrub", "ingress_fanout", "ingress_dispatch", "mail"):
        section = _base_section_by_id(section_id)
        if section is None:
            continue
        fields = {key: env for key, env in section.field_to_env.items() if key not in section.skip_fields}
        rows.extend({**row, "group": section.title} for row in _model_rows(section.model_cls, fields))
    rows.extend(
        {**row, "group": "多机协同"}
        for row in _model_rows(ControlPlaneWebuiConfig, {key: _FIELD_TO_ENV[key] for key in _FIELD_ORDER})
    )
    corpus_fields = {key: _FIELD_TO_ENV_ALL[key] for key in _WEBUI_FIELD_NAMES}
    for model in (CorpusFederationWebuiConfig, CorpusReplyPerfConfig):
        rows.extend({**row, "group": "社区共享接话库"} for row in _model_rows(model, corpus_fields))
    return rows


def config_search_index(catalog: list[dict[str, Any]]) -> dict[str, Any]:
    from pallas.product.llm.webui_ui import STRATEGY_GROUPS, attach_llm_ui_field_meta

    rows: list[dict[str, Any]] = []
    complete = True

    def append(scope: str, source: str, title: str, fields: list[dict[str, Any]]) -> None:
        rows.extend({"scope": scope, "source": source, "source_label": title, **row} for row in fields)

    append("core", "pb_core", "基础配置", _core_rows())
    for section_id, title in (("llm", "AI 配置"), ("arknights_kb", "方舟知识库"), ("log_level", "日志级别")):
        section = _base_section_by_id(section_id)
        if section is None:
            continue
        fields = _model_rows(
            section.model_cls,
            {key: value for key, value in section.field_to_env.items() if key not in section.skip_fields},
        )
        if section_id == "llm":
            attach_llm_ui_field_meta(fields)
            group_by_id = {str(g["id"]): g for g in STRATEGY_GROUPS}
            visible = []
            for row in fields:
                surface = row.pop("ui_surface", "")
                group_id = row.pop("ui_group", "")
                if row["name"] == "llm_chat_enabled":
                    surface = "header"
                elif not surface or surface == "internal":
                    continue
                group = group_by_id.get(group_id, {})
                row["surface"] = surface
                row["group"] = str(group.get("title") or group_id)
                row["anchor"] = str(group.get("anchor_id") or group_id)
                # Do not include supplemental metadata (deps, choices, values).
                visible.append({
                    k: row[k] for k in ("name", "label", "description", "env_key", "surface", "group", "anchor")
                })
            fields = visible
        append(section_id, section_id, title, fields)

    seen = {"pb_core"}
    configurable = [row for row in catalog if row.get("configurable") or row.get("has_config")]
    if len(configurable) > _MAX_PLUGINS:
        complete = False
    for plugin in configurable[:_MAX_PLUGINS]:
        name = str(plugin.get("resolved_plugin_id") or plugin.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        metadata = plugin.get("metadata") or {}
        title = str(metadata.get("name") or name)[:200]
        try:
            _, _, model = plugin_config_model_by_name(name)
            fields = [
                row
                for leaf in plugin_nested_field_leaves(model)
                if (row := _field(leaf["name"], leaf["field"], plugin_field_env_key(name, leaf["name"]))) is not None
            ]
            groups = plugin_config_field_groups(name, [{**row, "ui_group": row["group"]} for row in fields]) or []
            group_titles = {
                key: str(group.get("title") or "") for group in groups for key in group.get("field_names", [])
            }
            for row in fields:
                row["group"] = group_titles.get(row["name"], row["group"])
            append("plugin", name, title, fields)
        except (ValueError, ImportError, TypeError, RuntimeError):
            complete = False
    if len(rows) > _MAX_FIELDS:
        complete = False
    return {"fields": rows[:_MAX_FIELDS], "complete": complete}
