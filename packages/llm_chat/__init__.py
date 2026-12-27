from nonebot.plugin import PluginMetadata

from pallas.api.commands import command_limit_list, command_limit_row, command_perm_list, command_perm_row
from pallas.api.metadata import (
    PLUGIN_EXTRA_VERSION,
    PLUGIN_HOMEPAGE,
    PLUGIN_MENU_TEMPLATE,
    SCENE_GROUP,
    SCENE_PRIVATE,
    join_usage,
    usage_line,
)
from pallas.product.llm.runtime_api import knowledge_source_row, llm_command_tool_row
from pallas.product.llm.sticker_followup import bind_outgoing_sticker_followup
from pallas.product.llm.sticker_habit import bind_sticker_habit_lifecycle
from pallas.product.llm.sticker_label_observability import bind_sticker_label_backfill_lifecycle
from pallas.product.llm.sticker_vision import bind_sticker_vision_delivery_dispatcher

from . import admin_commands as _admin_commands  # noqa: F401
from . import chat_message as _chat_message  # noqa: F401
from . import commands as _commands  # noqa: F401
from . import drunk_chat as _drunk_chat  # noqa: F401
from . import status_commands as _status_commands  # noqa: F401
from . import style_commands as _style_commands  # noqa: F401

bind_sticker_vision_delivery_dispatcher()
bind_outgoing_sticker_followup()
bind_sticker_label_backfill_lifecycle()
bind_sticker_habit_lifecycle()

__plugin_meta__ = PluginMetadata(
    name="智能对话",
    description="群里 @牛牛 就能连续聊天；醉酒时也可以「牛牛 + 文本」搭话，并可清空本轮记忆。",
    usage=join_usage(
        usage_line("群内 @牛牛 + 消息", "和牛牛多轮聊天"),
        usage_line("@牛牛 半小时后提醒我喝水", "在原群设置一次提醒，也可以说明早八点叫我起床"),
        usage_line("醉酒时 @牛牛 / 牛牛 + 文本", "酒后搭话"),
        usage_line("@牛牛 clear", "清空本轮聊天记忆"),
        usage_line("@牛牛 重置表达", "清空本牛在本群的表达风格记录"),
    ),
    type="application",
    homepage=PLUGIN_HOMEPAGE,
    supported_adapters={"~onebot.v11"},
    extra={
        "help_tag": "chat",
        "version": PLUGIN_EXTRA_VERSION,
        "menu_template": PLUGIN_MENU_TEMPLATE,
        "reload_policy": "metadata",
        "ingress_route": {"lane": "remote", "passive": True},
        "help_aliases": ["牛牛聊天", "智能闲聊", "随时闲聊", "酒后聊天", "醉酒聊天", "定时提醒", "AI提醒"],
        "command_permissions": command_perm_list(
            command_perm_row("llm_chat.chat", "智能对话", "everyone"),
            command_perm_row("llm_chat.clear", "清空会话", "everyone"),
            command_perm_row("llm_chat.reset_style", "重置表达风格", "group_moderator"),
            command_perm_row("llm_chat.switch_model", "换模型", "superuser"),
            command_perm_row("llm_chat.unload_model", "卸模型", "superuser"),
            command_perm_row("llm_chat.status", "LLM 状态", "superuser"),
            command_perm_row("llm_chat.sticker_test", "测试缓存/LLM 表情", "superuser"),
        ),
        "command_limits": command_limit_list(
            command_limit_row("llm_chat.chat", 3),
            command_limit_row("llm_chat.clear", 2),
            command_limit_row("llm_chat.reset_style", 10),
            command_limit_row("llm_chat.status", 5),
            command_limit_row("llm_chat.switch_model", 10),
            command_limit_row("llm_chat.unload_model", 10),
            command_limit_row("llm_chat.sticker_test", 5),
        ),
        "llm_tools": [
            llm_command_tool_row(
                name="llm_chat.clear",
                command_id="llm_chat.clear",
                description="清空当前用户与本 bot 的多轮 LLM 会话记忆。用户明确要求忘记聊过的内容时使用。",
                parameters={"type": "object", "properties": {}},
                command_template="clear",
                hints=["忘掉", "清空", "clear", "忘了吧", "清空对话", "忘记刚才"],
                visibility="deferred",
            ),
        ],
        "knowledge_sources": [
            knowledge_source_row(
                source_id="llm_chat.faq",
                title="智能对话说明",
                description="群内智能对话与酒后对话的触发方式与会话管理",
                chunks=[
                    {
                        "title": "如何开始对话",
                        "content": "在群内 @牛牛 并发送消息即可开始多轮对话；牛牛会结合本轮上下文接话。",
                        "keywords": "聊天,闲聊,怎么聊,怎么用,@牛牛,对话,智能对话",
                    },
                    {
                        "title": "酒后对话",
                        "content": (
                            "牛牛须先处于醉酒状态（可先发送「牛牛喝酒」）；"
                            "然后在群内 @牛牛 发消息，或以「牛牛 + 文本」搭话。"
                            "未醉酒时的 @ 走清醒智能对话。"
                        ),
                        "keywords": "酒后,聊天,醉酒,@牛牛,怎么聊,喝酒",
                    },
                    {
                        "title": "清空本轮记录",
                        "content": (
                            "发送 @牛牛 clear 可清空你与本群牛牛的这一轮对话记录；"
                            "也可在对话中明确要求牛牛忘记刚聊的内容。"
                            "醒酒时也会清掉本群酒后会话上下文。"
                        ),
                        "keywords": "清空,clear,忘记,重置,会话,记录,醒酒",
                    },
                    {
                        "title": "与命令工具的分工",
                        "content": (
                            "智能对话走 @牛牛 对话；清空记忆用 clear 命令或由模型调用清空工具，"
                            "不要凭空编造不存在的管理入口。"
                        ),
                        "keywords": "工具,命令,清空,帮助",
                    },
                    {
                        "title": "邀请牛牛进群",
                        "content": (
                            "普通群友想拉牛牛进群，一般先加牛牛为好友，再发出群邀请；"
                            "牛牛同不同意、什么时候同意，由牛牛账号的主人按自己的设置处理，不一定会马上通过。"
                            "这里只说明大致流程，没法确认某一次邀请有没有收到或批准；不清楚时牛牛会直说不知道。"
                        ),
                        "keywords": "邀请牛牛,拉牛牛进群,能来我们群,进我们群,加牛牛好友",
                    },
                    {
                        "title": "重置表达风格",
                        "content": (
                            "发送 @牛牛 重置表达 可清空当前这只牛在本群学到的表达风格记录，之后重新学习；"
                            "只影响当前牛与本群，不会改动其他牛或其他群的风格。"
                        ),
                        "keywords": "重置,表达,风格,清空,学习",
                    },
                ],
            ),
        ],
        "menu_data": [
            {
                "func": "智能对话",
                "group": "聊天与会话",
                "trigger_method": "on_message",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "群内 @牛牛 发消息",
                "command_trigger": False,
                "command_permission": "llm_chat.chat",
                "brief_des": "@牛牛 即可多轮聊天，接续上下文",
                "detail_des": (
                    "例如 @牛牛 聊聊天，下一条可继续 @ 它接着问；"
                    "也可以说「明早八点叫我起床」「我有哪些提醒」「取消刚才那个提醒」。"
                    "提醒按北京时间设置，限未来七天，到时在原群发送。开启的工具、聊天能力随实际配置而异。"
                ),
            },
            {
                "func": "酒后聊天",
                "group": "聊天与会话",
                "trigger_method": "on_message",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "醉酒时 @牛牛 / 牛牛 + 文本",
                "command_trigger": False,
                "command_permission": "llm_chat.chat",
                "brief_des": "醉酒后可 @牛牛 或直接叫它聊天",
                "detail_des": (
                    "要先让牛牛喝酒（例如「牛牛喝酒」）；"
                    "醉酒后可 @ 它，或直接「牛牛 + 文本」搭话。"
                    "醒酒后这轮酒后记忆会清掉。"
                ),
            },
            {
                "func": "清空和牛牛的记录",
                "group": "聊天与会话",
                "trigger_method": "on_cmd",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "@牛牛 clear",
                "command_permission": "llm_chat.clear",
                "brief_des": "清空本人和本群这只牛牛的本轮会话",
                "detail_des": (
                    "@牛牛 clear 清空当前用户与本群这只牛牛的本轮对话；"
                    "不会重置群表达风格，也可明确要求它忘记刚聊的内容。"
                ),
            },
            {
                "func": "重置表达风格",
                "group": "聊天与会话",
                "trigger_method": "on_cmd",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "@牛牛 重置表达",
                "command_permission": "llm_chat.reset_style",
                "brief_des": "清空本牛在本群的表达风格记录。",
                "detail_des": (
                    "只影响当前这只牛、当前这个群：清掉从群消息里学到的表达风格锚点与例句，"
                    "之后会重新学习；同群其他牛与本牛在其他群的风格不受影响。"
                ),
            },
            {
                "func": "LLM 状态",
                "group": "管理与测试",
                "trigger_method": "on_cmd",
                "trigger_scene": SCENE_PRIVATE,
                "trigger_condition": "LLM状态 / llm状态",
                "help_audience": "superuser",
                "command_permission": "llm_chat.status",
                "brief_des": "查看模型、计量与聊天服务状态",
                "detail_des": "私聊发「LLM状态」查看模型连通性、任务、Token 计量与开关；不可达时可能仅显示部分数据。",
            },
            {
                "func": "测试缓存表情",
                "group": "管理与测试",
                "trigger_method": "on_cmd",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "牛牛测试缓存表情",
                "help_audience": "superuser",
                "command_permission": "llm_chat.sticker_test",
                "brief_des": "发送一张缓存表情图验证链路。",
                "detail_des": "发送「牛牛测试缓存表情」验证缓存表情发送；无可用图片时不会发送。",
            },
            {
                "func": "测试 LLM 表情",
                "group": "管理与测试",
                "trigger_method": "on_cmd",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "牛牛测试LLM表情 + 待匹配文本",
                "help_audience": "superuser",
                "command_permission": "llm_chat.sticker_test",
                "brief_des": "验证 VLM 选择与表情派发。",
                "detail_des": (
                    "例如「牛牛测试LLM表情 太好笑了」，按文本从缓存图中召回并选择表情；没有足够的缓存候选时需稍后再试。"
                ),
            },
            {
                "func": "换模型",
                "group": "管理与测试",
                "trigger_method": "on_cmd",
                "trigger_scene": SCENE_PRIVATE,
                "trigger_condition": "换模型 / 牛牛换模型 [模型名]",
                "help_audience": "superuser",
                "command_permission": "llm_chat.switch_model",
                "brief_des": "查看或切换本地对话模型，无需重启",
                "detail_des": (
                    "私聊发送「换模型」查看当前模型；"
                    "发送「换模型 <模型名>」切换本地模型，无需重启，旧权重自动卸载；模型服务不可用时请检查日志。"
                ),
            },
            {
                "func": "卸模型",
                "group": "管理与测试",
                "trigger_method": "on_cmd",
                "trigger_scene": SCENE_PRIVATE,
                "trigger_condition": "卸模型 / 牛牛卸模型",
                "help_audience": "superuser",
                "command_permission": "llm_chat.unload_model",
                "brief_des": "卸载当前本地模型。",
                "detail_des": "释放当前本地模型权重；下次对话按新配置重新加载。",
            },
        ],
    },
)
