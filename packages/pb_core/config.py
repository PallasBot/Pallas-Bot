"""牛牛核心插件 WebUI 配置（原通用配置横切段聚合）。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from pallas.console.webui.inheritance import attach_inheritance, resolve_inheritance
from pallas.console.webui.registry import PluginWebuiConfigHooks, register_plugin_webui_config

# 各段字段归属（用于 PATCH 路由）
_MESSAGE_SCRUB_FIELDS = frozenset({
    "inbound_filter_substrings",
    "scrub_lexicon_path",
    "scrub_lexicon_extra",
    "scrub_review_providers",
    "scrub_api_url",
    "inbound_filter_api_url",
    "inbound_filter_api_key",
    "inbound_filter_api_timeout_sec",
    "inbound_filter_api_fail_open",
    "scrub_baidu_api_key",
    "scrub_baidu_secret_key",
    "scrub_baidu_censor_url",
    "scrub_baidu_strategy_id",
    "scrub_baidu_block_suspected",
})
_MAIL_FIELDS = frozenset({"smtp_user", "smtp_password", "smtp_server", "smtp_port", "smtp_notice_email"})
_COMMAND_START_FIELDS = frozenset({"command_start"})
_INGRESS_FANOUT_FIELDS = frozenset({"greeting_fanout_texts"})
_INGRESS_DISPATCH_FIELDS = frozenset({
    "matcher_dispatch_enabled",
    "chat_drop_on_overload",
    "route_index_enabled",
    "dispatch_lanes_enabled",
    "lane_chat_adaptive_max",
    "send_queue_enabled",
    "gate_queue_warn_ms",
})

_PB_CORE_SECTION_ORDER: tuple[tuple[str, frozenset[str]], ...] = (
    ("command_start", _COMMAND_START_FIELDS),
    ("message_scrub", _MESSAGE_SCRUB_FIELDS),
    ("ingress_fanout", _INGRESS_FANOUT_FIELDS),
    ("ingress_dispatch", _INGRESS_DISPATCH_FIELDS),
    ("mail", _MAIL_FIELDS),
    ("control_plane", frozenset()),  # 动态解析
    ("corpus_federation", frozenset()),
)

_FIELD_TO_SECTION: dict[str, str] = {}
for _sid, _names in _PB_CORE_SECTION_ORDER:
    for _name in _names:
        _FIELD_TO_SECTION[_name] = _sid


class Config(BaseModel):
    """占位模型；实际读写走各子段 payload。"""

    model_config = ConfigDict(extra="allow")


def _load_control_plane_field_names() -> frozenset[str]:
    from pallas.console.webui.control_plane_section import _FIELD_ORDER

    return frozenset(_FIELD_ORDER)


def _load_corpus_field_names() -> frozenset[str]:
    from pallas.console.webui.corpus_federation_section import _WEBUI_FIELD_NAMES

    return frozenset(_WEBUI_FIELD_NAMES)


def _ensure_field_routes() -> None:
    for name in _load_control_plane_field_names():
        _FIELD_TO_SECTION.setdefault(name, "control_plane")
    for name in _load_corpus_field_names():
        _FIELD_TO_SECTION.setdefault(name, "corpus_federation")


_ensure_field_routes()


def field_section_id(field_name: str) -> str | None:
    sid = _FIELD_TO_SECTION.get(field_name)
    if sid:
        return sid
    if field_name in _load_control_plane_field_names():
        return "control_plane"
    if field_name in _load_corpus_field_names():
        return "corpus_federation"
    return None


def _section_payload(section_id: str, *, current_values: dict[str, Any] | None = None) -> dict[str, Any]:
    if section_id == "control_plane":
        from pallas.console.webui.control_plane_section import control_plane_payload

        return control_plane_payload(current_values=current_values)
    if section_id == "corpus_federation":
        from pallas.console.webui.corpus_federation_section import corpus_federation_payload

        return corpus_federation_payload(current_values=current_values)
    from pallas.console.webui.env_sections import webui_env_section_payload

    return webui_env_section_payload(section_id, current_values=current_values)


def _section_visible(section_id: str) -> bool:
    if section_id == "message_scrub":
        try:
            from pallas.product.message_scrub.config import is_message_scrub_enabled

            return is_message_scrub_enabled()
        except Exception:
            return False
    return True


def _merge_current_values(
    base: dict[str, Any] | None,
    section_id: str,
    part: dict[str, Any],
) -> dict[str, Any] | None:
    if base is None:
        return None
    names = {f["name"] for f in part.get("fields") or []}
    subset = {k: v for k, v in base.items() if k in names}
    return subset or None


def pb_core_webui_payload(*, current_values: dict[str, Any] | None = None) -> dict[str, Any]:
    from pallas.core.foundation.config.repo_settings import repo_env_setting_sources_upper

    sources = repo_env_setting_sources_upper()
    fields: list[dict[str, Any]] = []
    field_groups: list[dict[str, Any]] = []
    section_titles = {
        "command_start": "命令前缀",
        "message_scrub": "消息审查",
        "ingress_fanout": "全员同响命令",
        "ingress_dispatch": "消息处理与发送",
        "mail": "邮件发送（SMTP）",
        "control_plane": "多机协同",
        "corpus_federation": "社区共享接话库",
    }

    for section_id, _ in _PB_CORE_SECTION_ORDER:
        if not _section_visible(section_id):
            continue
        preview = _section_payload(section_id)
        part_current = _merge_current_values(current_values, section_id, preview) if current_values else None
        part = _section_payload(section_id, current_values=part_current) if part_current else preview
        part_fields = list(part.get("fields") or [])
        for row in part_fields:
            if row["name"] == "command_start":
                from pallas.core.foundation.command_start_config import DEFAULT_COMMAND_START

                row["default"] = list(DEFAULT_COMMAND_START)
                row["impact"] = "修改后需重启 Bot"
                row["restart_required"] = True
            if row["name"] in {
                "corpus_backfill_interval_sec",
                "corpus_backfill_batch_size",
                "corpus_backfill_max_per_minute",
            }:
                row["ui_depends_on"] = {"corpus_backfill_enabled": "true"}
            if row["name"] in {"command_start", "scrub_review_providers", "inbound_filter_substrings"}:
                row["ui_tier"] = "common"
            if row.get("env_key"):
                row.setdefault("value_source", sources.get(row["env_key"], "default"))
        fields.extend(part_fields)
        groups = part.get("field_groups")
        if groups:
            field_groups.extend(
                {
                    **group,
                    "area": section_id,
                    "area_title": section_titles[section_id],
                    "id": f"{section_id}__{group.get('id', 'default')}",
                }
                for group in groups
            )
        elif part_fields:
            field_groups.append({
                "id": section_id,
                "area": section_id,
                "area_title": section_titles[section_id],
                "title": section_titles.get(section_id, section_id),
                "field_names": [f["name"] for f in part_fields],
            })

    attach_inheritance(fields, preview=True)
    return {
        "plugin": "pb_core",
        "module": "packages.pb_core",
        "fields": fields,
        "field_groups": field_groups,
        "hot_reload": True,
    }


def _split_patch(patch: dict[str, Any]) -> dict[str, dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for key, value in patch.items():
        sid = field_section_id(key)
        if sid is None:
            raise ValueError(f"未知配置项: {key}")
        buckets.setdefault(sid, {})[key] = value
    return buckets


def apply_pb_core_patch(patch: dict[str, Any]) -> dict[str, Any]:
    if not patch:
        raise ValueError("patch 为空")
    inherit = frozenset()
    if "__inherit__" in patch:
        patch, inherit = resolve_inheritance(patch, pb_core_webui_payload()["fields"])
    buckets = _split_patch(patch)
    options = {"inherit": inherit} if inherit else {}
    if len(buckets) > 1:
        from pallas.console.webui.env_sections import preflight_core_patch

        for section_id, subpatch in buckets.items():
            preflight_core_patch(section_id, subpatch)
    merged_values: dict[str, Any] = {}
    completed_sections: list[str] = []
    runtime_statuses: list[str] = []
    for index, (section_id, subpatch) in enumerate(buckets.items()):
        section_returned = False
        try:
            if section_id == "control_plane":
                from pallas.console.webui.control_plane_section import apply_control_plane_patch

                last_payload = apply_control_plane_patch(subpatch, **options)
            elif section_id == "corpus_federation":
                from pallas.console.webui.corpus_federation_section import apply_corpus_federation_patch

                last_payload = apply_corpus_federation_patch(subpatch, **options)
            else:
                from pallas.console.webui.env_sections import apply_webui_env_section_patch

                last_payload = apply_webui_env_section_patch(section_id, subpatch, **options)
            section_returned = True
            completed_sections.append(section_id)
            runtime_statuses.append(
                str((last_payload.get("application") or {}).get("runtime_status") or "unknown"),
            )
            for row in last_payload.get("fields") or []:
                merged_values[str(row["name"])] = row.get("current")
        except Exception as exc:
            from pallas.console.webui.env_sections import WebuiConfigInputError

            if not completed_sections and not section_returned and isinstance(exc, WebuiConfigInputError):
                raise
            from pallas.console.webui.plugin_api import PluginConfigApplyError

            if section_returned and index == len(buckets) - 1:
                save_state, write_state = "unknown", "written"
            elif completed_sections:
                save_state, write_state = "partial", "partial"
            else:
                save_state, write_state = "unknown", "unknown"
            raise PluginConfigApplyError(
                save_state=save_state,
                write_state=write_state,
                saved_sections=completed_sections,
                failed_section=section_id,
            ) from None
    try:
        data = pb_core_webui_payload(current_values=merged_values)
        from pallas.console.webui.env_sections import common_config_application

        if "reload_failed" in runtime_statuses:
            runtime_status = "reload_failed"
        elif "unknown" in runtime_statuses:
            runtime_status = "unknown"
        elif "restart_required" in runtime_statuses:
            runtime_status = "restart_required"
        elif runtime_statuses and all(status == "applied" for status in runtime_statuses):
            runtime_status = "applied"
        else:
            runtime_status = "unknown"
        data["application"] = common_config_application(runtime_status)
    except Exception:
        from pallas.console.webui.plugin_api import PluginConfigApplyError

        raise PluginConfigApplyError(
            save_state="unknown",
            write_state="written",
            saved_sections=completed_sections,
            failed_section="unknown",
        ) from None
    return data


def get_pb_core_config() -> Config:
    return Config()


def reload_pb_core_config() -> None:
    return None


_hooks = PluginWebuiConfigHooks(
    get=get_pb_core_config,
    reload=reload_pb_core_config,
    clear_cache=lambda: None,
)
for _key in ("packages.pb_core", "packages.pb_core.config", "pb_core"):
    register_plugin_webui_config(_key, _hooks)
