"""WebUI 多机协同配置段。"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from pydantic_core import PydanticUndefined

from pallas.console.webui.field_help import field_help, normalize_field_description
from pallas.core.foundation.config.repo_settings import (
    env_value_to_str,
    repo_env_raw_value,
    upsert_repo_settings_items,
)
from pallas.product.control_plane.webui_config import (
    ControlPlaneWebuiConfig,
    get_control_plane_webui_config,
    repair_misplaced_federate_redis_env,
    setting_str,
)
from pallas.product.corpus.config import parse_tristate

CONTROL_PLANE_SECTION_ID = "control_plane"
CONTROL_PLANE_TITLE = "多机协同"

_TRI_CHOICES = ["auto", "true", "false"]

_FIELD_TO_ENV: dict[str, str] = {
    "enabled": "PALLAS_CONTROL_PLANE_ENABLED",
    "bootstrap_url": "PALLAS_CONTROL_PLANE_BOOTSTRAP_URL",
    "instance_secret": "PALLAS_INSTANCE_SECRET",
    "federate_id": "PALLAS_FEDERATE_ID",
    "deployment_name": "PALLAS_FEDERATE_DEPLOYMENT_NAME",
    "federate_ingress_enabled": "PALLAS_FEDERATE_INGRESS_ENABLED",
    "ingress_bypass_unified": "PALLAS_FEDERATE_INGRESS_BYPASS_UNIFIED",
    "federate_redis_prefix": "PALLAS_FEDERATE_REDIS_PREFIX",
    "coord_redis_url": "PALLAS_FEDERATE_COORD_REDIS_URL",
    "claim_ttl_sec": "PALLAS_FEDERATE_CLAIM_TTL_SEC",
    "prefer_local_owner": "PALLAS_FEDERATE_PREFER_LOCAL_OWNER",
}

_FIELD_ORDER: tuple[str, ...] = (
    "enabled",
    "instance_secret",
    "bootstrap_url",
    "federate_id",
    "deployment_name",
    "federate_ingress_enabled",
    "prefer_local_owner",
    "ingress_bypass_unified",
    "coord_redis_url",
    "federate_redis_prefix",
    "claim_ttl_sec",
)


def _coord_redis_hint() -> str:
    try:
        redis_url = str(repo_env_raw_value("REDIS_URL") or "").strip()
    except Exception:
        redis_url = ""
    if redis_url:
        return "通用 REDIS_URL 不会自动用于多机协同；需单独配置各部署共享的联邦 Redis。"
    return "留空时使用专用的联邦 Redis 配置，通常由中心下发；不会自动复用通用 REDIS_URL。"


def _enabled_raw() -> str:
    raw = setting_str("PALLAS_CONTROL_PLANE_ENABLED", "true").strip().lower()
    return raw if raw in _TRI_CHOICES else "true"


def _field_row(key: str, cur: Any) -> dict[str, Any]:
    from pallas.console.webui.enum_labels import attach_choice_labels
    from pallas.console.webui.field_labels import webui_field_label

    f = ControlPlaneWebuiConfig.model_fields[key]
    default_value = None if f.default is PydanticUndefined else f.default
    row: dict[str, Any] = {
        "name": key,
        "label": webui_field_label(key) or key,
        "kind": "string",
        "required": bool(f.is_required()),
        "description": normalize_field_description(str(f.description or "")),
        "env_key": _FIELD_TO_ENV[key],
        "default": default_value,
        "current": cur,
    }
    if key == "enabled":
        row["kind"] = "enum"
        row["choices"] = _TRI_CHOICES
        row["current"] = _enabled_raw()
        row["description"] = field_help(
            "是否向社区中心自动领取协同配置",
            "一般选「自动」或「开启」；关闭后不再向中心拉取配置",
            "默认已开启；入池密钥可留空，启动时会自动从中心写入",
        )
    elif key == "instance_secret":
        row["description"] = field_help(
            "加入多机协同池的密钥",
            "可留空：控制面开启时启动会自动从社区中心拉取并保存",
            "也可在「统计与语料 → 多机协同」复制后粘贴；与共享语料口令无关",
        )
    elif key == "bootstrap_url":
        row["description"] = field_help(
            "向中心拉取协同配置的网址",
            "留空即可，程序会按统计主站与备站自动选择",
            "仅自建中心或特殊网络时再填写完整地址",
        )
    elif key == "federate_id":
        row["description"] = field_help(
            "所属协同池编号",
            "可留空，填写密钥并由中心下发后会自动写入",
            "多套牛牛要共用同一编号，跨机去重才会生效",
        )
    elif key == "deployment_name":
        row["description"] = field_help(
            "本部署在“牛牛在吗”等协同命令中的显示名",
            "例如“部署 A”；不同机器建议填写不同名称",
        )
    elif key == "federate_ingress_enabled":
        row["kind"] = "enum"
        row["choices"] = _TRI_CHOICES
        raw = str(cur or "auto").strip().lower()
        row["current"] = raw if raw in _TRI_CHOICES else "auto"
        row["description"] = field_help(
            "避免多套牛牛对同一条群消息各回复一遍，并发布本站账号供对方识别为 bot",
            "选「自动」：已有协同池编号且去重服务可用时开启",
            "各部署均可启用；对方也须入同一池并发布名单，AI/复读才会当 bot 忽略",
        )
    elif key == "ingress_bypass_unified":
        row["kind"] = "bool"
        row["current"] = bool(cur)
        row["description"] = field_help(
            "单进程模式下命令是否跳过去重门控",
            "开启后命令响应更快，但不再参与跨机去重",
            "默认关闭；仅本地排障或你明确不需要去重时再开",
        )
    elif key == "prefer_local_owner":
        row["kind"] = "bool"
        row["current"] = bool(cur)
        row["description"] = field_help(
            "命令群归属优先本机",
            "开启后：本机能处理的命令固定由本机当主人，不再与同池其它部署轮换",
            "本机不会的命令仍按能力环与轮换规则；默认关闭，适合自托管想少抢答时打开",
        )
    elif key == "coord_redis_url":
        row["description"] = field_help(
            "各套牛牛共用的去重服务器地址",
            "一般留空，由中心自动下发；调试时可手填",
            _coord_redis_hint(),
        )
    elif key == "federate_redis_prefix":
        row["description"] = field_help(
            "去重记录在服务器里的键名前缀",
            "一般留空，由中心或池编号自动生成",
            "仅影响多机去重记录，不影响其它 Redis 功能",
        )
    elif key == "claim_ttl_sec":
        row["kind"] = "number"
        row["current"] = int(cur or 86400)
        row["description"] = field_help(
            "去重标记在服务器上保留多少秒",
            "越长越能避免重复抢答；越短则旧记录释放更快",
            "未手填时跟随中心下发；常见为 7200 或 86400 秒",
        )
    attach_choice_labels(row)
    return row


def control_plane_payload(*, current_values: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = get_control_plane_webui_config()
    data = cfg.model_dump(mode="python")
    data["enabled"] = _enabled_raw()
    if current_values is not None:
        data = {**data, **current_values}
    fields = [_field_row(k, data.get(k)) for k in _FIELD_ORDER]
    return {
        "plugin": CONTROL_PLANE_SECTION_ID,
        "module": "pallas.product.control_plane",
        "hot_reload": True,
        "fields": fields,
        "field_groups": [
            {
                "id": "join",
                "title": "入池与中心配置",
                "description": "启用多机协同并填写中心地址与实例密钥。",
                "field_names": ["enabled", "instance_secret", "bootstrap_url"],
            },
            {
                "id": "pool",
                "title": "协同池与消息去重",
                "description": "协同池标识、群归属与跨实例消息去重。",
                "field_names": [
                    "federate_id",
                    "deployment_name",
                    "federate_ingress_enabled",
                    "prefer_local_owner",
                    "ingress_bypass_unified",
                ],
            },
            {
                "id": "redis",
                "title": "去重服务器（进阶）",
                "description": "多进程共享去重时的 Redis 地址、键前缀与保留时间。",
                "advanced": True,
                "field_names": ["coord_redis_url", "federate_redis_prefix", "claim_ttl_sec"],
            },
        ],
    }


def _coerce_bool(value: Any, *, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    raise ValueError(f"{field_name} 须为 true 或 false")


def _coerce_int(value: Any, *, field_name: str, min_v: int) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError) as e:
        raise ValueError(f"{field_name} 须为整数") from e
    if parsed < min_v:
        raise ValueError(f"{field_name} 须大于等于 {min_v}")
    return parsed


def prepare_control_plane_patch(patch: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
    from .env_sections import WebuiConfigInputError

    allowed = set(_FIELD_ORDER)
    for k in patch:
        if k not in allowed:
            raise WebuiConfigInputError
    cfg = get_control_plane_webui_config()
    merged = cfg.model_dump(mode="python")
    merged["enabled"] = _enabled_raw()
    merged.update(patch)
    if "enabled" in patch:
        en = str(patch["enabled"]).strip().lower()
        if en not in _TRI_CHOICES:
            raise WebuiConfigInputError
        merged["enabled"] = en
    if "federate_ingress_enabled" in patch:
        ing = str(patch["federate_ingress_enabled"]).strip().lower()
        if ing not in _TRI_CHOICES:
            raise WebuiConfigInputError
        merged["federate_ingress_enabled"] = ing
    if "ingress_bypass_unified" in patch:
        try:
            merged["ingress_bypass_unified"] = _coerce_bool(
                patch["ingress_bypass_unified"],
                field_name="ingress_bypass_unified",
            )
        except ValueError:
            raise WebuiConfigInputError from None
    if "prefer_local_owner" in patch:
        try:
            merged["prefer_local_owner"] = _coerce_bool(
                patch["prefer_local_owner"],
                field_name="prefer_local_owner",
            )
        except ValueError:
            raise WebuiConfigInputError from None
    if "claim_ttl_sec" in patch:
        try:
            merged["claim_ttl_sec"] = _coerce_int(patch["claim_ttl_sec"], field_name="claim_ttl_sec", min_v=60)
        except ValueError:
            raise WebuiConfigInputError from None

    enabled_bool = parse_tristate(str(merged["enabled"]), default=True) is not False
    try:
        validated = ControlPlaneWebuiConfig(
            enabled=enabled_bool,
            bootstrap_url=str(merged.get("bootstrap_url") or ""),
            instance_secret=str(merged.get("instance_secret") or ""),
            federate_id=str(merged.get("federate_id") or ""),
            deployment_name=str(merged.get("deployment_name") or "").strip(),
            federate_ingress_enabled=str(merged.get("federate_ingress_enabled") or "auto"),
            ingress_bypass_unified=bool(merged.get("ingress_bypass_unified")),
            prefer_local_owner=bool(merged.get("prefer_local_owner")),
            federate_redis_prefix=str(merged.get("federate_redis_prefix") or ""),
            coord_redis_url=str(merged.get("coord_redis_url") or ""),
            claim_ttl_sec=int(merged.get("claim_ttl_sec") or 86400),
        ).model_dump(mode="python")
    except ValidationError:
        raise WebuiConfigInputError from None

    items: dict[str, str] = {}
    if "enabled" in patch:
        items["PALLAS_CONTROL_PLANE_ENABLED"] = str(merged["enabled"])
    for k in patch:
        if k == "enabled":
            continue
        env_key = _FIELD_TO_ENV[k]
        items[env_key] = env_value_to_str(validated[k])
    if "coord_redis_url" in patch and not str(validated.get("coord_redis_url") or "").strip():
        items["PALLAS_FEDERATE_COORD_REDIS_URL"] = ""

    return items, validated


def apply_control_plane_patch(patch: dict[str, Any], *, inherit: frozenset[str] = frozenset()) -> dict[str, Any]:
    items, validated = prepare_control_plane_patch(patch)
    remove = cleared_coord_keys(items)
    if inherit or remove:
        upsert_repo_settings_items(items, inherit=inherit.intersection(items), remove=remove)
    else:
        upsert_repo_settings_items(items)
    return activate_control_plane(items, validated)


def cleared_coord_keys(items: dict[str, str]) -> frozenset[str]:
    key = "PALLAS_FEDERATE_COORD_REDIS_URL"
    return frozenset({key}) if items.get(key) == "" else frozenset()


def activate_control_plane(items: dict[str, str], validated: dict[str, Any]) -> dict[str, Any]:
    repair_misplaced_federate_redis_env()

    runtime_status = "unknown"
    refresh_scheduled = False
    try:
        from nonebot import logger

        from pallas.core.platform.federate.config import clear_federate_config_cache
        from pallas.product.control_plane.bootstrap_client import (
            clear_bootstrap_runtime_caches,
            refresh_control_plane_bootstrap,
        )
        from pallas.product.control_plane.config import clear_control_plane_config_cache
        from pallas.product.control_plane.webui_config import clear_control_plane_webui_config_cache

        clear_control_plane_webui_config_cache()
        clear_control_plane_config_cache()
        clear_federate_config_cache()
        clear_bootstrap_runtime_caches()
        import asyncio

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(refresh_control_plane_bootstrap(force=True))
            refresh_scheduled = True
        except RuntimeError:
            asyncio.run(refresh_control_plane_bootstrap(force=True))
        result = "refresh scheduled" if refresh_scheduled else "bootstrap refreshed"
        logger.info("control_plane: webui config saved, {}", result)
    except Exception as e:
        runtime_status = "reload_failed"
        from nonebot import logger

        logger.warning("control_plane hot reload failed: {}", e)

    out = validated.copy()
    out["enabled"] = items.get("PALLAS_CONTROL_PLANE_ENABLED") or _enabled_raw()
    data = control_plane_payload(current_values=out)
    from .env_sections import common_config_application

    data["application"] = common_config_application(runtime_status)
    return data
