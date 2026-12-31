"""LLM 上下文字符预算：按 system + messages 总量裁剪历史。"""

from __future__ import annotations

from .models import ChatCompletionMessage


def estimate_prompt_chars(system_prompt: str, messages: list[ChatCompletionMessage]) -> int:
    total = len(system_prompt.strip())
    for item in messages:
        total += len(item.content)
    return total


def trim_messages_to_char_budget(
    messages: list[ChatCompletionMessage],
    *,
    system_prompt: str,
    budget_chars: int,
) -> list[ChatCompletionMessage]:
    if budget_chars <= 0 or not messages:
        return list(messages)
    excess = estimate_prompt_chars(system_prompt, messages) - budget_chars
    if excess <= 0:
        return list(messages)

    for index in range(len(messages) - 1):
        excess -= len(messages[index].content)
        if excess <= 0:
            return messages[index + 1 :]

    last = messages[-1]
    room = max(64, len(last.content) - excess)
    if len(last.content) <= room:
        return [last]
    return [ChatCompletionMessage(role=last.role, content=last.content[:room], source_token=last.source_token)]
