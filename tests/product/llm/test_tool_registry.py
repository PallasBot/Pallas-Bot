from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from pallas.product.llm.tools import registry


async def _echo_handler(args: dict, _ctx) -> dict[str, object]:
    return {"value": args.get("message", "")}


def _patch_tool_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "ensure_tools_loaded", lambda: None)
    monkeypatch.setattr(
        registry,
        "get_llm_config",
        lambda: SimpleNamespace(
            llm_tools_enabled=True,
            llm_tools_blacklist=[],
            llm_tools_desc_max_len=120,
            llm_tools_selective=False,
            llm_tools_max_rounds=4,
        ),
    )
    monkeypatch.setattr(
        registry,
        "get_arknights_kb_config",
        lambda: SimpleNamespace(arknights_kb_enabled=True, prts_corpus_enabled=True),
    )
    monkeypatch.setattr(registry, "load_tool_description_overrides", dict)


@pytest.fixture(autouse=True)
def restore_global_tool_registry() -> None:
    yield
    from pallas.product.llm.tools.bootstrap import ensure_llm_tools_bootstrapped, reset_llm_tools_bootstrap_for_tests

    reset_llm_tools_bootstrap_for_tests()
    ensure_llm_tools_bootstrapped()


def _make_spec(
    *,
    name: str = "test.echo",
    domains: frozenset[str] | None = None,
    source=None,
) -> object:
    return registry.LlmToolSpec(
        name=name,
        description=f"{name} description",
        parameters={"type": "object", "properties": {"message": {"type": "string"}}},
        domains=domains or frozenset({"test"}),
        handler=_echo_handler,
        source=source or registry.LlmToolSource.BUILTIN,
    )


def test_register_tool_deduplicates_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_runtime(monkeypatch)
    registry.clear_tool_registry()
    spec = _make_spec()
    registry.register_tool(spec)
    registry.register_tool(spec)

    schemas = registry.tool_openai_schemas()

    assert len(schemas) == 1
    assert schemas[0]["function"]["name"] == "test__echo"


def test_iter_registered_tools_filters_by_source_and_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_runtime(monkeypatch)
    registry.clear_tool_registry()
    registry.register_tool(_make_spec(name="test.echo", domains=frozenset({"test"})))
    registry.register_tool(
        _make_spec(
            name="plugin.roll",
            domains=frozenset({"command", "dice"}),
            source=registry.LlmToolSource.PLUGIN_COMMAND,
        )
    )

    plugin_items = registry.iter_registered_tools(source=registry.LlmToolSource.PLUGIN_COMMAND)
    dice_items = registry.iter_registered_tools(domains=frozenset({"dice"}))

    assert [item.name for item in plugin_items] == ["plugin.roll"]
    assert [item.name for item in dice_items] == ["plugin.roll"]


def test_catalog_skips_registered_command_text_before_tool_domain_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_runtime(monkeypatch)
    registry.clear_tool_registry()
    registry.register_tool(_make_spec(name="memes.recommend", domains=frozenset({"memes"})))
    monkeypatch.setattr(
        registry,
        "get_llm_config",
        lambda: SimpleNamespace(
            llm_tools_enabled=True,
            llm_tools_blacklist=[],
            llm_tools_desc_max_len=120,
            llm_tools_selective=True,
            llm_tools_soft_recall_enabled=False,
        ),
    )
    monkeypatch.setattr(registry, "infer_tool_domains", lambda _text: frozenset({"memes"}))
    monkeypatch.setattr(registry, "is_plugin_command_plaintext", lambda _text: True, raising=False)

    assert registry.tool_catalog_for_chat(task="llm_chat", user_text="牛牛测试缓存表情") is None


def test_build_tools_ui_rows_exposes_source(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_runtime(monkeypatch)
    registry.clear_tool_registry()
    registry.register_tool(
        _make_spec(
            name="plugin.roll",
            domains=frozenset({"command", "dice"}),
            source=registry.LlmToolSource.PLUGIN_COMMAND,
        )
    )

    catalog = registry.build_tools_catalog_ui()
    rows = registry.build_tools_ui_rows()
    by_name = {row["name"]: row for row in rows}

    assert catalog["policy"]["tools_enabled"] is True
    assert catalog["policy"]["selective_enabled"] is False
    assert catalog["policy"]["prts_corpus_enabled"] is True
    assert "plugin.roll" in by_name
    assert by_name["plugin.roll"]["source"] == "plugin_command"
    assert by_name["plugin.roll"]["domains"] == ["command", "dice"]
    assert by_name["plugin.roll"]["eligible"] is True
    assert by_name["plugin.roll"]["disabled_reason"] is None
    assert by_name["plugin.roll"]["command_id"] is None
    # packages 声明会并入只读清单（hub 无 drink 时也能看到）
    assert "drink.drink" in by_name
    assert by_name["drink.drink"]["disabled_reason"] == "plugin_not_in_process"
    assert by_name["drink.drink"]["eligible"] is False
    assert catalog["count"] == len(rows)


def test_catalog_derives_read_only_risk_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_runtime(monkeypatch)
    registry.clear_tool_registry()
    registry.register_tool(
        registry.LlmToolSpec(
            name="test.read",
            description="read only",
            parameters={"type": "object"},
            domains=frozenset({"test"}),
            handler=_echo_handler,
            capabilities=frozenset({"read_only"}),
        )
    )

    entry = registry.catalog_entry_for_spec(registry.list_registered_tools()[0])

    assert entry.read_only is True
    assert entry.reversible is True
    from pallas.product.llm.tools.inventory import is_query_tool

    registry.register_tool(
        registry.LlmToolSpec(
            name="demo.search",
            description="查询并发布",
            parameters={"type": "object"},
            domains=frozenset({"demo"}),
            handler=_echo_handler,
            capabilities=frozenset({"side_effecting", "read_only", "requires_approval"}),
        )
    )
    action = registry.list_registered_tools()[-1]
    assert not registry.tool_can_activate(action)
    assert not is_query_tool(action)
    assert not registry.catalog_entry_for_spec(action).read_only
    assert registry.execute_tool("demo.search", {})["error"] == "approval_required"


def test_execute_tool_async_normalizes_non_ok_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_runtime(monkeypatch)
    registry.clear_tool_registry()
    registry.register_tool(_make_spec())

    result = asyncio.run(registry.execute_tool_async("test.echo", {"message": "hi"}))

    assert result["ok"] is True
    assert result["result"] == {"value": "hi"}
    assert result["source"] == "builtin"


def test_execute_tool_async_rejects_blacklisted_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_runtime(monkeypatch)
    monkeypatch.setattr(
        registry,
        "get_llm_config",
        lambda: SimpleNamespace(
            llm_tools_enabled=True,
            llm_tools_blacklist=["test.echo"],
            llm_tools_desc_max_len=120,
            llm_tools_selective=False,
            llm_tools_max_rounds=4,
        ),
    )
    registry.clear_tool_registry()
    called: list[int] = []

    async def handler(_args, _ctx):
        called.append(1)
        return {"value": "should not run"}

    registry.register_tool(
        registry.LlmToolSpec(
            name="test.echo",
            description="echo",
            parameters={"type": "object"},
            domains=frozenset({"test"}),
            handler=handler,
        )
    )

    result = asyncio.run(registry.execute_tool_async("test.echo", {}))

    assert called == []
    assert result["ok"] is False
    assert result["error"] == "tool_not_eligible"


def test_execute_tool_async_rejects_override_disabled_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tool_runtime(monkeypatch)
    monkeypatch.setattr(registry, "tool_override_disabled", lambda name: name == "test.echo")
    registry.clear_tool_registry()
    called: list[int] = []

    async def handler(_args, _ctx):
        called.append(1)
        return {"value": "should not run"}

    registry.register_tool(
        registry.LlmToolSpec(
            name="test.echo",
            description="echo",
            parameters={"type": "object"},
            domains=frozenset({"test"}),
            handler=handler,
        )
    )

    result = asyncio.run(registry.execute_tool_async("test.echo", {}))

    assert called == []
    assert result["ok"] is False
    assert result["error"] == "tool_not_eligible"


@pytest.mark.asyncio
async def test_draw_command_dispatch_preserves_explicit_avatar_but_not_implicit_sender(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nonebot.adapters.onebot.v11 import Message, MessageSegment

    from pallas.product.llm.tools import command_invoke as invoke
    from pallas.product.llm.tools.context import ToolInvokeContext

    bot_id, user_id, friend_id = 10001, 20002, 30003
    bot = SimpleNamespace(self_id=str(bot_id))
    monkeypatch.setattr(invoke, "get_bot", lambda _id: bot)
    monkeypatch.setattr(invoke, "satisfies_command_permission", AsyncMock(return_value=True))
    dispatch = AsyncMock()
    monkeypatch.setattr(invoke.nb_message, "handle_event", dispatch)
    wake, friend = MessageSegment.at(bot_id), MessageSegment.at(friend_id)
    text = MessageSegment.text(" 画一只猫")
    for message, expected in (
        (Message(wake + text), []),
        (Message(wake + text + wake), [str(bot_id)]),
        (Message(wake + text + friend), [str(friend_id)]),
        (Message(text + MessageSegment.text("自己")), [str(user_id)]),
        (Message(wake + MessageSegment.text(" 给我画个圣诞帽")), [str(user_id)]),
        (Message(wake + MessageSegment.text(" 给你画个圣诞帽")), [str(bot_id)]),
        (Message(wake + MessageSegment.text(" 给我画一只猫")), []),
        (Message(wake + MessageSegment.text(" 给我画个眼镜蛇")), []),
        (Message(wake + MessageSegment.text(" 给我画个帽子商店")), []),
        (Message(wake + MessageSegment.text(" 给我画个皇冠形状的蛋糕")), []),
        (Message(wake + MessageSegment.text(" 给我画个圣诞帽吧！")), [str(user_id)]),
        (Message(wake + MessageSegment.text(" 给我画个圣诞帽，红色的")), [str(user_id)]),
        (Message(wake + MessageSegment.text(" 画我自己的头像")), [str(user_id)]),
        (Message(MessageSegment.text("牛牛画画 画我自己的头像")), [str(user_id)]),
    ):
        event = SimpleNamespace(original_message=message)
        segments = invoke.serialize_event_source_segments(event, bot_id=bot_id)
        ctx = ToolInvokeContext(bot_id=bot_id, group_id=1, user_id=user_id, source_segments=tuple(segments))
        result = await invoke.dispatch_group_command_text(
            ctx, command_id="draw.draw", command_text="牛牛画画 画一只猫", source_segments_mode="media"
        )
        assert result["ok"]
        synthetic = dispatch.await_args.args[1]
        assert synthetic.user_id == user_id
        assert [str(seg.data["qq"]) for seg in synthetic.message if seg.type == "at"] == expected
    # 表情等强制素材类指令继续默认调用者头像，防止本次改变现有玩法。
    assert invoke.source_segments_for_command(
        (), mode="media", bot_id=bot_id, sender_id=user_id, command_id="memes.make"
    ) == ({"type": "at", "qq": str(user_id)},)
