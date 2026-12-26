from typing import Literal

from pydantic import BaseModel, Field, field_validator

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


GROUP_SWITCHES = {
    "repeater_answer_enabled",
    "repeater_repeat_enabled",
    "repeater_learn_enabled",
    "repeater_speak_enabled",
}
GROUP_FREQUENCY = {"answer_threshold", "answer_threshold_weights"}


class Config(BaseModel, extra="ignore"):
    repeater_group_overrides: dict[str, dict[str, bool | int | list[int]]] = Field(
        default_factory=dict,
        description=field_help(
            "为同一群的所有 Bot 单独设置复读行为", "未单独设置的项目随全局变化；群内已有的禁用和权限限制仍生效"
        ),
        json_schema_extra=_ui("按群设置", 1, ui_widget="repeater_groups"),
    )

    @field_validator("repeater_group_overrides", mode="before")
    @classmethod
    def validate_groups(cls, groups):
        from pallas.console.webui.repeater_settings import validate_repeater_changes

        if not isinstance(groups, dict):
            raise ValueError("按群设置须为群号到配置的映射")
        for gid, patch in groups.items():
            if (
                not isinstance(gid, str)
                or not gid.isascii()
                or not gid.isdigit()
                or gid.startswith("0")
                or len(gid) > 20
            ):
                raise ValueError("群号须为正整数")
            if not isinstance(patch, dict) or not patch.keys() <= GROUP_SWITCHES | GROUP_FREQUENCY | {
                "speak_threshold",
                "repeat_threshold",
            }:
                raise ValueError("群配置包含不支持的项目")
            if patch.keys() & GROUP_FREQUENCY and not GROUP_FREQUENCY <= patch.keys():
                raise ValueError("群接话门槛和权重须一起设置")
            for key, value in patch.items():
                if key == "answer_threshold_weights":
                    if not isinstance(value, list) or any(type(v) is not int for v in value):
                        raise ValueError("群接话权重须为整数列表")
                elif type(value) is not (bool if key in GROUP_SWITCHES else int):
                    raise ValueError("群配置值类型错误")
            validate_repeater_changes(patch, set(patch))
        return groups

    def for_group(self, group_id: int) -> "Config":
        patch = self.repeater_group_overrides.get(str(group_id))
        return self.model_copy(update=patch) if patch else self

    repeater_answer_enabled: bool = Field(
        default=True,
        description=field_help("按语料接话", "关闭后仍可连续复读和主动发言"),
        json_schema_extra=_ui("接话", 1),
    )
    repeater_repeat_enabled: bool = Field(
        default=True,
        description=field_help("跟随群友连续发送的相同消息", "关闭不影响语料学习"),
        json_schema_extra=_ui("复读", 1),
    )
    repeater_speak_enabled: bool = Field(
        default=True,
        description=field_help("定时从本群近期消息中选一句主动发言", "关闭也会停止主动戳人"),
        json_schema_extra=_ui("主动发言", 1),
    )
    repeater_learn_enabled: bool = Field(
        default=True,
        description=field_help("从新消息学习接话配对", "关闭后仍记录消息、处理已入队任务并可使用已有语料"),
        json_schema_extra=_ui("学习与共享", 1),
    )
    answer_threshold: int = Field(
        default=3,
        description="调低后更容易使用出现次数较少的回复；实际接话还取决于语料和群聊状态",
        json_schema_extra=_ui("接话", 10),
    )
    answer_threshold_weights: list[int] = Field(
        default=[7, 23, 70],
        description="从低到高填写各档权重，最高档为接话门槛；例如门槛 3、权重 [7,23,70] 对应 1、2、3 档",
        json_schema_extra=_ui("接话", 20),
    )
    topics_size: int = Field(
        default=16,
        description="每个群最多保留多少个上下文关键词，用于联想回复",
        json_schema_extra=_ui("接话", 30),
    )
    topics_importance: int = Field(
        default=10000,
        description="命中上下文关键词时，额外增加的接话权重",
        json_schema_extra=_ui("接话", 40),
    )
    image_candidate_weight: float = Field(
        default=1.2,
        ge=1.0,
        le=3.0,
        description="调高后更容易选中纯图片回复；设为 1 不额外加权",
        json_schema_extra=_ui("接话", 45),
    )
    cross_group_threshold: int = Field(
        default=2,
        description="通常需在这些群中出现过才可跨群使用；直接对牛牛说话时只需 1 个群，仍受共享范围限制",
        json_schema_extra=_ui("学习与共享", 20),
    )
    corpus_share_mode: Literal["global", "sharing_groups", "group_only"] = Field(
        default="global",
        description=field_help(
            "所有群共享时，一个群学到的回复可能出现在另一个群",
            "仅本群只查本机本群回复；互通组仅限已启用「接话语料」的组；社区上传由基础配置单独控制",
        ),
        json_schema_extra=_ui("学习与共享", 10),
    )
    repeat_threshold: int = Field(
        default=3,
        description="设为 3 时，群友连续发送 3 次相同消息后，牛牛会尝试跟着复读",
        json_schema_extra=_ui("复读", 10),
    )
    repeat_ignore_user_ids: list[int] = Field(
        default_factory=list,
        description="这些 QQ 号的消息不参与复读判定和学习",
        json_schema_extra=_ui("学习与共享", 30),
    )
    speak_threshold: int = Field(
        default=5,
        description="数值越大，牛牛通常会等待更久再主动发言；实际等待时间随群聊节奏变化",
        json_schema_extra=_ui("主动发言", 10),
    )
    duplicate_reply: int = Field(
        default=10,
        description="发出回复后，接下来多少轮内不再选用同一条回复",
        json_schema_extra=_ui("回复方式", 10),
    )
    split_probability: float = Field(
        default=0.5,
        description="按逗号拆分回复、分多条发送的概率；例如 0.5 表示 50%",
        json_schema_extra=_ui("回复方式", 20),
    )
    speak_continuously_probability: float = Field(
        default=0.5,
        description="主动发言后继续说下一句的概率",
        json_schema_extra=_ui("主动发言", 50),
    )
    speak_poke_probability: float = Field(
        default=0.6,
        description="主动发言时随机戳一戳群友的概率",
        json_schema_extra=_ui("主动发言", 60),
    )
    speak_continuously_max_len: int = Field(
        default=2,
        description="每次主动发言最多连说几句",
        json_schema_extra=_ui("主动发言", 70),
    )
    save_time_threshold: int = Field(
        default=3600,
        description="距上次保存超过多少秒后再次保存；时间或消息条数任一超限即触发",
        json_schema_extra=_ui("学习与持久化", 10),
    )
    save_count_threshold: int = Field(
        default=1000,
        description="单个群在内存中的消息超过多少条后保存，无需等到保存间隔结束",
        json_schema_extra=_ui("学习与持久化", 20),
    )
    save_reserved_size: int = Field(
        default=100,
        description="保存后，每个群在内存中保留最近多少条消息",
        json_schema_extra=_ui("学习与持久化", 30),
    )
    learn_concurrency: int = Field(
        default=8,
        ge=1,
        le=128,
        description=field_help(
            "后台同时学习的群消息条数",
            "调高会增加资源占用，按机器负载调整",
        ),
        json_schema_extra=_ui("学习与持久化", 40),
    )
    learn_queue_max_size: int = Field(
        default=2048,
        ge=64,
        le=20000,
        description=field_help(
            "最多允许多少条消息排队等待学习",
            "队列满时只跳过学习，不影响复读和命令回复",
        ),
        json_schema_extra=_ui("学习与持久化", 50),
    )
    fanout_enabled: bool = Field(
        default=False,
        description=field_help(
            "允许同群的多个 Bot 一起接话",
            "只运行一个 Bot 时保持关闭",
        ),
        json_schema_extra=_ui("多账号接话", 10),
    )
    fanout_max_bots: int = Field(
        default=0,
        ge=0,
        le=64,
        description=field_help(
            "同群最多同时接话的 Bot 数量",
            "仅在允许多个 Bot 一起接话时生效；0 表示不限数量",
        ),
        json_schema_extra=_ui("多账号接话", 20),
    )
    diagnostic_message_preview: bool = Field(
        default=False,
        description=field_help(
            "在复读详情显示消息正文",
            "默认关闭；仅保留通过审查的触发消息和实际发送的回复，最多在内存保留 2 分钟，不写入诊断日志或数据库",
        ),
        json_schema_extra=_ui("诊断", 10),
    )
    diagnostic_message_archive: bool = Field(
        default=False,
        description=field_help(
            "本地诊断归档（24 小时）",
            "仅本机保留新诊断与通过审查的正文；最多 5 万条或 128 MiB 内容；关闭即清除归档",
        ),
        json_schema_extra=_ui("诊断", 20),
    )
    enable_reaction: bool = Field(
        default=True,
        description="控制随机回应和 QQ 小黄脸回应；跟随群友回应、追加表情包分别设置",
        json_schema_extra=_ui("表情回应", 10),
    )
    enable_probability_reaction: bool = Field(
        default=True,
        description="按下方概率随机回应日常消息",
        json_schema_extra=_ui("表情回应", 20),
    )
    reaction_probability: float = Field(
        default=0.1,
        description="取值 0～1；例如 0.1 表示每条日常消息有 10% 的概率触发回应",
        json_schema_extra=_ui("表情回应", 30),
    )
    enable_face_reaction: bool = Field(
        default=False,
        description="自动回应带有「QQ 小黄脸」的消息",
        json_schema_extra=_ui("表情回应", 40),
    )
    enable_auto_reply_on_reaction: bool = Field(
        default=True,
        description="其他人给消息添加表情回应时，Bot 也跟着回应",
        json_schema_extra=_ui("表情回应", 50),
    )
    reply_with_same_emoji: bool = Field(
        default=True,
        description="跟随回应时优先使用与对方相同的表情",
        json_schema_extra=_ui("表情回应", 60),
    )
    sticker_followup_rate: float = Field(
        default=0.12,
        ge=0.0,
        le=1.0,
        description="文字回复后再发一张表情包的概率；设为 0 即关闭，不影响 QQ 表情回应",
        json_schema_extra=_ui("追加表情包", 10),
    )
    sticker_followup_cooldown_sec: int = Field(
        default=90,
        ge=0,
        le=86400,
        description="同一群两次附图的最短间隔（秒）；设为 0 仍会过滤重复图片",
        json_schema_extra=_ui("追加表情包", 20),
    )
    sticker_followup_max_per_hour: int = Field(
        default=12,
        ge=0,
        le=1000,
        description="每个群每小时最多追加多少张表情图",
        json_schema_extra=_ui("追加表情包", 30),
    )


def sync_repeater_runtime_constants(cfg: Config) -> None:
    from pallas.core.foundation.repeater_archive import configure_archive
    from pallas.core.platform.ingress.repeater_timeline import configure_message_preview

    from . import emoji_reaction as emoji_mod
    from . import model as model_mod
    from . import responder as resp_mod

    configure_archive(cfg.diagnostic_message_archive)
    configure_message_preview(cfg.diagnostic_message_preview or cfg.diagnostic_message_archive)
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
    from .bundle_cache import clear_repeater_bundle_cache
    from .learn_runtime_config import clear_repeater_learn_runtime_config_cache

    clear_repeater_bundle_cache()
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
