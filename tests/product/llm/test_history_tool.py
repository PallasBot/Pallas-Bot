from __future__ import annotations

from types import SimpleNamespace

import pytest

from pallas.product.llm.tools.context import ToolInvokeContext
from pallas.product.llm.tools.history import handle_chat_history, handle_recent_summary


@pytest.mark.asyncio
async def test_history_tool_reads_full_group_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    messages = [
        SimpleNamespace(user_id=11, sender_name="阿灿", plain_text="周五八点开黑吗", time=1),
        SimpleNamespace(user_id=22, sender_name="小明", plain_text="我带新图", time=2),
        SimpleNamespace(user_id=99, sender_name="牛牛", plain_text="我也来", time=3),
        SimpleNamespace(user_id=22, plain_text="已拦截", scrub_blocked=True, time=4),
        SimpleNamespace(user_id=23, bot_id=88, plain_text="旧消息", raw_message="hidden", time=5),
    ]

    class Repo:
        async def find_recent_distinct_in_group(self, group_id: int, *, limit: int, since_time: int):
            assert group_id == 42
            assert limit == 96
            return messages

    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: Repo())
    from pallas.product.message_scrub import group_extra

    monkeypatch.setattr(group_extra, "_bot_snapshot", {99: ("hidden",)})

    result = await handle_chat_history(
        {},
        ToolInvokeContext(bot_id=99, group_id=42, user_id=11),
    )

    assert result["ok"] is True
    payload = result["result"]
    assert payload["message_count"] == 2
    assert payload["messages"][0]["speaker"] == "阿灿"
    assert all(item["speaker"] != "牛牛" for item in payload["messages"])


@pytest.mark.asyncio
async def test_history_keeps_latest_discussion_without_current_question(monkeypatch):
    messages = [SimpleNamespace(user_id=11, message_id=i, plain_text="旧" * 180, time=i) for i in range(40)]
    messages.extend([
        SimpleNamespace(user_id=11, message_id=40, plain_text="改到周六", time=40),
        SimpleNamespace(user_id=11, message_id=-1, plain_text="牛牛最近在聊什么", time=41),
    ])

    class Repo:
        async def find_recent_in_group(self, group_id, *, limit):
            return messages[-min(limit, 32) :]

        async def find_recent_distinct_in_group(self, group_id, **kwargs):
            return messages[-kwargs["limit"] :]

    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", Repo)
    context = ToolInvokeContext(bot_id=99, group_id=42, user_id=11, message_id=-1)
    rows = (await handle_chat_history({}, context))["result"]["messages"]
    assert rows[-1]["text"] == "改到周六"
    assert [row["time"] for row in rows] == list(range(18, 41))


@pytest.mark.asyncio
async def test_history_tool_requires_group_context() -> None:
    result = await handle_chat_history({}, ToolInvokeContext(bot_id=1, group_id=None, user_id=2))

    assert result == {"ok": False, "error": "group_context_required"}


@pytest.mark.asyncio
async def test_recent_summary_uses_full_group_messages_and_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    messages = [
        SimpleNamespace(user_id=index % 2 + 11, sender_name=f"群友{index}", plain_text=f"讨论第{index}条", time=index)
        for index in range(8)
    ]

    class Repo:
        async def find_recent_distinct_in_group(self, group_id: int, *, limit: int, since_time: int):
            assert group_id == 42
            assert limit == 96
            return messages

    complete = AsyncMock(return_value={"content": "大家在讨论周五开黑的时间和分工。"})
    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: Repo())
    monkeypatch.setattr("pallas.product.llm.provider_client.complete_chat_message", complete)
    monkeypatch.setattr("pallas.product.llm.tools.history._recent_summary_cache", {})

    context = ToolInvokeContext(bot_id=99, group_id=42, user_id=11)
    first = await handle_recent_summary({}, context)
    second = await handle_recent_summary({}, context)

    assert first["result"]["summary"] == "大家在讨论周五开黑的时间和分工。"
    assert second["result"]["summary"] == first["result"]["summary"]
    assert complete.await_count == 1


@pytest.mark.asyncio
async def test_summary_respects_requested_minutes(monkeypatch):
    from unittest.mock import AsyncMock

    messages = [SimpleNamespace(user_id=11, plain_text="周六见", time=9900 + i) for i in range(6)]
    query = AsyncMock(return_value=messages)
    complete = AsyncMock(return_value={"content": "约好周六见。"})
    monkeypatch.setattr(
        "pallas.product.llm.tools.history.time", SimpleNamespace(time=lambda: 10000, monotonic=lambda: 1)
    )
    monkeypatch.setattr(
        "pallas.core.foundation.db.make_message_repository",
        lambda: SimpleNamespace(find_recent_distinct_in_group=query),
    )
    monkeypatch.setattr("pallas.product.llm.provider_client.complete_chat_message", complete)
    await handle_recent_summary({"minutes": 30}, ToolInvokeContext(bot_id=99, group_id=43, user_id=11))
    assert query.await_args.kwargs["since_time"] == 8200
    assert complete.await_args.args[0][1]["content"].startswith("[")


@pytest.mark.asyncio
async def test_recent_summary_returns_short_message_without_model(monkeypatch: pytest.MonkeyPatch) -> None:
    messages = [SimpleNamespace(user_id=11, sender_name="阿灿", plain_text="早", time=1)]

    class Repo:
        async def find_recent_distinct_in_group(self, group_id: int, **kwargs):
            return messages

    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: Repo())

    result = await handle_recent_summary({}, ToolInvokeContext(bot_id=99, group_id=42, user_id=11))

    assert result["ok"] is True
    assert result["result"]["summary"] == "最近消息不多，还没有形成明确话题。"


@pytest.mark.asyncio
async def test_recent_summary_degrades_when_daily_budget_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    messages = [
        SimpleNamespace(user_id=index % 2 + 11, sender_name=f"群友{index}", plain_text=f"讨论第{index}条", time=index)
        for index in range(8)
    ]

    class Repo:
        async def find_recent_distinct_in_group(self, group_id: int, **kwargs):
            return messages

    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: Repo())
    monkeypatch.setattr(
        "pallas.product.llm.tools.history._daily_budget",
        SimpleNamespace(ok=lambda budget: False, bump=lambda budget: None),
    )

    result = await handle_recent_summary({}, ToolInvokeContext(bot_id=99, group_id=42, user_id=11))

    assert result["ok"] is True
    assert result["result"]["summary"] == "最近消息较多，但暂时无法整理出明确话题。"


def test_history_tool_hints_match_followup_questions() -> None:
    from pallas.product.llm.tools.history import register_history_tools
    from pallas.product.llm.tools.select import deferred_tools_matched_by_hints

    register_history_tools()

    # 细节追问命中 chat.history（回灌原始记录），不再同时挂总结工具。
    for question in (
        "谁规定的群聊",
        "到底是谁说的",
        "具体是谁定的规矩",
        "谁喊的",
        "谁测试的",
        "他的名字是？",
    ):
        assert "chat.history" in deferred_tools_matched_by_hints(question)
        assert "chat.recent_summary" not in deferred_tools_matched_by_hints(question)

    # 总结类问题只命中 chat.recent_summary（仅回灌 ≤240 字总结）。
    for question in ("最近聊了什么", "总结一下群聊", "群里最近在聊什么", "牛牛最近在聊啥", "刚刚聊了什么"):
        assert "chat.recent_summary" in deferred_tools_matched_by_hints(question)
        assert "chat.history" not in deferred_tools_matched_by_hints(question)

    for casual in ("随便聊聊", "今天天气不错", "在吗"):
        assert deferred_tools_matched_by_hints(casual) == frozenset()
