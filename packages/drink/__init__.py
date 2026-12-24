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
from pallas.product.llm.knowledge.declare import knowledge_source_row
from pallas.product.llm.tools.declare import llm_command_tool_row

from . import handlers as _handlers  # noqa: F401
from . import startup as _startup  # noqa: F401

__plugin_meta__ = PluginMetadata(
    name="牛牛喝酒",
    description="让牛牛喝酒、醒酒，并影响它接下来的表现。",
    usage=join_usage(
        usage_line("牛牛喝酒 / 牛牛干杯 / 牛牛继续喝", "增加醉酒度，可能睡着"),
        usage_line("牛牛醒一醒 / 牛牛别喝了", "立即醒酒；本群在做梦时一并醒梦"),
    ),
    type="application",
    homepage=PLUGIN_HOMEPAGE,
    supported_adapters={"~onebot.v11"},
    extra={
        "help_tag": "fun",
        "version": PLUGIN_EXTRA_VERSION,
        "menu_template": PLUGIN_MENU_TEMPLATE,
        "ingress_fanout": {
            "scope": "always",
            "plaintexts": [
                "牛牛醒一醒",
                "牛牛别喝了",
            ],
        },
        "ingress_route": {"passive": True},
        "command_permissions": command_perm_list(
            command_perm_row("drink.drink", "牛牛喝酒 / 牛牛干杯 / 牛牛继续喝"),
            command_perm_row("drink.sober_up", "牛牛醒一醒 / 牛牛别喝了"),
        ),
        "command_limits": command_limit_list(
            command_limit_row("drink.drink", 3),
        ),
        "llm_tools": [
            llm_command_tool_row(
                name="drink.drink",
                command_id="drink.drink",
                description="让牛牛喝酒，增加醉酒度。用户明确要求喝酒、干杯、继续喝、来杯酒时使用。",
                parameters={"type": "object", "properties": {}},
                command_template="牛牛喝酒",
                hints=["喝酒", "干杯", "继续喝", "喝一杯", "再喝", "来杯酒", "灌酒", "醉酒"],
                visibility="deferred",
            ),
            llm_command_tool_row(
                name="drink.sober_up",
                command_id="drink.sober_up",
                description="让牛牛立即醒酒。用户明确要求醒一醒、别喝了、醒酒时使用。",
                parameters={"type": "object", "properties": {}},
                command_template="牛牛醒一醒",
                hints=["醒一醒", "别喝了", "醒酒", "清醒"],
                visibility="deferred",
            ),
        ],
        "menu_data": [
            {
                "func": "牛牛喝酒",
                "trigger_method": "on_message",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "牛牛喝酒 / 牛牛干杯 / 牛牛继续喝",
                "command_permission": "drink.drink",
                "brief_des": "增加醉酒度；影响聊天与其他玩法",
                "detail_des": (
                    "发送「牛牛喝酒」「牛牛干杯」或「牛牛继续喝」增加本牛在本群的醉酒度；可能睡着，也会影响聊天、夺舍等玩法。"
                    "若轮盘已开启，喝酒命令还可能让发命令的人加入本局。醉酒会随时间恢复。"
                ),
            },
            {
                "func": "牛牛醒一醒",
                "trigger_method": "on_message",
                "trigger_scene": SCENE_GROUP,
                "trigger_condition": "牛牛醒一醒 / 牛牛别喝了",
                "command_permission": "drink.sober_up",
                "brief_des": "立即醒酒；同时停止本群做梦",
                "detail_des": (
                    "发「牛牛醒一醒」或「牛牛别喝了」让当前群里的牛牛立刻醒酒；若它正在本群做梦，也会一起停下来。"
                ),
            },
        ],
        "knowledge_sources": [
            knowledge_source_row(
                source_id="drink.faq",
                title="牛牛喝酒说明",
                description="饮酒、醒酒与醉酒状态",
                chunks=[
                    {
                        "title": "如何让牛牛喝酒",
                        "content": (
                            "在群内发送「牛牛喝酒」「牛牛干杯」或「牛牛继续喝」"
                            "可增加醉酒度；喝得越多越容易醉，严重时可能睡着。"
                        ),
                        "keywords": "喝酒,干杯,继续喝,醉酒,醉了,怎么喝",
                    },
                    {
                        "title": "如何让牛牛醒酒",
                        "content": ("发送「牛牛醒一醒」或「牛牛别喝了」可立即让牛牛清醒；若本群正在做梦也会一并停止。"),
                        "keywords": "醒酒,醒一醒,别喝了,清醒, sober",
                    },
                    {
                        "title": "醉酒会影响什么",
                        "content": (
                            "醉酒后牛牛说话与行为会变化，自动夺舍等玩法也会更夸张；"
                            "部分扩展（如酒后聊天）可能要求先处于醉酒状态。"
                        ),
                        "keywords": "醉酒,影响,聊天,夺舍,前置,状态",
                    },
                ],
            ),
        ],
    },
)
