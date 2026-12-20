from __future__ import annotations

from typing import TYPE_CHECKING

from pallas.core.platform.message_runtime.models import HandlingOutcome, MessageContext, SendAction
from pallas.core.shared.reply_command_rule import extract_reply_id_from_raw_message

from .chat_message import handle_llm_chat

if TYPE_CHECKING:
    from nonebot.adapters import Bot, Event


class LlmChatDirectHandler:
    handler_id = "llm_chat.message"
    modules = frozenset({"llm_chat"})
    passive = True
    fallback_on_error = False

    def accepts(self, context: MessageContext) -> bool:
        return context.is_to_me

    async def handle(self, context: MessageContext, *, bot: Bot, event: Event) -> HandlingOutcome:
        if not self.accepts(context):
            return HandlingOutcome(handled=False, fallback_to_matcher=True)
        if context.command_traffic:
            # 命令车道命中（如「重置表达」「clear」）必须交给 matcher 执行，
            # 否则 direct 处理会抢在 on_command 之前把命令当闲聊吞掉。
            return HandlingOutcome(handled=False, fallback_to_matcher=True, fallback_reason="command_traffic")
        if (
            not context.plain_text.strip()
            and not getattr(event, "reply", None)
            and not str(event.get_message()).strip()
        ):
            return HandlingOutcome(handled=False, fallback_to_matcher=True, fallback_reason="empty_direct_mention")
        # 「不可以」/「不可以发这个」禁言命令交给 NoneBot matcher（撤回 + 禁言），
        # 不要当作 LLM 闲聊吞掉，否则撤回与禁言都不会发生。
        plain = context.plain_text.strip()
        event_reply = getattr(event, "reply", None)
        raw_reply_id = extract_reply_id_from_raw_message(str(getattr(event, "raw_message", "") or ""))
        if plain == "不可以发这个" or (
            "不可以" in plain and (event_reply or (raw_reply_id is not None and raw_reply_id < 0))
        ):
            return HandlingOutcome(handled=False, fallback_to_matcher=True, fallback_reason="ban_reply_command")
        from pallas.core.perm.check import satisfies_command_permission
        from pallas.core.platform.ingress.reply_coordination import trace_decision

        if not await satisfies_command_permission(bot, event, "llm_chat.chat"):
            trace_decision(context.group_id, context.message_id, context.bot_id, "agent", "permission_denied")
            return HandlingOutcome(handled=True)
        messages: list[object] = []

        async def send_message(message: object) -> None:
            messages.append(message)

        await handle_llm_chat(bot, event, send_message=send_message)
        return HandlingOutcome(handled=True, actions=tuple(SendAction(message) for message in messages))
