"""超管私聊：查看 LLM 运行状态（不出现在用户帮助图）。"""

from __future__ import annotations

from nonebot import logger, on_command
from nonebot.adapters.onebot.v11 import GroupMessageEvent, MessageEvent, PrivateMessageEvent

from pallas.api.logging import format_plugin_event
from pallas.api.perm import group_message_permission_for_command, private_message_permission_for_command
from pallas.core.shared.utils.format_exception import format_exception_for_log
from pallas.product.llm.config import get_llm_config
from pallas.product.llm.delivery import send_cached_sticker_image
from pallas.product.llm.runtime_api import build_llm_status_text

status_cmd = on_command(
    "llm状态",
    aliases={"llm status", "LLM状态"},
    priority=5,
    block=True,
    permission=private_message_permission_for_command("llm_chat.status"),
)

sticker_test_cmd = on_command(
    "牛牛测试缓存表情",
    priority=5,
    block=True,
    permission=group_message_permission_for_command("llm_chat.sticker_test"),
)

llm_sticker_test_cmd = on_command(
    "牛牛测试LLM表情",
    priority=5,
    block=False,
    permission=group_message_permission_for_command("llm_chat.sticker_test"),
)


@status_cmd.handle()
async def handle_llm_status(event: MessageEvent) -> None:
    if not isinstance(event, PrivateMessageEvent):
        return
    try:
        text = await build_llm_status_text()
    except Exception as exc:  # noqa: BLE001
        logger.warning("LLM 状态读取失败，原因 [{}]", format_exception_for_log(exc))
        await status_cmd.finish("读取 LLM 状态失败，请稍后重试或查看 Bot 日志。")
        return
    logger.info(format_plugin_event("show_status", f"Bot [{event.self_id}] showed its LLM runtime status"))
    await status_cmd.finish(text)


async def run_sticker_test(bot, event: GroupMessageEvent) -> str | None:
    sent = await send_cached_sticker_image(bot, int(event.group_id))
    return None if sent else "没有可发送的缓存表情图。"


async def run_llm_sticker_test(bot, event: GroupMessageEvent) -> str | None:
    text = str(event.get_plaintext() or "").removeprefix("牛牛测试LLM表情").strip()
    if not text:
        return "请在命令后附上待匹配文本，例如「牛牛测试LLM表情 太好笑了」。"
    from pallas.core.shared.utils.media_cache import get_recent_images
    from pallas.product.llm.sticker_vision import enqueue_sticker_vision_job

    candidates = await get_recent_images(4)
    if len(candidates) < 3:
        return "没有足够的缓存表情图供选择，请稍后再试。"
    fallback = candidates[0][0]
    await enqueue_sticker_vision_job(
        candidates,
        user_text=text,
        timeout_sec=get_llm_config().llm_sticker_vision_timeout_sec,
        idempotency_key=f"sticker_vision.test:{int(bot.self_id)}:{int(event.group_id)}:{int(event.message_id)}",
        bot_id=int(bot.self_id),
        group_id=int(event.group_id),
        fallback_cq_code=fallback,
    )
    return None


@sticker_test_cmd.handle()
async def handle_sticker_test(bot, event: MessageEvent) -> None:
    if not isinstance(event, GroupMessageEvent):
        return
    response = await run_sticker_test(bot, event)
    if response:
        await sticker_test_cmd.finish(response)
        return
    logger.info(
        format_plugin_event(
            "test_cached_sticker",
            f"Bot [{event.self_id}] sent a cached sticker test in group [{event.group_id}]",
        )
    )


@llm_sticker_test_cmd.handle()
async def handle_llm_sticker_test(bot, event: MessageEvent) -> None:
    if not isinstance(event, GroupMessageEvent):
        return
    response = await run_llm_sticker_test(bot, event)
    if response:
        await llm_sticker_test_cmd.finish(response)
        return
    logger.info(
        format_plugin_event(
            "test_llm_sticker",
            f"Bot [{event.self_id}] queued an LLM sticker test in group [{event.group_id}]",
        )
    )
