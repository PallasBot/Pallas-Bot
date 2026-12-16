from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.help.handlers import (
    function_candidates_message,
    handle_help_command,
    help_not_found_message,
    plugin_candidates_message,
)
from packages.help.markdown_generator import HelpMarkdownIssue
from packages.help.plugin_detail_data import CommandHelpTarget


def test_function_candidates_message_includes_copyable_commands() -> None:
    targets = [
        CommandHelpTarget("a", "牛牛签到", "每日签到", plugin_index=1, func_index=1),
        CommandHelpTarget("b", "签到助手", "签到提醒", plugin_index=2, func_index=3),
    ]

    message = function_candidates_message("签到", targets)

    assert "「签到」可能指这些功能" in message
    assert "1. 牛牛签到 · 每日签到 → 牛牛帮助 1 1" in message
    assert "2. 签到助手 · 签到提醒 → 牛牛帮助 2 3" in message
    assert "发「牛牛帮助」可看完整总览" in message


def test_function_candidates_message_limits_overflow() -> None:
    targets = [CommandHelpTarget("p", "示例插件", f"功能 {i}", plugin_index=1, func_index=i) for i in range(1, 9)]

    message = function_candidates_message("功能", targets)

    assert "功能 6 → 牛牛帮助 1 6" in message
    assert "功能 7" not in message
    assert "另有 2 项" in message


def test_plugin_candidates_message_uses_menu_indices() -> None:
    plugins = [
        SimpleNamespace(name="p1", metadata=SimpleNamespace(name="插件一")),
        SimpleNamespace(name="p2", metadata=SimpleNamespace(name="插件二")),
    ]

    message = plugin_candidates_message("插件", plugins, plugins)

    assert "1. 插件一 → 牛牛帮助 1" in message
    assert "2. 插件二 → 牛牛帮助 2" in message


def test_help_not_found_message_suggests_short_keyword() -> None:
    message = help_not_found_message("不存在")

    assert "没有找到与「不存在」对应" in message
    assert "牛牛帮助" in message
    assert "关键词" in message


def _event(text: str):
    return SimpleNamespace(get_plaintext=lambda: text)


def _matcher():
    return SimpleNamespace(finish=AsyncMock())


@pytest.mark.asyncio
async def test_exact_function_keyword_beats_substring_plugin_match(monkeypatch) -> None:
    import packages.help.handlers as handlers

    plugin_a = SimpleNamespace(
        name="plugin_a",
        metadata=SimpleNamespace(name="牛牛射击场", extra={}),
    )
    plugin_b = SimpleNamespace(
        name="plugin_b",
        metadata=SimpleNamespace(name="牛牛打靶", extra={"menu_data": [{"func": "射击"}]}),
    )
    matcher = _matcher()

    monkeypatch.setattr(handlers, "SUPERUSER", AsyncMock(return_value=False))
    monkeypatch.setattr(handlers, "get_help_menu_plugins", lambda **_kwargs: [plugin_a, plugin_b])
    monkeypatch.setattr(handlers, "find_plugin_by_identifier", AsyncMock(return_value=("plugin_a", None)))
    monkeypatch.setattr(handlers, "find_plugin", lambda name: plugin_a if name == "plugin_a" else None)

    def fake_targets(identifier, *, show_ignored, ignored_plugins, exact_only=False):
        if exact_only:
            return [CommandHelpTarget("plugin_b", "牛牛打靶", "射击", plugin_index=2, func_index=1)]
        return []

    monkeypatch.setattr(handlers, "find_command_help_targets", fake_targets)
    monkeypatch.setattr(
        handlers,
        "build_function_detail_data",
        lambda *_args, **_kwargs: (object(), HelpMarkdownIssue.OK),
    )
    send_function = AsyncMock()
    send_plugin = AsyncMock()
    monkeypatch.setattr(handlers, "send_function_detail_image", send_function)
    monkeypatch.setattr(handlers, "send_plugin_detail_image", send_plugin)

    await handle_help_command(
        SimpleNamespace(self_id="1"),
        _event("牛牛帮助 射击"),
        {},
        SimpleNamespace(ignored_plugins=[]),
        {},
        "",
        matcher,
    )

    send_function.assert_awaited_once()
    send_plugin.assert_not_awaited()
    matcher.finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_spaced_plugin_name_falls_back_to_joined_query(monkeypatch) -> None:
    import packages.help.handlers as handlers

    plugin_maa = SimpleNamespace(
        name="maa",
        metadata=SimpleNamespace(
            name="MAA 远控",
            extra={"menu_data": [{"func": "绑定设备", "trigger_condition": "MAA绑定"}]},
        ),
    )
    matcher = _matcher()

    async def fake_find_plugin(identifier, ignored):
        if identifier in ("MAA", "MAA 远控"):
            return "maa", None
        return None, f"博士，你说的'{identifier}'是什么呀？"

    monkeypatch.setattr(handlers, "SUPERUSER", AsyncMock(return_value=False))
    monkeypatch.setattr(handlers, "get_help_menu_plugins", lambda **_kwargs: [plugin_maa])
    monkeypatch.setattr(handlers, "find_plugin_by_identifier", fake_find_plugin)
    monkeypatch.setattr(handlers, "find_plugin", lambda name: plugin_maa if name == "maa" else None)
    monkeypatch.setattr(
        handlers,
        "build_function_detail_data",
        lambda *_args, **_kwargs: (None, HelpMarkdownIssue.FUNCTION_NOT_FOUND),
    )
    monkeypatch.setattr(handlers, "is_plugin_disabled_for_help_display", AsyncMock(return_value=False))
    monkeypatch.setattr(
        handlers,
        "build_plugin_detail_data",
        lambda *_args, **_kwargs: (object(), HelpMarkdownIssue.OK),
    )
    send_plugin = AsyncMock()
    monkeypatch.setattr(handlers, "send_plugin_detail_image", send_plugin)
    monkeypatch.setattr(handlers, "find_command_help_targets", lambda *_args, **_kwargs: [])

    await handle_help_command(
        SimpleNamespace(self_id="1"),
        _event("牛牛帮助 MAA 远控"),
        {},
        SimpleNamespace(ignored_plugins=[]),
        {},
        "",
        matcher,
    )

    send_plugin.assert_awaited_once()
    matcher.finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_ambiguous_function_reply_lists_copyable_commands(monkeypatch) -> None:
    import packages.help.handlers as handlers

    plugins = [
        SimpleNamespace(name="a", metadata=SimpleNamespace(name="插件A", extra={})),
        SimpleNamespace(name="b", metadata=SimpleNamespace(name="插件B", extra={})),
    ]
    matcher = _matcher()
    targets = [
        CommandHelpTarget("a", "插件A", "签到", plugin_index=1, func_index=1),
        CommandHelpTarget("b", "插件B", "签到提醒", plugin_index=2, func_index=2),
    ]

    monkeypatch.setattr(handlers, "SUPERUSER", AsyncMock(return_value=False))
    monkeypatch.setattr(handlers, "get_help_menu_plugins", lambda **_kwargs: plugins)
    monkeypatch.setattr(handlers, "find_plugin_by_identifier", AsyncMock(return_value=(None, "未找到")))
    monkeypatch.setattr(handlers, "find_command_help_targets", lambda *_args, **_kwargs: targets)

    await handle_help_command(
        SimpleNamespace(self_id="1"),
        _event("牛牛帮助 签到"),
        {},
        SimpleNamespace(ignored_plugins=[]),
        {},
        "",
        matcher,
    )

    matcher.finish.assert_awaited_once()
    message = matcher.finish.await_args.args[0]
    assert "→ 牛牛帮助 1 1" in message
    assert "→ 牛牛帮助 2 2" in message


@pytest.mark.asyncio
async def test_help_query_with_too_many_args_includes_usage_example(monkeypatch) -> None:
    import packages.help.handlers as handlers

    matcher = _matcher()
    monkeypatch.setattr(handlers, "SUPERUSER", AsyncMock(return_value=False))
    monkeypatch.setattr(handlers, "get_help_menu_plugins", lambda **_kwargs: [])

    await handle_help_command(
        SimpleNamespace(self_id="1"),
        _event("牛牛帮助 插件 功能 多余"),
        {},
        SimpleNamespace(ignored_plugins=[]),
        {},
        "",
        matcher,
    )

    matcher.finish.assert_awaited_once()
    message = matcher.finish.await_args.args[0]
    assert "一次最多说两项" in message
    assert "牛牛帮助 牛牛复读 不可以" in message
    assert "牛牛帮助 功能关键词" in message


@pytest.mark.asyncio
async def test_toggle_all_reports_total_failure_and_partial_failures(monkeypatch) -> None:
    import nonebot.permission

    from packages.help import plugin_manager, styles
    from packages.help.commands import toggle_all_plugins

    plugins = [SimpleNamespace(name="first"), SimpleNamespace(name="second")]
    monkeypatch.setattr(nonebot.permission, "SUPERUSER", AsyncMock(return_value=False))
    monkeypatch.setattr(styles, "load_config", lambda: None)
    monkeypatch.setattr(plugin_manager, "get_help_menu_plugins", lambda **_kwargs: plugins)
    toggle = AsyncMock(side_effect=[(False, "failed"), (False, "failed")])
    monkeypatch.setattr(plugin_manager, "toggle_plugin", toggle)
    matcher = _matcher()
    event = SimpleNamespace(user_id=10)

    await toggle_all_plugins(SimpleNamespace(self_id="1"), event, "enable", matcher)

    matcher.finish.assert_awaited_once_with("呜...这次没能启用任何功能，请稍后再试。")

    toggle.side_effect = [(True, "ok"), (False, "failed")]
    matcher = _matcher()

    await toggle_all_plugins(SimpleNamespace(self_id="1"), event, "disable", matcher)

    matcher.finish.assert_awaited_once_with("在米诺斯女神的允许下，我将停止 1 个能力，另有 1 个没成功")
