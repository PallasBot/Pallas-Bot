from pydantic import BaseModel, Field

from pallas.console.webui import install_hot_reload_config, plugin_config_proxy
from pallas.console.webui.field_help import field_help


class Config(BaseModel, extra="ignore"):
    request_handler_digest_enabled: bool = Field(
        default=True,
        description=field_help("推送自动审批日报", "有自动审批记录时私聊本账号号主，未配置号主时发给超级用户"),
    )
    request_handler_digest_time: str = Field(
        default="23:00",
        pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$",
        description=field_help("设置日报推送时间", "服务器本地时间，格式 HH:MM", "推送后的审批结果计入次日日报"),
    )
    request_handler_friend_daily_limit: int = Field(
        default=5,
        ge=0,
        description=field_help(
            "每个账号每天自动同意的好友申请上限",
            "非负整数，0 表示仅人工审批",
            "超额排队至次日，每次随机等待 2～10 分钟",
        ),
    )
    request_handler_group_daily_limit: int = Field(
        default=3,
        ge=0,
        description=field_help(
            "每个账号每天自动同意的入群邀请上限（不含号主邀请）",
            "非负整数，0 表示仅人工审批",
            "号主邀请始终自动通过且不占名额；按服务器本地日期重置，超额排队至次日",
        ),
    )
    request_handler_notify_superusers: bool = Field(
        default=True,
        description="除号主外，是否额外通知不在号主列表中的 SUPERUSER（号主始终通知；默认开启）。",
    )
    request_handler_poll_doubt_friends: bool = Field(
        default=True,
        description="是否定时检查「可能被风控拦截」的好友申请，并私聊提醒管理员（约每 4 小时一轮）。",
    )


plugin_webui = install_hot_reload_config(Config, config_module=__name__)
get_request_handler_config = plugin_webui.get
plugin_config = plugin_config_proxy(get_request_handler_config)
