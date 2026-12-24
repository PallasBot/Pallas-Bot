from nonebot.plugin import PluginMetadata

from pallas.api.commands import command_limit_list, command_limit_row, command_perm_list, command_perm_row
from pallas.api.metadata import (
    PLUGIN_EXTRA_VERSION,
    PLUGIN_HOMEPAGE,
    PLUGIN_MENU_TEMPLATE,
    SCENE_GROUP,
    join_usage,
    usage_line,
)
from pallas.api.platform import group_admin_owner_ingress_route
from pallas.product.llm.knowledge.declare import knowledge_source_row
from pallas.product.llm.tools.declare import llm_command_tool_row

from . import commands as _commands  # noqa: F401
from . import direct as _direct  # noqa: F401
from .game import parse_roulette_start_command

__plugin_meta__ = PluginMetadata(
    name="牛牛轮盘",
    description="在群里玩踢人或禁言轮盘，也能救人和补一枪。",
    usage=join_usage(
        usage_line("牛牛轮盘 / 牛牛轮盘踢人 / 牛牛轮盘禁言", "开局（沿用本群模式，初始禁言）"),
        usage_line("牛牛开枪", "参与并开枪；喝酒、干杯也可加入"),
        usage_line("牛牛救一下 [@用户]", "解除禁言，有概率炸膛"),
        usage_line("牛牛补一枪 [@用户]", "追加禁言，有概率炸膛"),
    ),
    type="application",
    homepage=PLUGIN_HOMEPAGE,
    supported_adapters={"~onebot.v11"},
    extra={
        "help_tag": "fun",
        "version": PLUGIN_EXTRA_VERSION,
        "menu_template": PLUGIN_MENU_TEMPLATE,
        "reload_policy": "metadata",
        "ingress_route": group_admin_owner_ingress_route(passive=True),
        "exact_plaintexts": [
            "牛牛轮盘",
            "牛牛轮盘踢人",
            "牛牛轮盘禁言",
            "牛牛踢人轮盘",
            "牛牛禁言轮盘",
            "牛牛开枪",
        ],
        "command_prefixes": ["牛牛救一下", "牛牛补一枪"],
        "command_permissions": command_perm_list(
            command_perm_row("roulette.start", "牛牛轮盘"),
            command_perm_row("roulette.shot", "牛牛开枪"),
            command_perm_row("roulette.rescue", "牛牛救一下"),
            command_perm_row("roulette.punish", "牛牛补一枪"),
            command_perm_row("roulette.mode_switch", "牛牛轮盘切换模式", "staff"),
        ),
        "command_limits": command_limit_list(
            command_limit_row("roulette.start", 5),
            command_limit_row("roulette.shot", 2),
            command_limit_row("roulette.rescue", 5),
            command_limit_row("roulette.punish", 5),
            command_limit_row("roulette.mode_switch", 5),
        ),
        "llm_tools": [
            llm_command_tool_row(
                name="roulette.start",
                command_id="roulette.start",
                description="按本群当前模式开始一局牛牛轮盘（初始禁言）。用户明确要求玩轮盘、开始轮盘时使用。",
                parameters={"type": "object", "properties": {}},
                command_template="牛牛轮盘",
                hints=["轮盘", "玩轮盘", "开始轮盘", "来一局轮盘"],
                visibility="deferred",
            ),
            llm_command_tool_row(
                name="roulette.shot",
                command_id="roulette.shot",
                description="在已开始的轮盘局里开枪参与。用户说开枪、参与轮盘时使用。",
                parameters={"type": "object", "properties": {}},
                command_template="牛牛开枪",
                hints=["开枪", "参与轮盘"],
                visibility="deferred",
            ),
            llm_command_tool_row(
                name="roulette.rescue",
                command_id="roulette.rescue",
                description="尝试解救被禁言的人（不指定对象时帮大家解禁）。用户说救一下、解禁时使用。",
                parameters={"type": "object", "properties": {}},
                command_template="牛牛救一下",
                hints=["救一下", "解禁", "救人"],
                visibility="deferred",
            ),
            llm_command_tool_row(
                name="roulette.punish",
                command_id="roulette.punish",
                description="对已中招者追加惩罚。用户说补一枪、再罚一次时使用。",
                parameters={"type": "object", "properties": {}},
                command_template="牛牛补一枪",
                hints=["补一枪", "再罚一次"],
                visibility="deferred",
            ),
        ],
        "menu_data": [
            {
                "func": "牛牛轮盘",
                "group": "开局与模式",
                "trigger_method": "on_message",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "牛牛轮盘",
                "command_permission": "roulette.start",
                "brief_des": "开局；中弹可能被实际踢人或禁言",
                "detail_des": (
                    "发送「牛牛轮盘」按本群当前模式开局；处理消息的牛牛须为群管理员或群主。"
                    "中弹者可能实际被踢出或禁言，群主不会受罚，牛牛不是群主时也无法惩罚群管理员。"
                ),
            },
            {
                "func": "切换轮盘模式",
                "group": "开局与模式",
                "trigger_method": "on_message",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "牛牛轮盘踢人 / 牛牛轮盘禁言 / 牛牛踢人轮盘 / 牛牛禁言轮盘",
                "command_permission": "roulette.mode_switch",
                "brief_des": "按踢人或禁言模式开局，并保留设置",
                "detail_des": (
                    "用「牛牛轮盘踢人」或「牛牛轮盘禁言」在可开局时指定模式；此设置保留给下次开局，初始为禁言。"
                ),
            },
            {
                "func": "参与轮盘",
                "group": "对局操作",
                "trigger_method": "on_message",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "牛牛开枪",
                "command_permission": "roulette.shot",
                "brief_des": "开枪参与；喝酒、干杯也能入局",
                "detail_des": (
                    "轮盘开启后发「牛牛开枪」参与并开枪；发「牛牛喝酒」「牛牛干杯」「牛牛继续喝」也可加入，"
                    "但不会因此开枪。牛牛醉酒时，中弹可能波及多名参与者。"
                ),
            },
            {
                "func": "牛牛救一下",
                "group": "对局操作",
                "trigger_method": "on_message",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "牛牛救一下 [@用户]",
                "command_permission": "roulette.rescue",
                "brief_des": "救人解禁；可 @ 指定，多人也可",
                "detail_des": (
                    "「牛牛救一下」尝试解除本局记录的禁言；如「牛牛救一下 @群友」可指定一个或多个可操作用户。"
                    "救人可能失败或使请求者反受当前模式的惩罚。"
                ),
            },
            {
                "func": "牛牛补一枪",
                "group": "对局操作",
                "trigger_method": "on_message",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "牛牛补一枪 [@用户]",
                "command_permission": "roulette.punish",
                "brief_des": "对本局已禁言玩家追加惩罚",
                "detail_des": (
                    "不带 @ 时对本局记录的被禁言成员追加惩罚；如「牛牛补一枪 @群友」指定一个或多个本局已禁言成员。"
                    "补枪可能失败或使请求者反受惩罚。"
                ),
            },
        ],
        "knowledge_sources": [
            knowledge_source_row(
                source_id="roulette.faq",
                title="牛牛轮盘说明",
                description="群内踢人/禁言轮盘玩法",
                chunks=[
                    {
                        "title": "如何开始轮盘",
                        "content": (
                            "发送「牛牛轮盘」按本群当前模式开局（初始禁言）；也可用「牛牛轮盘踢人」或「牛牛轮盘禁言」指定模式。"
                            "需要牛牛是本群管理员或群主才能开局。"
                        ),
                        "keywords": "轮盘,怎么玩,开始,踢人,禁言,牛牛轮盘",
                    },
                    {
                        "title": "如何参与轮盘",
                        "content": (
                            "轮盘开始后，发送「牛牛开枪」参与并开枪，中弹按当前模式受罚；"
                            "「牛牛喝酒」「牛牛干杯」「牛牛继续喝」也能加入但不触发开枪。醉酒时可能波及多名参与者。"
                        ),
                        "keywords": "开枪,参与,怎么加入,中弹",
                    },
                    {
                        "title": "救人与补枪",
                        "content": (
                            "「牛牛救一下 [@用户]」可尝试解除禁言，不带 @ 时处理本局记录的禁言；"
                            "「牛牛补一枪 [@用户]」对已中招者追加惩罚；两者均有翻车概率。"
                        ),
                        "keywords": "救一下,补一枪,解禁,追加,翻车",
                    },
                    {
                        "title": "与命令工具的分工",
                        "content": (
                            "闲聊中若用户要玩轮盘，可调用 roulette.start / roulette.shot 等工具；"
                            "效果与对应群命令一致，不要编造其它入口。"
                        ),
                        "keywords": "工具,命令,轮盘,开枪",
                    },
                ],
            ),
        ],
    },
)

__all__ = ["parse_roulette_start_command"]
