"""超管私聊：切换 / 卸载本地推理模型（不出现在用户帮助图）。"""

from __future__ import annotations

from nonebot import logger, on_command
from nonebot.adapters.onebot.v11 import MessageEvent, PrivateMessageEvent
from nonebot.params import CommandArg

from pallas.api.logging import format_plugin_event
from pallas.api.perm import private_message_permission_for_command
from pallas.core.shared.utils.format_exception import format_exception_for_log
from pallas.product.llm.ops_api import get_runtime_model, switch_runtime_model, unload_runtime_model

switch_model_cmd = on_command(
    "换模型",
    aliases={"牛牛换模型"},
    priority=5,
    block=True,
    permission=private_message_permission_for_command("llm_chat.switch_model"),
)

unload_model_cmd = on_command(
    "卸模型",
    aliases={"牛牛卸模型"},
    priority=5,
    block=True,
    permission=private_message_permission_for_command("llm_chat.unload_model"),
)


@switch_model_cmd.handle()
async def handle_switch_model(event: MessageEvent, args: str = CommandArg()) -> None:
    if not isinstance(event, PrivateMessageEvent):
        return
    model = str(args or "").strip()
    if not model:
        try:
            current = await get_runtime_model()
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取当前模型失败，原因 [{}]", format_exception_for_log(exc))
            await switch_model_cmd.finish("读取当前模型失败，请稍后重试或查看 Bot 日志。")
            return
        await switch_model_cmd.finish(f"当前模型：{current}\n私聊发送：换模型 <模型名>")
        return
    try:
        result = await switch_runtime_model(model, pull=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("切换模型失败，原因 [{}]", format_exception_for_log(exc))
        await switch_model_cmd.finish("切换模型失败，请确认模型名并检查本地模型服务，详情见 Bot 日志。")
        return
    resolved = str(result.get("model") or model).strip()
    logger.info(
        format_plugin_event(
            "switch_model",
            f"Bot [{event.self_id}] switched its local inference model to [{resolved}]",
        )
    )
    await switch_model_cmd.finish(f"已切换模型：{resolved}（无需重启，旧权重已卸载）")


@unload_model_cmd.handle()
async def handle_unload_model(event: MessageEvent) -> None:
    if not isinstance(event, PrivateMessageEvent):
        return
    try:
        await unload_runtime_model()
    except Exception as exc:  # noqa: BLE001
        logger.warning("卸载模型失败，原因 [{}]", format_exception_for_log(exc))
        await unload_model_cmd.finish("卸载模型失败，请稍后重试或查看 Bot 日志。")
        return
    logger.info(format_plugin_event("unload_model", f"Bot [{event.self_id}] unloaded its local inference model"))
    await unload_model_cmd.finish("已请求卸载当前本地模型；下次对话将按新配置重新加载。")
