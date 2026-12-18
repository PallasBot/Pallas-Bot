from __future__ import annotations

import math
from threading import Lock
from time import monotonic
from typing import Self

from pydantic import BaseModel, ConfigDict, Field

from pallas.console.webui.field_help import field_help
from pallas.core.foundation.config.repo_settings import (
    repo_env_raw_value,
    repo_layered_dotenv_files_exist,
    repo_settings_disk_revision,
)
from pallas.core.foundation.db.pool_budget import cap_by_pg_pool
from pallas.core.platform.ingress.fleet_dispatch_scale import scaled_dispatch_int

_config_lock = Lock()
_cached: IngressDispatchRuntimeConfig | None = None
_cached_rev: tuple[tuple[int, int], ...] | None = None
_next_revision_check = 0.0


def dispatch_env_raw(name_upper: str) -> str | None:
    raw = repo_env_raw_value(name_upper)
    if raw is not None:
        text = str(raw).strip()
        return text or None
    if not repo_layered_dotenv_files_exist():
        try:
            from nonebot import get_driver

            cfg = get_driver().config
            attr = name_upper.lower()
            if attr in (getattr(cfg, "model_fields_set", None) or set()):
                val = getattr(cfg, attr, None)
                if val is None:
                    return None
                return str(val).strip()
        except ValueError:
            pass
    return None


def dispatch_env_bool(name_upper: str, *, default: bool) -> bool:
    raw = dispatch_env_raw(name_upper)
    if raw is None:
        return default
    text = raw.lower()
    if text in ("0", "false", "no", "off"):
        return False
    if text in ("1", "true", "yes", "on"):
        return True
    return default


def dispatch_env_int(name_upper: str, *, default: int, minimum: int, maximum: int) -> int:
    raw = dispatch_env_raw(name_upper)
    if raw is None:
        return default
    try:
        return max(minimum, min(maximum, int(raw)))
    except ValueError:
        return default


def dispatch_env_int_any(names: tuple[str, ...], *, default: int, minimum: int, maximum: int) -> int:
    """按顺序读取首个有效键，兼容档位的旧环境变量名。"""
    for name in names:
        raw = dispatch_env_raw(name)
        if raw is None:
            continue
        try:
            return max(minimum, min(maximum, int(raw)))
        except ValueError:
            continue
    return default


def dispatch_env_float(name_upper: str, *, default: float, minimum: float) -> float:
    raw = dispatch_env_raw(name_upper)
    if raw is None:
        return default
    try:
        value = float(raw)
        return max(minimum, value) if math.isfinite(value) else default
    except ValueError:
        return default


class IngressDispatchRuntimeConfig(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")

    matcher_dispatch_enabled: bool = Field(
        default=True,
        description=field_help(
            "减少群消息在插件里反复试匹配的开销，闲聊时跳过纯命令类插件",
            "选开或关；多牛、插件多的群一般保持开启",
            "关闭后恢复框架默认匹配方式；保存后立即生效",
        ),
    )
    matcher_dispatch_overload_threshold: int = Field(
        default=24,
        ge=1,
        le=256,
        description=field_help(
            "单条群消息需检查的插件过多时，视为入站过载并暂缓后台任务",
            "填正整数，默认 24；插件特别多时可试 32～48",
            "触发后社区语料 prefetch 等后台任务会暂时让路",
        ),
    )
    chat_drop_on_overload: bool = Field(
        default=False,
        description=field_help(
            "入站过载时是否整段跳过闲聊接话（默认关：降质接话，停学习/LLM）",
            "选开或关；聊天场景建议保持关闭",
            "开启后高峰期牛牛可能突然不接话，仅在极端保命令吞吐时使用",
        ),
    )
    route_index_enabled: bool = Field(
        default=True,
        description=field_help(
            "按命令前缀或全文只激活可能相关的插件，减少无关扫描",
            "选开或关；一般保持开启",
            "关闭后每条消息仍会尝试全部插件 matcher",
        ),
    )
    route_index_strict: bool = Field(
        default=False,
        description=field_help(
            "未收录的命令是否还允许回退到全量插件扫描",
            "关表示漏网命令仍有机会被匹配；开表示只认索引里列出的插件",
            "稳定运行前建议保持关闭，避免命令无反应",
        ),
    )
    dispatch_lanes_enabled: bool = Field(
        default=True,
        description=field_help(
            "按命令、闲聊、数据库、外呼等档位限制同时运行的插件数量",
            "选开或关；一般保持开启",
            "作为启动开关，变更后需重启 Bot；运行中保存不会切换已安装的档位",
        ),
    )
    conversation_scheduler_enabled: bool = Field(
        default=True,
        description=field_help(
            "让同一群的消息按顺序处理，并在活跃群之间公平轮转",
            "选开或关；一般保持开启",
            "变更后需重启 Bot，避免处理中消息切换到不同调度路径",
        ),
    )
    conversation_scheduler_concurrency: int = Field(
        default=8,
        ge=1,
        le=64,
        description=field_help(
            "同时处理多少个群会话",
            "填正整数；默认按 PostgreSQL 连接池容量估算",
            "变更后需重启 Bot 才生效",
        ),
    )
    conversation_scheduler_adaptive_max: int = Field(
        default=12,
        ge=1,
        le=64,
        description=field_help(
            "积压时群消息调度最多能临时扩到多少并发",
            "填正整数，默认 12；只在数据库和发送队列有余量时逐步扩容",
            "变更后需重启 Bot 才生效",
        ),
    )
    conversation_scheduler_adaptive_interval_sec: float = Field(
        default=2.0,
        ge=0.5,
        le=60.0,
        description=field_help(
            "多久检查一次是否需要临时扩容",
            "填秒数，默认 2；积压清空后会恢复基础并发",
            "变更后需重启 Bot 才生效",
        ),
    )
    conversation_scheduler_max_pending: int = Field(
        default=512,
        ge=32,
        le=8192,
        description=field_help(
            "内存中最多等待处理多少条群消息",
            "填正整数；默认 512",
            "达到上限时入站处理会等待空位，变更后需重启 Bot",
        ),
    )
    conversation_scheduler_per_key_pending: int = Field(
        default=32,
        ge=1,
        le=1024,
        description=field_help(
            "单个群最多占用多少条待处理容量，避免热点群堵住其他群",
            "填正整数，默认 32；应小于总待处理上限",
            "变更后需重启 Bot 才生效",
        ),
    )
    passive_repeater_concurrency: int = Field(
        default=8,
        ge=1,
        le=64,
        description=field_help(
            "repeater 接话独立并发池上限",
            "填正整数，默认 8；仅靠并发限速，不丢弃",
            "变更后需重启 Bot 才生效",
        ),
    )
    passive_llm_concurrency: int = Field(
        default=8,
        ge=1,
        le=64,
        description=field_help(
            "LLM 接话独立并发池上限",
            "填正整数，默认 8；仅靠并发限速，不丢弃",
            "变更后需重启 Bot 才生效",
        ),
    )
    conversation_scheduler_startup_concurrency: int = Field(
        default=2,
        ge=1,
        le=64,
        description=field_help(
            "冷启动窗口内群会话调度初始并发，窗口结束前渐进到目标并发",
            "填正整数，默认 2",
            "变更后需重启 Bot 才生效",
        ),
    )
    cold_start_window_sec: float = Field(
        default=60.0,
        ge=0.0,
        le=3600.0,
        description=field_help(
            "启动多久内视为冷启动窗口：闲聊接话降质、调度并发渐进",
            "填秒数，默认 60；0 表示关闭冷启动保护",
            "变更后需重启 Bot 才生效",
        ),
    )
    stale_message_sec: float = Field(
        default=120.0,
        ge=0.0,
        le=3600.0,
        description=field_help(
            "消息时间比当前早超过多少秒视为积压补推，只处理命令、跳过闲聊与复读",
            "填秒数，默认 120；0 表示关闭积压丢弃",
            "变更后需重启 Bot 才生效",
        ),
    )
    conversation_scheduler_llm_reserved: int = Field(
        default=6,
        ge=0,
        le=32,
        description=field_help(
            "高峰期为 LLM 对话保留的调度槽位，不限制 LLM 自身并发",
            "填正整数；默认 6，普通闲聊会为 LLM 让出这些槽位",
            "变更后需重启 Bot 才生效",
        ),
    )
    lane_acquire_timeout_sec: float = Field(
        default=1.0,
        ge=0.0,
        le=30.0,
        description=field_help(
            "某个插件等待空闲档位最多等多久",
            "填秒数，默认 1.0；繁忙群可试 0.5～2.0",
            "超时则跳过该次执行；命令流量可能收到忙回复",
        ),
    )
    lane_wait_overload_ms: int = Field(
        default=250,
        ge=50,
        le=5000,
        description=field_help(
            "档位排队过久时触发全站过载信号",
            "填毫秒，默认 250",
            "与首页「入站调度」面板中的过载计数联动",
        ),
    )
    lane_busy_reply: bool = Field(
        default=True,
        description=field_help(
            "命令档已满时是否向群里发一句「忙不过来」的人设回复",
            "选开或关；一般保持开启",
            "关闭时静默丢弃，群友可能误以为没触发命令",
        ),
    )
    lane_command: int = Field(
        default=16,
        ge=1,
        le=128,
        description=field_help(
            "同时执行多少条命令类命令",
            "填正整数，默认 16",
            "保存后立即调整档位上限",
        ),
    )
    lane_chat: int = Field(
        default=32,
        ge=1,
        le=256,
        description=field_help(
            "同时执行多少条闲聊、接话类被动插件",
            "填正整数，默认 32；连接池较小时按容量收紧",
            "保存后立即调整档位上限",
        ),
    )
    lane_chat_adaptive_max: int = Field(
        default=12,
        ge=1,
        le=256,
        description=field_help(
            "积压时 chat lane 最多临时扩到多少并发",
            "填正整数，默认 12；只在数据库和发送队列有余量时逐步扩容",
            "保存后立即调整上限",
        ),
    )
    lane_storage: int = Field(
        default=8,
        ge=1,
        le=64,
        description=field_help(
            "同时执行多少条频繁读写数据库的插件",
            "填正整数，默认 8；不宜超过 PG 连接池大小",
            "数据库压力大时会自动减半",
        ),
    )
    lane_remote: int = Field(
        default=4,
        ge=1,
        le=64,
        description=field_help(
            "同时执行多少条画图、AI、HTTP 等对外请求的重命令",
            "填正整数，默认 4",
            "保存后立即调整档位上限",
        ),
    )
    send_queue_enabled: bool = Field(
        default=True,
        description=field_help(
            "把发送群消息等出站动作排队，避免全员同响时瞬间打满协议端",
            "选开或关；一般保持开启",
            "关闭后发送请求直连协议端",
        ),
    )
    send_queue_workers: int = Field(
        default=2,
        ge=1,
        le=16,
        description=field_help(
            "有多少条线程从队列里取消息并发送",
            "填正整数，默认 2",
            "变更后需重启 Bot 才生效",
        ),
    )
    send_queue_max_depth: int = Field(
        default=256,
        ge=32,
        le=4096,
        description=field_help(
            "最多接纳多少条发送任务，包含排队、发送中和重试等待",
            "填正整数，默认 256；满载时消息发送等待空位，点赞等低优先级动作可能被丢弃",
            "保存后立即生效",
        ),
    )
    send_queue_min_interval_ms: int = Field(
        default=50,
        ge=0,
        le=2000,
        description=field_help(
            "同一只牛两次发送之间至少间隔多久",
            "填毫秒，默认 50；填 0 表示不限制",
            "可减轻协议端突发发送压力",
        ),
    )
    send_queue_enqueue_timeout_sec: float = Field(
        default=2.0,
        ge=0.0,
        le=30.0,
        description=field_help(
            "一条发送请求在队列外最多等多久才能入队",
            "填秒数，默认 2.0",
            "超时则放弃该次发送",
        ),
    )
    gate_queue_warn_ms: float = Field(
        default=1000.0,
        ge=100.0,
        allow_inf_nan=False,
        description=field_help(
            "gate 专用线程池排队多久后记录限频诊断",
            "填毫秒，默认 1000，最小 100",
            "仅影响日志；保存后立即生效",
        ),
    )

    @classmethod
    def from_env(cls) -> Self:
        pool_size = dispatch_env_int("PG_POOL_SIZE", default=10, minimum=1, maximum=128)
        storage_default = min(8, pool_size)
        conversation_default = cap_by_pg_pool(8, workload_fraction=0.40)
        command_default = scaled_dispatch_int(16, per_bot=2, cap=64)
        chat_default = cap_by_pg_pool(scaled_dispatch_int(32, per_bot=1, cap=48), workload_fraction=0.30)
        remote_default = scaled_dispatch_int(4, per_bot=1, cap=16)
        return cls(
            matcher_dispatch_enabled=dispatch_env_bool("PALLAS_MATCHER_DISPATCH_ENABLED", default=True),
            matcher_dispatch_overload_threshold=dispatch_env_int(
                "PALLAS_MATCHER_DISPATCH_OVERLOAD_THRESHOLD",
                default=24,
                minimum=1,
                maximum=256,
            ),
            chat_drop_on_overload=dispatch_env_bool("PALLAS_INGRESS_CHAT_DROP_ON_OVERLOAD", default=False),
            route_index_enabled=dispatch_env_bool("PALLAS_ROUTE_INDEX_ENABLED", default=True),
            route_index_strict=dispatch_env_bool("PALLAS_ROUTE_INDEX_STRICT", default=False),
            dispatch_lanes_enabled=dispatch_env_bool("PALLAS_DISPATCH_LANES_ENABLED", default=True),
            conversation_scheduler_enabled=dispatch_env_bool("PALLAS_CONVERSATION_SCHEDULER_ENABLED", default=True),
            conversation_scheduler_concurrency=dispatch_env_int(
                "PALLAS_CONVERSATION_SCHEDULER_CONCURRENCY",
                default=conversation_default,
                minimum=1,
                maximum=64,
            ),
            conversation_scheduler_startup_concurrency=dispatch_env_int(
                "PALLAS_CONVERSATION_SCHEDULER_STARTUP_CONCURRENCY",
                default=min(2, conversation_default),
                minimum=1,
                maximum=64,
            ),
            cold_start_window_sec=dispatch_env_float(
                "PALLAS_INGRESS_COLD_START_WINDOW_SEC",
                default=60.0,
                minimum=0.0,
            ),
            stale_message_sec=dispatch_env_float(
                "PALLAS_INGRESS_STALE_MESSAGE_SEC",
                default=120.0,
                minimum=0.0,
            ),
            conversation_scheduler_adaptive_max=dispatch_env_int(
                "PALLAS_CONVERSATION_SCHEDULER_ADAPTIVE_MAX",
                default=12,
                minimum=1,
                maximum=64,
            ),
            conversation_scheduler_adaptive_interval_sec=dispatch_env_float(
                "PALLAS_CONVERSATION_SCHEDULER_ADAPTIVE_INTERVAL_SEC",
                default=2.0,
                minimum=0.5,
            ),
            conversation_scheduler_max_pending=dispatch_env_int(
                "PALLAS_CONVERSATION_SCHEDULER_MAX_PENDING",
                default=512,
                minimum=32,
                maximum=8192,
            ),
            conversation_scheduler_per_key_pending=dispatch_env_int(
                "PALLAS_CONVERSATION_SCHEDULER_PER_KEY_PENDING",
                default=32,
                minimum=1,
                maximum=1024,
            ),
            passive_repeater_concurrency=dispatch_env_int(
                "PALLAS_INGRESS_PASSIVE_REPEATER_CONCURRENCY",
                default=8,
                minimum=1,
                maximum=64,
            ),
            passive_llm_concurrency=dispatch_env_int(
                "PALLAS_INGRESS_PASSIVE_LLM_CONCURRENCY",
                default=8,
                minimum=1,
                maximum=64,
            ),
            lane_acquire_timeout_sec=dispatch_env_float("PALLAS_LANE_ACQUIRE_TIMEOUT_SEC", default=1.0, minimum=0.0),
            lane_wait_overload_ms=dispatch_env_int(
                "PALLAS_LANE_WAIT_OVERLOAD_MS",
                default=250,
                minimum=50,
                maximum=5000,
            ),
            lane_busy_reply=dispatch_env_bool("PALLAS_LANE_BUSY_REPLY", default=True),
            lane_command=dispatch_env_int_any(
                ("PALLAS_LANE_COMMAND", "PALLAS_LANE_COMMAND_EXACT"),
                default=command_default,
                minimum=1,
                maximum=128,
            ),
            lane_chat=dispatch_env_int_any(
                ("PALLAS_LANE_CHAT", "PALLAS_LANE_PASSIVE_LIGHT"),
                default=chat_default,
                minimum=1,
                maximum=256,
            ),
            lane_chat_adaptive_max=dispatch_env_int(
                "PALLAS_LANE_CHAT_ADAPTIVE_MAX",
                default=12,
                minimum=1,
                maximum=256,
            ),
            lane_storage=dispatch_env_int_any(
                ("PALLAS_LANE_STORAGE", "PALLAS_LANE_PASSIVE_DB"),
                default=storage_default,
                minimum=1,
                maximum=64,
            ),
            lane_remote=dispatch_env_int_any(
                (
                    "PALLAS_LANE_REMOTE",
                    "PALLAS_LANE_PASSIVE_AI",
                    "PALLAS_LANE_PASSIVE_RENDER",
                    "PALLAS_LANE_PASSIVE_HTTP",
                ),
                default=remote_default,
                minimum=1,
                maximum=64,
            ),
            send_queue_enabled=dispatch_env_bool("PALLAS_SEND_QUEUE_ENABLED", default=True),
            send_queue_workers=dispatch_env_int("PALLAS_SEND_QUEUE_WORKERS", default=2, minimum=1, maximum=16),
            send_queue_max_depth=dispatch_env_int("PALLAS_SEND_QUEUE_MAX_DEPTH", default=256, minimum=32, maximum=4096),
            send_queue_min_interval_ms=dispatch_env_int(
                "PALLAS_SEND_QUEUE_MIN_INTERVAL_MS",
                default=50,
                minimum=0,
                maximum=2000,
            ),
            send_queue_enqueue_timeout_sec=dispatch_env_float(
                "PALLAS_SEND_QUEUE_ENQUEUE_TIMEOUT_SEC",
                default=2.0,
                minimum=0.0,
            ),
            gate_queue_warn_ms=dispatch_env_float(
                "PALLAS_GATE_QUEUE_WARN_MS",
                default=1000.0,
                minimum=100.0,
            ),
        )


def clear_ingress_dispatch_runtime_config_cache() -> None:
    global _cached, _cached_rev
    with _config_lock:
        _cached = None
        _cached_rev = None


def get_ingress_dispatch_runtime_config() -> IngressDispatchRuntimeConfig:
    global _cached, _cached_rev, _next_revision_check
    with _config_lock:
        now = monotonic()
        if _cached is not None and now < _next_revision_check:
            return _cached
        rev = repo_settings_disk_revision()
        if _cached is None or _cached_rev != rev:
            _cached = IngressDispatchRuntimeConfig.from_env()
            _cached_rev = rev
        _next_revision_check = now + 0.25
        return _cached
