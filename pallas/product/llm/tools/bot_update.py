"""超管更新工具：只读查询与私聊确认请求分离。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pallas.core.foundation.bot_version import get_pallas_bot_version_for_reporting
from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.registry import LlmToolSpec, register_tool
from pallas.product.llm.tools.social import _bot_for, runtime_superuser_ids

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext

COMMANDS = {
    "bot": ("牛牛本体", "更新牛牛"),
    "webui": ("控制台", "牛牛更新 控制台"),
    "all": ("牛牛本体和控制台（不含插件）", "牛牛更新 本体和控制台"),
}
_READ_ONLY = frozenset({ToolCapability.READ_ONLY.value, ToolCapability.EXTERNAL_NETWORK.value})
_UPDATE = frozenset({
    ToolCapability.SIDE_EFFECTING.value,
    ToolCapability.EXTERNAL_NETWORK.value,
    ToolCapability.PROACTIVE_SEND.value,
})


def register_bot_update_tool() -> None:
    register_tool(
        LlmToolSpec(
            name="bot.info",
            description="超管查询当前牛牛版本(version)，或检查本体与插件是否有可用更新(check)。",
            parameters={
                "type": "object",
                "properties": {"action": {"type": "string", "enum": ["version", "check"]}},
                "required": ["action"],
                "additionalProperties": False,
            },
            domains=frozenset({"chat"}),
            handler=handle_bot_info,
            capabilities=_READ_ONLY,
            read_only=True,
            visibility="deferred",
            hints=frozenset({"什么版本", "当前版本", "牛牛版本", "检查更新", "有更新吗", "查看更新"}),
        )
    )
    register_tool(
        LlmToolSpec(
            name="bot.update",
            description=(
                "超管请求更新牛牛本体(bot)、控制台(webui)或两者(all)时，给本人私聊发送确认命令提示；"
                "确认前不得声称已更新，不包含插件更新。"
            ),
            parameters={
                "type": "object",
                "properties": {"action": {"type": "string", "enum": list(COMMANDS)}},
                "required": ["action"],
                "additionalProperties": False,
            },
            domains=frozenset({"chat"}),
            handler=handle_bot_update,
            capabilities=_UPDATE,
            visibility="deferred",
            hints=frozenset({"更新牛牛", "升级牛牛", "更新自己", "更新控制台", "更新webui", "更新bot", "升级版本"}),
        )
    )


def _require_superuser(context: ToolInvokeContext | None) -> bool:
    return bool(context and context.user_id in runtime_superuser_ids())


async def handle_bot_info(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    if not _require_superuser(context):
        return {"ok": False, "error": "superuser_required"}
    action = arguments.get("action")
    if action == "version":
        return {"ok": True, "result": {"version": get_pallas_bot_version_for_reporting()}}
    if action == "check":
        from packages.pb_core.update import format_bot_check

        return {"ok": True, "result": {"message": await format_bot_check()}}
    return {"ok": False, "error": "invalid_action"}


async def handle_bot_update(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    if not _require_superuser(context):
        return {"ok": False, "error": "superuser_required"}
    action = arguments.get("action")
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
    return {
        "ok": True,
        "result": {
            "delivered": True,
            "confirmation_required": True,
            "message": "已私聊发送确认命令，尚未执行更新。",
        },
    }
