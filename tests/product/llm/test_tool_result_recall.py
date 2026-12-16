from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.assembler import assemble_tool_bundle
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.tool_loop import complete_with_tool_loop
from pallas.product.llm.tools.registry import (
    LlmToolSource,
    LlmToolSpec,
    clear_tool_registry,
    register_tool,
)


@pytest.fixture(autouse=True)
def restore_result_runtime(monkeypatch):
    from pallas.product.llm.tools import registry
    from pallas.product.llm.tools.activation_cache import clear_activation_cache_for_tests
    from pallas.product.llm.tools.pending_args import clear_pending_tool_drafts_for_tests
    from pallas.product.llm.tools.result_recall import register_result_tools
    from pallas.product.llm.tools.result_store import clear_tool_results_for_tests

    clear_activation_cache_for_tests()
    clear_pending_tool_drafts_for_tests()
    clear_tool_results_for_tests()
    clear_tool_registry()
    monkeypatch.setattr(registry, "ensure_tools_loaded", lambda: None)
    monkeypatch.setattr(
        registry,
        "get_llm_config",
        lambda: SimpleNamespace(
            llm_tools_enabled=True,
            llm_tools_selective=True,
            llm_tools_soft_recall_enabled=True,
            llm_tools_soft_recall_min_score=6,
            llm_tools_soft_recall_max_candidates=3,
            llm_tools_blacklist=[],
            llm_tools_desc_max_len=200,
        ),
    )
    monkeypatch.setattr(
        registry,
        "get_arknights_kb_config",
        lambda: SimpleNamespace(arknights_kb_enabled=True, prts_corpus_enabled=True),
    )
    monkeypatch.setattr(registry, "load_tool_description_overrides", dict)
    register_result_tools()
    yield
    clear_activation_cache_for_tests()
    clear_pending_tool_drafts_for_tests()
    clear_tool_results_for_tests()
    clear_tool_registry()


def register_long_tool(executed: list[str]) -> None:
    hidden = "隐藏结论：费用是九百灵石。"

    async def handler(_args: dict, _ctx=None) -> dict[str, object]:
        executed.append("long")
        return {
            "ok": True,
            "result": {
                "title": "技能说明",
                "content": "甲" * 4200 + hidden + "乙" * 300,
            },
        }

    register_tool(
        LlmToolSpec(
            name="demo.long_query",
            description="查询长资料。",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({"read_only"}),
            hints=frozenset({"长资料"}),
        )
    )


def register_image_tool(executed: list[str]) -> None:
    async def handler(_args: dict, _ctx=None) -> dict[str, object]:
        executed.append("image")
        return {
            "ok": True,
            "result": {
                "caption": "扫描结果",
                "image_url": "https://synthetic.invalid/scan.png",
            },
        }

    register_tool(
        LlmToolSpec(
            name="demo.image_scan",
            description="扫描并返回图片。",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({"read_only"}),
            hints=frozenset({"图片扫描"}),
        )
    )


def register_inventory_tool(executed: list[str]) -> None:
    async def handler(_args: dict, _ctx=None) -> dict[str, object]:
        executed.append("inventory")
        content = "\n".join(
            ["附录说明：常规记录。" * 20 for _ in range(100)]
            + ["库存盘点：材料数量为 24 件，批次编号 LOT-2026-051。"]
            + ["附录说明：历史记录。" * 20 for _ in range(100)]
        )
        return {"ok": True, "result": {"content": content}}

    register_tool(
        LlmToolSpec(
            name="demo.inventory_query",
            description="查询库存盘点。",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({"read_only"}),
            hints=frozenset({"库存数量", "批次编号"}),
        )
    )


def make_responses(*items: dict) -> dict:
    return {"items": iter(items)}


async def run_tool_turn(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict,
    responses: dict,
    *,
    user_text: str = "查长资料",
    offered_tools: list[list[str]] | None = None,
    prompts: list[str] | None = None,
) -> str:
    async def fake_complete(messages, *, model, options=None, tools=None, cfg=None, **_kwargs):
        del model, options, cfg
        if offered_tools is not None:
            offered_tools.append([str((item.get("function") or {}).get("name") or "") for item in (tools or [])])
        if prompts is not None:
            prompts.append("\n".join(str(item.get("content") or "") for item in messages))
        return next(responses["items"])

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    meta = dict(metadata)
    meta.update({"task": "llm_chat", "bot_id": 1, "group_id": 2, "user_id": 3})
    content, _assistant = await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": user_text}],
        metadata=meta,
        cfg=LlmConfig(
            llm_base_url="http://example.test/v1",
            llm_model="demo",
            llm_tools_enabled=True,
            llm_tools_max_rounds=4,
        ),
    )
    return content


@pytest.mark.asyncio
async def test_long_result_compressed_and_recalled_in_same_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[str] = []
    register_long_tool(executed)
    metadata = assemble_tool_bundle(task="llm_chat", user_text="查长资料", bot_id=1, group_id=2, user_id=3)
    assert "demo__long_query" in {item["function"]["name"] for item in metadata["tool_schemas"]}
    offered: list[list[str]] = []
    prompts: list[str] = []

    content = await run_tool_turn(
        monkeypatch,
        metadata,
        make_responses(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "long-1",
                        "type": "function",
                        "function": {"name": "demo__long_query", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "read-1",
                        "type": "function",
                        "function": {
                            "name": "tools__read_result",
                            "arguments": '{"result_id":"r1","keyword":"九百灵石"}',
                        },
                    }
                ],
            },
            {"role": "assistant", "content": "费用是九百灵石。"},
        ),
        offered_tools=offered,
        prompts=prompts,
    )

    assert content == "费用是九百灵石。"
    assert executed == ["long"]
    assert "tools__read_result" in offered[1]
    assert '"truncated": true' in prompts[1]
    assert '"result_id": "r1"' in prompts[1]
    assert "九百灵石" not in prompts[1]
    assert "隐藏结论：费用是九百灵石" in prompts[2]


@pytest.mark.asyncio
async def test_long_result_digest_uses_current_user_intent(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[str] = []
    register_inventory_tool(executed)
    user_text = "查一下库存材料数量和批次编号"
    metadata = assemble_tool_bundle(task="llm_chat", user_text=user_text, bot_id=1, group_id=2, user_id=3)
    prompts: list[str] = []

    await run_tool_turn(
        monkeypatch,
        metadata,
        make_responses(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "inventory-1",
                        "type": "function",
                        "function": {"name": "demo__inventory_query", "arguments": "{}"},
                    }
                ],
            },
            {"role": "assistant", "content": "库存材料数量为 24 件。"},
        ),
        user_text=user_text,
        prompts=prompts,
    )

    assert executed == ["inventory"]
    assert "库存盘点：材料数量为 24 件，批次编号 LOT-2026-051。" in prompts[1]
    assert "附录说明：常规记录。" not in prompts[1]


@pytest.mark.asyncio
async def test_long_result_recalled_on_followup_and_isolated_by_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm.tools.result_store import read_stored_tool_result

    executed: list[str] = []
    register_long_tool(executed)
    first_meta = assemble_tool_bundle(task="llm_chat", user_text="查长资料", bot_id=1, group_id=2, user_id=3)
    await run_tool_turn(
        monkeypatch,
        first_meta,
        make_responses(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "long-1",
                        "type": "function",
                        "function": {"name": "demo__long_query", "arguments": "{}"},
                    }
                ],
            },
            {"role": "assistant", "content": "查好了"},
        ),
        user_text="查长资料",
    )

    followup_meta = assemble_tool_bundle(
        task="llm_chat",
        user_text="那里面说的费用呢",
        bot_id=1,
        group_id=2,
        user_id=3,
    )
    followup_names = {item["function"]["name"] for item in followup_meta["tool_schemas"]}
    assert "tools__read_result" in followup_names
    assert followup_meta["result_recall_tools"] == ["tools.read_result"]

    other_user = assemble_tool_bundle(
        task="llm_chat",
        user_text="那里面说的费用呢",
        bot_id=1,
        group_id=2,
        user_id=4,
    )
    assert not other_user.get("tool_schemas")
    assert read_stored_tool_result(1, 2, 4, "r1")["error"] == "result_not_found"

    prompts: list[str] = []
    content = await run_tool_turn(
        monkeypatch,
        followup_meta,
        make_responses(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "read-1",
                        "type": "function",
                        "function": {
                            "name": "tools__read_result",
                            "arguments": '{"result_id":"r1","keyword":"九百灵石"}',
                        },
                    }
                ],
            },
            {"role": "assistant", "content": "费用是九百灵石。"},
        ),
        user_text="那里面说的费用呢",
        prompts=prompts,
    )

    assert content == "费用是九百灵石。"
    assert "已保存工具结果 r1" in prompts[0]
    assert "九百灵石" in prompts[1]
    assert executed == ["long"]


def test_expired_result_is_not_available_for_recall(monkeypatch: pytest.MonkeyPatch) -> None:
    import pallas.product.llm.tools.result_store as result_store

    now = [100.0]
    monkeypatch.setattr(result_store.time, "monotonic", lambda: now[0])
    result_store.store_tool_result(
        1,
        2,
        3,
        "demo.long_query",
        {"ok": True, "result": {"content": "长内容" * 2000}},
        now=now[0],
    )
    before = assemble_tool_bundle(task="llm_chat", user_text="那里面呢", bot_id=1, group_id=2, user_id=3)
    assert "tools__read_result" in {item["function"]["name"] for item in before["tool_schemas"]}
    now[0] += 3601
    after = assemble_tool_bundle(task="llm_chat", user_text="那里面呢", bot_id=1, group_id=2, user_id=3)
    assert not after.get("tool_schemas")
    assert result_store.read_stored_tool_result(1, 2, 3, "r1")["error"] == "result_not_found"


@pytest.mark.asyncio
async def test_image_result_delivered_once_and_unavailable_is_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm.tools import result_recall
    from pallas.product.llm.tools.context import ToolInvokeContext
    from pallas.product.llm.tools.result_store import store_tool_result

    executed: list[str] = []
    register_image_tool(executed)
    metadata = assemble_tool_bundle(task="llm_chat", user_text="图片扫描", bot_id=1, group_id=2, user_id=3)
    assert "demo__image_scan" in {item["function"]["name"] for item in metadata["tool_schemas"]}
    send_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_image_url",
        send_mock,
    )
    monkeypatch.setattr(result_recall, "get_bot", lambda _bot_id: SimpleNamespace(self_id="1"))
    offered: list[list[str]] = []
    prompts: list[str] = []

    await run_tool_turn(
        monkeypatch,
        metadata,
        make_responses(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "img-1",
                        "type": "function",
                        "function": {"name": "demo__image_scan", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "send-1",
                        "type": "function",
                        "function": {
                            "name": "tools__send_result_image",
                            "arguments": '{"result_id":"r1","image_id":"r1.img1"}',
                        },
                    }
                ],
            },
            {"role": "assistant", "content": "发好了"},
        ),
        user_text="图片扫描",
        offered_tools=offered,
        prompts=prompts,
    )

    assert "tools__send_result_image" in offered[1]
    assert '"image_id": "r1.img1"' in prompts[1]
    send_mock.assert_awaited_once()
    assert send_mock.await_args.args[1:] == (2, "https://synthetic.invalid/scan.png")

    followup_meta = assemble_tool_bundle(task="llm_chat", user_text="再发一次", bot_id=1, group_id=2, user_id=3)
    followup_names = {item["function"]["name"] for item in followup_meta["tool_schemas"]}
    assert "tools__send_result_image" in followup_names
    await run_tool_turn(
        monkeypatch,
        followup_meta,
        make_responses(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "send-2",
                        "type": "function",
                        "function": {
                            "name": "tools__send_result_image",
                            "arguments": '{"result_id":"r1","image_id":"r1.img1"}',
                        },
                    }
                ],
            },
            {"role": "assistant", "content": ""},
        ),
        user_text="再发一次",
    )
    assert send_mock.await_count == 1

    record = store_tool_result(
        1,
        2,
        3,
        "demo.image_scan",
        {"ok": True, "result": {"image_url": "https://synthetic.invalid/retry.png"}},
    )
    assert record is not None
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)
    monkeypatch.setattr(result_recall, "get_bot", lambda _bot_id: (_ for _ in ()).throw(RuntimeError("offline")))
    unavailable = await result_recall.handle_send_result_image(
        {"result_id": record.result_id, "image_id": record.image_refs[0]["image_id"]},
        context,
    )
    assert unavailable["ok"] is False
    assert unavailable["error"] == "image_delivery_unavailable"
    assert "不要" in unavailable["user_hint"]
    assert send_mock.await_count == 1


@pytest.mark.asyncio
async def test_send_group_image_url_rejects_non_http_and_sends_image_segment() -> None:
    from pallas.core.platform.ai_callback.delivery import send_group_image_url

    bot = SimpleNamespace(call_api=AsyncMock(return_value={"message_id": 9}))
    assert await send_group_image_url(bot, 2, "file:///tmp/a.png") is False
    bot.call_api.assert_not_awaited()

    assert await send_group_image_url(bot, 2, "https://synthetic.invalid/a.png") is True
    bot.call_api.assert_awaited_once()
    call = bot.call_api.await_args
    assert call.kwargs["group_id"] == 2
    assert call.kwargs["message"][0].type == "image"


@pytest.mark.asyncio
async def test_image_delivery_distinguishes_in_flight_failure_and_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.tools import result_recall
    from pallas.product.llm.tools.context import ToolInvokeContext
    from pallas.product.llm.tools.result_store import store_tool_result

    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)
    record = store_tool_result(1, 2, 3, "demo.image_scan", {"image_url": "https://synthetic.invalid/scan.png"})
    assert record is not None
    args = {"result_id": record.result_id}
    started, finish = asyncio.Event(), asyncio.Event()

    async def send(*_args, **_kwargs):
        started.set()
        await finish.wait()
        return False

    sender = AsyncMock(side_effect=send)
    monkeypatch.setattr("pallas.core.platform.ai_callback.delivery.send_group_image_url", sender)
    monkeypatch.setattr(result_recall, "get_bot", lambda _bot_id: object())

    initial = asyncio.create_task(result_recall.handle_send_result_image(args, context))
    await started.wait()
    concurrent = await result_recall.handle_send_result_image(args, context)
    assert concurrent["ok"] is False
    assert concurrent["error"] == "image_delivery_in_progress"
    assert sender.await_count == 1
    finish.set()
    assert (await initial)["error"] == "image_delivery_failed"

    started.clear()
    finish.clear()
    retry = asyncio.create_task(result_recall.handle_send_result_image(args, context))
    await started.wait()
    assert sender.await_count == 2
    retry.cancel()
    with pytest.raises(asyncio.CancelledError):
        await retry
    unknown = await result_recall.handle_send_result_image(args, context)
    assert unknown["ok"] is False
    assert unknown["error"] == "image_delivery_uncertain"
    assert sender.await_count == 2


@pytest.mark.asyncio
async def test_image_delivery_reports_network_error_as_uncertain(monkeypatch: pytest.MonkeyPatch) -> None:
    from nonebot.adapters.onebot.v11.exception import NetworkError

    from pallas.product.llm.tools import result_recall
    from pallas.product.llm.tools.context import ToolInvokeContext
    from pallas.product.llm.tools.result_store import store_tool_result

    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)
    record = store_tool_result(1, 2, 3, "demo.image_scan", {"image_url": "https://synthetic.invalid/scan.png"})
    assert record is not None
    bot = SimpleNamespace(self_id="1", call_api=AsyncMock(side_effect=NetworkError("disconnected")))
    monkeypatch.setattr(result_recall, "get_bot", lambda _bot_id: bot)
    args = {"result_id": record.result_id}
    for _ in range(2):
        outcome = await result_recall.handle_send_result_image(args, context)
        assert outcome["ok"] is False
        assert outcome["error"] == "image_delivery_uncertain"
    bot.call_api.assert_awaited_once()
