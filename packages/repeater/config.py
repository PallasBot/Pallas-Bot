from typing import Literal

from pydantic import BaseModel, Field

from pallas.console.webui import install_hot_reload_config
from pallas.console.webui.field_help import field_help

FIELD_TO_ENV: dict[str, str] = {
    "learn_concurrency": "PALLAS_REPEATER_LEARN_CONCURRENCY",
    "learn_queue_max_size": "PALLAS_REPEATER_LEARN_QUEUE_SIZE",
    "fanout_enabled": "PALLAS_REPEATER_FANOUT_ENABLED",
    "fanout_max_bots": "PALLAS_REPEATER_FANOUT_MAX_BOTS",
}


def _ui(group: str, order: int, **extra: object) -> dict[str, object]:
    return {"ui_group": group, "ui_order": order, **extra}


class Config(BaseModel, extra="ignore"):
    answer_threshold: int = Field(
        default=3,
        description="「接话」随机阈值基数；数值越大 Bot 越少插话，越小则更爱接话。",
        json_schema_extra=_ui("接话", 10),
    )
    answer_threshold_weights: list[int] = Field(
        default=[7, 23, 70],
        description="与接话阈值配合的三段权重（JSON 数组），影响不同档位的接话倾向。",
        json_schema_extra=_ui("接话", 20),
    )
    topics_size: int = Field(
        default=16,
        description="每个群记住的上下文关键词条数上限，用于联想回复。",
        json_schema_extra=_ui("接话", 30),
    )
    topics_importance: int = Field(
        default=10000,
        description="命中上下文关键词时对接话权重的额外加成。",
        json_schema_extra=_ui("接话", 40),
    )
    image_candidate_weight: float = Field(
        default=1.2,
        ge=1.0,
        le=3.0,
        description="纯图片候选在接话选择中的额外权重；1 表示不额外提高。",
        json_schema_extra=_ui("接话", 45),
    )
    cross_group_threshold: int = Field(
        default=2,
        description="至少多少个可共享群出现相同短句后，才将其提升为跨群可复用语料。",
        json_schema_extra=_ui("接话", 50),
    )
    corpus_share_mode: Literal["global", "sharing_groups"] = Field(
        default="global",
        description=field_help(
            "接话语料跨群共享范围",
            "默认全局：所有群共享；互通模式：仅与本群所在、已启用且开启「接话语料」能力的互通组互通",
        ),
        json_schema_extra=_ui("接话", 55),
    )
    repeat_threshold: int = Field(
        default=3,
        description="群内连续相同发言达到该次数时触发复读。",
        json_schema_extra=_ui("复读", 10),
    )
    repeat_ignore_user_ids: list[int] = Field(
        default_factory=list,
        description="复读判定与学习时忽略的第三方 QQ 号列表。",
        json_schema_extra=_ui("复读", 20),
    )
    speak_threshold: int = Field(
        default=5,
        description="主动发言的随机阈值；数值越小 Bot 越常主动说话。",
        json_schema_extra=_ui("主动发言", 10),
    )
    duplicate_reply: int = Field(
        default=10,
        description="同一条已发送回复在后续多少轮内不再重复选用。",
        json_schema_extra=_ui("主动发言", 20),
    )
    split_probability: float = Field(
        default=0.5,
        description="按逗号把一条回复拆成多条发送的概率。",
        json_schema_extra=_ui("主动发言", 30),
    )
    speak_continuously_probability: float = Field(
        default=0.5,
        description="主动发言后，继续连说下一句的概率。",
        json_schema_extra=_ui("主动发言", 50),
    )
    speak_poke_probability: float = Field(
        default=0.6,
        description="主动发言时附带随机戳一戳群友的概率。",
        json_schema_extra=_ui("主动发言", 60),
    )
    speak_continuously_max_len: int = Field(
        default=2,
        description="连续主动发言最多连续几句。",
        json_schema_extra=_ui("主动发言", 70),
    )
    save_time_threshold: int = Field(
        default=3600,
        description="距上次持久化至少间隔多少秒再写盘（与条数条件为「或」关系）。",
        json_schema_extra=_ui("学习与持久化", 10),
    )
    save_count_threshold: int = Field(
        default=1000,
        description="单群聊天记录在内存中超过多少条触发持久化。",
        json_schema_extra=_ui("学习与持久化", 20),
    )
    save_reserved_size: int = Field(
        default=100,
        description="持久化后每个群在内存中保留的最近消息条数。",
        json_schema_extra=_ui("学习与持久化", 30),
    )
    learn_concurrency: int = Field(
        default=8,
        ge=1,
        le=128,
        description=field_help(
            "后台同时学多少条群消息语料",
            "机器性能好可适当加大；在「复读 → 插件配置」也可改",
        ),
        json_schema_extra=_ui("学习与持久化", 40),
    )
    learn_queue_max_size: int = Field(
        default=2048,
        ge=64,
        le=20000,
        description=field_help(
            "等待学习的消息最多排多少条",
            "队列满时只跳过学习，不影响复读和命令回复",
        ),
        json_schema_extra=_ui("学习与持久化", 50),
    )
    fanout_enabled: bool = Field(
        default=False,
        description=field_help(
            "同群有多只牛时，是否让多只牛一起接话",
            "分片或多牛部署可开；单牛单进程保持关闭",
        ),
        json_schema_extra=_ui("学习与持久化", 60),
    )
    fanout_max_bots: int = Field(
        default=0,
        ge=0,
        le=64,
        description=field_help(
            "同群接话时最多几只牛一起响应",
            "填 0 表示不限制；仅在开启「多只牛一起接话」时有效",
        ),
        json_schema_extra=_ui("学习与持久化", 70),
    )
    enable_reaction: bool = Field(
        default=True,
        description="是否启用 QQ 表情回应（Reaction）能力。",
        json_schema_extra=_ui("表情回应", 10),
    )
    enable_probability_reaction: bool = Field(
        default=True,
        description="日常消息是否按概率随机触发表情回应。",
        json_schema_extra=_ui("表情回应", 20),
    )
    reaction_probability: float = Field(
        default=0.1,
        description="日常消息触发表情回应的概率（0~1）。",
        json_schema_extra=_ui("表情回应", 30),
    )
    enable_face_reaction: bool = Field(
        default=False,
        description="收到带「QQ 小黄脸」表情的消息时是否自动回应。",
        json_schema_extra=_ui("表情回应", 40),
    )
    enable_auto_reply_on_reaction: bool = Field(
        default=True,
        description="他人对任意消息发表情回应时，Bot 是否跟着回应。",
        json_schema_extra=_ui("表情回应", 50),
    )
    reply_with_same_emoji: bool = Field(
        default=True,
        description="跟表情回应时是否优先使用与对方相同的表情。",
        json_schema_extra=_ui("表情回应", 60),
    )
    sticker_followup_rate: float = Field(
        default=0.12,
        ge=0.0,
        le=1.0,
        description="复读发送纯文本后，随机追加一张缓存表情图的概率。",
        json_schema_extra=_ui("表情回应", 70),
    )
    sticker_followup_cooldown_sec: int = Field(
        default=90,
        ge=0,
        le=86400,
        description="同一群两次复读附图之间的最短间隔；0 时只保留同图去重。",
        json_schema_extra=_ui("表情回应", 80),
    )
    sticker_followup_max_per_hour: int = Field(
        default=12,
        ge=0,
        le=1000,
        description="每个群每小时最多追加多少张复读表情图。",
        json_schema_extra=_ui("表情回应", 90),
    )


def sync_repeater_runtime_constants(cfg: Config) -> None:
    from . import emoji_reaction as emoji_mod
    from . import model as model_mod
    from . import responder as resp_mod

    for mod in (model_mod, resp_mod, emoji_mod):
        mod.plugin_config = cfg

    choice = list(range(cfg.answer_threshold - len(cfg.answer_threshold_weights) + 1, cfg.answer_threshold + 1))
    chat_attrs = {
        "ANSWER_THRESHOLD": cfg.answer_threshold,
        "ANSWER_THRESHOLD_WEIGHTS": cfg.answer_threshold_weights,
        "TOPICS_SIZE": cfg.topics_size,
        "TOPICS_IMPORTANCE": cfg.topics_importance,
        "IMAGE_CANDIDATE_WEIGHT": cfg.image_candidate_weight,
        "CROSS_GROUP_THRESHOLD": cfg.cross_group_threshold,
        "REPEAT_THRESHOLD": cfg.repeat_threshold,
        "SPEAK_THRESHOLD": cfg.speak_threshold,
        "DUPLICATE_REPLY": cfg.duplicate_reply,
        "SPLIT_PROBABILITY": cfg.split_probability,
        "SPEAK_CONTINUOUSLY_PROBABILITY": cfg.speak_continuously_probability,
        "SPEAK_POKE_PROBABILITY": cfg.speak_poke_probability,
        "SPEAK_CONTINUOUSLY_MAX_LEN": cfg.speak_continuously_max_len,
        "SAVE_TIME_THRESHOLD": cfg.save_time_threshold,
        "SAVE_COUNT_THRESHOLD": cfg.save_count_threshold,
        "SAVE_RESERVED_SIZE": cfg.save_reserved_size,
        "ANSWER_THRESHOLD_CHOICE_LIST": choice,
    }
    responder_attrs = {
        "ANSWER_THRESHOLD": cfg.answer_threshold,
        "ANSWER_THRESHOLD_WEIGHTS": cfg.answer_threshold_weights,
        "TOPICS_SIZE": cfg.topics_size,
        "TOPICS_IMPORTANCE": cfg.topics_importance,
        "IMAGE_CANDIDATE_WEIGHT": cfg.image_candidate_weight,
        "CROSS_GROUP_THRESHOLD": cfg.cross_group_threshold,
        "REPEAT_THRESHOLD": cfg.repeat_threshold,
        "DUPLICATE_REPLY": cfg.duplicate_reply,
        "SPLIT_PROBABILITY": cfg.split_probability,
        "SAVE_RESERVED_SIZE": cfg.save_reserved_size,
        "ANSWER_THRESHOLD_CHOICE_LIST": choice,
    }
    for name, value in chat_attrs.items():
        setattr(model_mod.Chat, name, value)
    for name, value in responder_attrs.items():
        setattr(resp_mod.Responder, name, value)


def on_repeater_config_reload(cfg: Config) -> None:
    sync_repeater_runtime_constants(cfg)
    from .learn_runtime_config import clear_repeater_learn_runtime_config_cache

    clear_repeater_learn_runtime_config_cache()


plugin_webui = install_hot_reload_config(
    Config,
    config_module=__name__,
    field_to_env=FIELD_TO_ENV,
    on_reload=on_repeater_config_reload,
)
get_repeater_config = plugin_webui.get
reload_repeater_config = plugin_webui.reload
clear_repeater_config_cache = plugin_webui.clear_cache
