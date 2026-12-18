"""超管更新请求：模型只能查询或发送私聊确认提示。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pallas.core.foundation.bot_version import get_pallas_bot_version_for_reporting
from pallas.product.llm.tools.registry import LlmToolSpec, register_tool
from pallas.product.llm.tools.social import _bot_for, runtime_superuser_ids

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext

COMMANDS = {
    "bot": ("牛牛本体", "更新牛牛"),
    "webui": ("控制台", "牛牛更新 控制台"),
    "all": ("牛牛本体和控制台（不含插件）", "牛牛更新 本体和控制台"),
}


def register_bot_update_tool() -> None:
    register_tool(
        LlmToolSpec(
            name="bot.update",
            description=(
                "超管查询牛牛版本(version)、检查更新(check)，或请求更新本体(bot)、控制台(webui)、"
                "两者(all)。只有本人明确要求更新时才发送私聊确认提示；确认前不得声称已更新。"
            ),
            parameters={
                "type": "object",
                "properties": {"action": {"type": "string", "enum": ["version", "check", *COMMANDS]}},
                "required": ["action"],
                "additionalProperties": False,
            },
            domains=frozenset({"chat"}),
            handler=handle_bot_update,
            capabilities=frozenset({"side_effecting", "external_network", "proactive_send"}),
            visibility="deferred",
            hints=frozenset({"更新", "什么版本", "当前版本", "牛牛版本", "升级牛牛"}),
        )
    )


async def handle_bot_update(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    if not context or context.user_id not in runtime_superuser_ids():
        return {"ok": False, "error": "superuser_required"}
    action = arguments.get("action")
    if action == "version":
        return {"ok": True, "version": get_pallas_bot_version_for_reporting()}
    if action == "check":
        from packages.pb_core.update import format_bot_check

        return {"ok": True, "message": await format_bot_check()}
    if not isinstance(action, str) or action not in COMMANDS:
        return {"ok": False, "error": "invalid_action"}
    target, command = COMMANDS[action]
    bot = await _bot_for(context.bot_id)
    if bot is None:
        return {"ok": False, "error": "bot_unavailable"}
    note = "" if action == "webui" else "本体更新后会尝试重启。"
    await bot.send_private_msg(
        user_id=context.user_id,
        message=f"要更新{target}吗？{note}请在这里回复「{command}」确认；忽略即可取消。",
    )
    return {"ok": True, "confirmation_required": True, "message": "已私聊发送确认命令，尚未执行更新。"}
