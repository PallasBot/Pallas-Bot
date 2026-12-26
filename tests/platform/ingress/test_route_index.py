from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from packages import greeting
from pallas.core.platform.ingress import matcher_activation as activation
from pallas.core.platform.ingress import route_index
from pallas.core.platform.message_runtime.matcher_adapter import MatcherAdapter


class _CommandMatcher:
    plugin_name = "packages.help"
    block = False
    rule = MagicMock()


class _PassiveMatcher:
    plugin_name = "packages.repeater"
    block = False
    rule = MagicMock()


def test_dispatch_threshold_changes_between_events_only() -> None:
    from nonebot_plugin_alconna import on_alconna

    command = on_alconna("pallas_meta_filter_test")
    class MessageOnly(_PassiveMatcher):
        type = "message"

    class Temporary(MessageOnly):
        expire_time = object()

    class Recall(_PassiveMatcher):
        type = "notice"
        __pallas_notice_types__ = ("group_recall",)

    limits = iter([1, 3])
    sizes = iter([1, 2, 2, 2, 2, 2, 2])
    adapter = MatcherAdapter(batch_size=lambda: next(sizes), threshold=lambda: next(limits))
    signals = []

    async def check(*args, **kwargs):
        if args[2].notice_type == "stop":
            from nonebot.exception import StopPropagation

            raise StopPropagation
        return SimpleNamespace(acquired=True)

    async def dispatch(kind="message", notice=None):
        return await adapter.execute(
            bot=None,
            event=SimpleNamespace(group_id=1, post_type=kind, get_type=lambda: kind, notice_type=notice),
            state={},
            stack=None,
            dependency_cache={},
            command_traffic=False,
            llm_command=None,
            chat_degraded=False,
            direct_matcher_exclude_modules=frozenset(),
            matcher_pools={
                1: [command] if kind == "meta_event" else [MessageOnly, Recall],
                2: [_PassiveMatcher],
                3: [Temporary],
            },
            matcher_checker=check,
            select_matchers=lambda items: items,
            signal_overload=signals.append if kind == "message" else None,
        )

    try:
        assert asyncio.run(dispatch("meta_event")).matchers_run == 2
    finally:
        command.destroy()
    assert asyncio.run(dispatch("notice", "group_msg_emoji_like")).matchers_run == 2
    assert asyncio.run(dispatch("notice", "group_recall")).matchers_run == 3
    assert asyncio.run(dispatch("notice")).matchers_run == 3
    assert len(asyncio.run(dispatch("notice", "stop")).selected_matcher_modules) == 1
    assert not signals
    assert asyncio.run(dispatch()).matchers_run == 3
    assert len(signals) == 1
    assert asyncio.run(dispatch()).matchers_run == 3
    assert len(signals) == 1


class _BlockMatcher:
    plugin_name = "packages.duel"
    block = True
    rule = MagicMock()


class _HelpMatcher:
    plugin_name = "packages.help"
    block = False
    rule = MagicMock()


class _DuelMatcher:
    plugin_name = "packages.duel"
    block = False
    rule = MagicMock()


def _fake_plugin(
    *,
    module_name: str,
    menu_data: list | None = None,
    ingress_fanout: dict | None = None,
    ingress_route: dict | None = None,
) -> SimpleNamespace:
    extra: dict = {}
    if menu_data is not None:
        extra["menu_data"] = menu_data
    if ingress_fanout is not None:
        extra["ingress_fanout"] = ingress_fanout
    if ingress_route is not None:
        extra["ingress_route"] = ingress_route
    return SimpleNamespace(
        module=SimpleNamespace(__name__=module_name),
        metadata=SimpleNamespace(extra=extra),
    )


@pytest.fixture(autouse=True)
def reset_route_index() -> None:
    # Capture the real cache clear methods before tests replace matchers.
    clear_caches = (
        route_index.clear_route_index_cache,
        activation.matcher_is_command_only.cache_clear,
        activation.matcher_module_key.cache_clear,
    )
    for clear in clear_caches:
        clear()
    try:
        yield
    finally:
        for clear in clear_caches:
            clear()


def test_build_route_index_from_menu_and_fanout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        route_index,
        "get_loaded_plugins",
        lambda: [
            _fake_plugin(
                module_name="packages.help",
                menu_data=[{"trigger_condition": "牛牛帮助 〈插件名〉"}],
            ),
            _fake_plugin(
                module_name="packages.roulette",
                ingress_fanout={
                    "plaintexts": ["牛牛轮盘"],
                    "prefixes": ["牛牛救一下"],
                },
            ),
            _fake_plugin(
                module_name="packages.duel",
                ingress_fanout={
                    "regexes": [r"^八角笼牛\s*$"],
                },
            ),
        ],
    )

    index = route_index.build_route_index()

    assert "help" in index.indexed_modules
    assert index.prefix_to_modules["牛牛帮助"] == frozenset({"help"})
    assert index.exact_to_modules["牛牛轮盘"] == frozenset({"roulette"})
    from packages.roulette.commands import roulette_msg, roulette_type_msg

    for text, expected in [
        ("闲聊", []),
        ("牛牛轮盘", [roulette_msg]),
        ("牛牛轮盘踢人", [roulette_type_msg]),
        ("牛牛禁言轮盘", [roulette_type_msg]),
    ]:
        event = SimpleNamespace(get_plaintext=lambda: text)
        assert activation.apply_matcher_rule_prefilter([roulette_msg, roulette_type_msg], event, text, text) == expected
    assert index.prefix_to_modules["牛牛救一下"] == frozenset({"roulette"})
    assert any(module == "duel" for module, _ in index.regex_entries)


def test_request_handler_does_not_opt_into_group_chatter_dispatch() -> None:
    from packages import request_handler

    ingress_route = request_handler.__plugin_meta__.extra.get("ingress_route")

    assert not isinstance(ingress_route, dict) or ingress_route.get("passive") is not True


    index = route_index.build_route_index()

    assert "request_handler" not in index.passive_modules


def test_reaction_notice_only_runs_eligible_matchers(monkeypatch) -> None:
    from nonebot_plugin_alconna import on_alconna

    from packages.greeting.commands import all_notice
    from packages.repeater import emoji_reaction as reaction
    from packages.request_handler.commands import group_notice_cmd
    from packages.take_name.handlers import watch_name
    from pallas.core.platform.message_runtime.matcher_adapter import accepts_notice

    monkeypatch.setattr("pallas.product.llm.sender_identity.peer_bot_ids", lambda: {11, 22})
    event = SimpleNamespace(notice_type="group_msg_emoji_like", self_id=11, user_id=33, message_id=7)
    command = on_alconna("pallas_notice_filter_test")
    try:
        pool = [all_notice, group_notice_cmd, watch_name, command, reaction.auto_reaction_add]
        assert [m for m in pool if accepts_notice(m, event.notice_type)] == [reaction.auto_reaction_add]
        assert accepts_notice(all_notice, "notify")
        assert accepts_notice(group_notice_cmd, "group_increase")
        assert accepts_notice(watch_name, "group_card")
        rule = next(iter(command.rule.checkers)).call
        monkeypatch.setattr(rule.executor, "extensions", [SimpleNamespace(_overrides={"message_provider": True})])
        assert accepts_notice(command, event.notice_type)
    finally:
        command.destroy()
    assert reaction._check_reaction_event(event)
    from pallas.core.platform.message_runtime.matcher_adapter import accepts_event

    monkeypatch.setattr(reaction.plugin_config, "enable_auto_reply_on_reaction", True)
    monkeypatch.setattr(reaction, "sent_reactions", {"11": {7: 1}})
    assert not accepts_event(reaction.auto_reaction_add, event)
    event.self_id = 44
    assert not accepts_event(reaction.auto_reaction_add, event)
    event.likes = [{"emoji_id": None}]
    assert not accepts_event(reaction.auto_reaction_add, event)
    event.likes = [{"emoji_id": "66"}]
    assert accepts_event(reaction.auto_reaction_add, event)
    event.user_id = "22"
    assert not accepts_event(reaction.auto_reaction_add, event)
    assert not reaction._check_reaction_event(event)
    event.notice_type = "reaction"
    event.sub_type = "add"
    event.operator_id = 22
    assert not reaction._check_reaction_event(event)
    event.operator_id = 33
    assert reaction._check_reaction_event(event)


def test_reaction_burst_reserves_per_bot_until_send_finishes(monkeypatch):
    from unittest.mock import AsyncMock
    from packages.repeater import emoji_reaction as reaction

    monkeypatch.setattr(reaction, "sent_reactions", {})
    monkeypatch.setattr(reaction, "_maybe_feedback_emoji_fit", lambda *a, **kw: None)

    async def burst():
        event = SimpleNamespace(message_id=-7, group_id=1)
        bots = [
            SimpleNamespace(
                self_id=i, get_version_info=AsyncMock(return_value={"app_name": "LLOneBot"}), call_api=AsyncMock()
            )
            for i in (11, 22)
        ]
        bots[0].call_api.side_effect = RuntimeError("offline")
        for bot in bots:
            assert sum(reaction.dispatch_auto_reaction_send(bot, event, "66") for _ in range(500)) == 1
        await asyncio.gather(*reaction._auto_reaction_tasks.values())
        assert not reaction.dispatch_auto_reaction_send(bots[1], event, "66")
        bots[0].call_api.side_effect = None
        assert reaction.dispatch_auto_reaction_send(bots[0], event, "66")
        await asyncio.gather(*reaction._auto_reaction_tasks.values())
        assert [bot.call_api.await_count for bot in bots] == [2, 1]

    asyncio.run(burst())


def test_build_route_index_excludes_private_only_menu_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.ingress import plugin_command_plaintext as commands

    menu = [
        {"trigger_condition": "同意", "trigger_scene": "私聊"},
        {"trigger_condition": "牛牛审批", "trigger_scene": "群内"},
        {"trigger_condition": "新人入群", "trigger_scene": "自动"},
        {"trigger_condition": "群内 @牛牛 发消息", "command_trigger": False},
        {"trigger_condition": "醉酒时 @牛牛 / 牛牛 + 文本", "command_trigger": False},
        {"trigger_condition": "禁言 @成员", "trigger_method": "on_cmd"},
    ]
    monkeypatch.setattr(
        route_index,
        "get_loaded_plugins",
        lambda: [
            _fake_plugin(
                module_name="packages.request_handler",
                menu_data=menu,
            )
        ],
    )

    index = route_index.build_route_index()

    assert "同意" not in index.prefix_to_modules
    assert "同意" not in index.exact_to_modules
    assert index.prefix_to_modules["牛牛审批"] == frozenset({"request_handler"})
    assert commands.extract_command_prefixes_from_menu_data(menu) == ("同意", "牛牛审批", "禁言")
    for word in ("新人入群", "群内", "醉酒时"):
        assert word not in index.prefix_to_modules
        assert word not in index.exact_to_modules


def test_build_route_index_prefers_explicit_command_prefixes_and_exacts(monkeypatch: pytest.MonkeyPatch) -> None:
    plugins = [
        _fake_plugin(
            module_name="packages.chat",
            menu_data=[{"trigger_condition": "@牛牛 / 牛牛 + 文本"}],
        ),
        _fake_plugin(
            module_name="packages.sing",
            menu_data=[{"trigger_condition": "牛牛唱歌 歌曲名 [key=±N]"}],
        ),
        _fake_plugin(
            module_name="pallas.product.service_gateways.connectivity",
            menu_data=[{"trigger_condition": "牛牛连通 / 牛牛网关"}],
        ),
    ]
    plugins[0].metadata.extra["command_prefixes"] = ["牛牛"]
    plugins[1].metadata.extra["command_prefixes"] = ["牛牛唱歌", "牛牛继续唱", "牛牛接着唱", "牛牛点歌"]
    plugins[2].metadata.extra["exact_plaintexts"] = ["牛牛连通", "牛牛网关"]

    monkeypatch.setattr(
        route_index,
        "get_loaded_plugins",
        lambda: plugins,
    )

    index = route_index.build_route_index()

    assert index.prefix_to_modules["牛牛"] == frozenset({"chat"})
    assert index.prefix_to_modules["牛牛唱歌"] == frozenset({"sing"})
    assert index.prefix_to_modules["牛牛点歌"] == frozenset({"sing"})
    assert index.exact_to_modules["牛牛连通"] == frozenset({"connectivity"})
    assert index.exact_to_modules["牛牛网关"] == frozenset({"connectivity"})


def test_skland_prefix_boundaries_route_bare_commands_and_spaced_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _fake_plugin(module_name="nonebot_plugin_skland")
    plugin.metadata.extra.update({
        "command_prefixes": ["ef", "zmd", "终末地签到"],
        "command_prefix_boundaries": ["ef", "zmd", "终末地签到"],
    })
    plugin.matcher = [object()]
    monkeypatch.setattr(
        route_index,
        "collect_command_words_for_matcher",
        lambda _matcher: ("ef", "zmd", "终末地签到"),
    )
    monkeypatch.setattr(route_index, "get_loaded_plugins", lambda: [plugin])

    for text in ("ef", "ef -r 1", "zmd", "zmd 123", "终末地签到 -r 1"):
        resolution = route_index.resolve_message_route(text)
        assert resolution.index_hit
        assert resolution.matched_modules == frozenset({"nonebot_plugin_skland"})

    for text in ("eff", "zmd终末地", "终末地签到活动"):
        resolution = route_index.resolve_message_route(text)
        assert not resolution.index_hit
        assert not resolution.matched_modules


def test_boundary_declaration_is_not_itself_a_route_and_does_not_hide_other_plugin_prefixes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boundary_plugin = _fake_plugin(module_name="boundary")
    boundary_plugin.metadata.extra.update({
        "command_prefixes": ["ef"],
        "command_prefix_boundaries": ["ef"],
    })
    boundary_plugin.matcher = []
    matcher_plugin = _fake_plugin(module_name="matcher")
    matcher_plugin.matcher = [object()]
    monkeypatch.setattr(
        route_index,
        "collect_command_words_for_matcher",
        lambda _matcher: ("ef",),
    )
    monkeypatch.setattr(route_index, "get_loaded_plugins", lambda: [boundary_plugin, matcher_plugin])

    index = route_index.build_route_index()
    assert index.prefix_to_modules["ef"] == frozenset({"matcher"})
    assert index.boundary_prefix_to_modules["ef"] == frozenset({"boundary"})

    resolution = route_index.resolve_message_route("eff")
    assert resolution.index_hit
    assert resolution.matched_modules == frozenset({"matcher"})


def test_boundary_only_metadata_does_not_create_a_route(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _fake_plugin(module_name="boundary-only")
    plugin.metadata.extra["command_prefix_boundaries"] = ["ef"]
    monkeypatch.setattr(route_index, "get_loaded_plugins", lambda: [plugin])

    resolution = route_index.resolve_message_route("ef")

    assert not resolution.index_hit
    assert not resolution.matched_modules


def test_greeting_exact_wake_words_are_indexed(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = SimpleNamespace(
        module=SimpleNamespace(__name__="packages.greeting"),
        metadata=greeting.__plugin_meta__,
    )
    monkeypatch.setattr(route_index, "get_loaded_plugins", lambda: [plugin])

    index = route_index.build_route_index()

    assert index.exact_to_modules["牛牛"] == frozenset({"greeting"})
    assert index.exact_to_modules["帕拉斯"] == frozenset({"greeting"})


def test_build_route_index_supports_multiple_explicit_plugin_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    plugins = [
        _fake_plugin(module_name="pallas_plugin_draw", menu_data=[{"trigger_condition": "牛牛画画 …"}]),
        _fake_plugin(module_name="packages.help", menu_data=[{"trigger_condition": "牛牛帮助 〈插件名〉"}]),
        _fake_plugin(module_name="pallas_plugin_bot_status", menu_data=[{"trigger_condition": "牛牛报数 / 牛牛出列"}]),
        _fake_plugin(module_name="packages.roulette", menu_data=[{"trigger_condition": "牛牛轮盘"}]),
    ]
    plugins[0].metadata.extra["command_prefixes"] = ["牛牛画画"]
    plugins[1].metadata.extra["command_prefixes"] = ["牛牛帮助", "牛牛开启", "牛牛关闭"]
    plugins[2].metadata.extra["exact_plaintexts"] = ["牛牛在吗", "测试邮件", "牛牛报数", "牛牛出列"]
    plugins[3].metadata.extra["exact_plaintexts"] = ["牛牛轮盘", "牛牛开枪"]
    plugins[3].metadata.extra["command_prefixes"] = ["牛牛救一下", "牛牛补一枪"]
    plugins[3].metadata.extra["ingress_route"] = {
        "passive": True,
        "required_bot_capability": "group_admin",
    }

    monkeypatch.setattr(route_index, "get_loaded_plugins", lambda: plugins)

    index = route_index.build_route_index()

    assert index.prefix_to_modules["牛牛画画"] == frozenset({"draw"})
    assert index.prefix_to_modules["牛牛帮助"] == frozenset({"help"})
    assert index.prefix_to_modules["牛牛救一下"] == frozenset({"roulette"})
    assert index.exact_to_modules["牛牛报数"] == frozenset({"bot_status"})
    assert index.exact_to_modules["牛牛轮盘"] == frozenset({"roulette"})
    assert index.required_bot_capabilities == {"roulette": "group_admin"}


def test_resolve_message_route_prefix_and_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = route_index.RouteIndexSnapshot(
        prefix_to_modules={"牛牛帮助": frozenset({"help"})},
        exact_to_modules={"牛牛轮盘": frozenset({"roulette"})},
        regex_entries=(("duel", re.compile(r"^八角笼牛$")),),
        always_run_modules=frozenset(),
        passive_modules=frozenset({"repeater"}),
        indexed_modules=frozenset({"help", "roulette", "duel"}),
    )
    monkeypatch.setattr(route_index, "get_route_index", lambda: snapshot)

    resolution = route_index.resolve_message_route("牛牛帮助 复读")
    assert resolution.index_hit is True
    assert resolution.matched_modules == frozenset({"help"})

    resolution = route_index.resolve_message_route("牛牛轮盘")
    assert resolution.matched_modules == frozenset({"roulette"})

    resolution = route_index.resolve_message_route("八角笼牛")
    assert resolution.matched_modules == frozenset({"duel"})


def test_resolve_message_route_hits_custom_sing_speaker_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """音频映射自定义前缀须进入 route index，否则「一歌唱歌」会被当成闲聊丢掉。"""
    plugins = [
        _fake_plugin(
            module_name="pallas_plugin_sing",
            menu_data=[{"trigger_condition": "牛牛唱歌 歌曲名 [key=±N]"}],
        ),
        _fake_plugin(
            module_name="packages.repeater",
            ingress_route={"passive": True},
        ),
    ]
    plugins[0].metadata.extra["command_prefixes"] = [
        "牛牛唱歌",
        "一歌唱歌",
        "一歌点歌",
    ]
    monkeypatch.setattr(route_index, "get_loaded_plugins", lambda: plugins)
    route_index.clear_route_index_cache()

    index = route_index.build_route_index()
    assert index.prefix_to_modules["一歌唱歌"] == frozenset({"sing"})

    resolution = route_index.resolve_message_route("一歌唱歌 皆大欢喜")
    assert resolution.index_hit is True
    assert "sing" in resolution.matched_modules

    miss = route_index.resolve_message_route("一歌随便聊")
    assert miss.index_hit is False


def test_event_command_traffic_uses_index_before_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    event = MagicMock()
    event.get_plaintext.return_value = "今天天气不错"
    resolution = route_index.RouteResolution(frozenset(), False)

    monkeypatch.setattr(activation, "route_index_strict", lambda: False)
    monkeypatch.setattr(activation, "legacy_command_traffic", lambda _plain, **_kwargs: False)

    assert activation.event_command_traffic(event, {}, resolution=resolution) is False

    resolution = route_index.RouteResolution(frozenset({"help"}), True)
    assert activation.event_command_traffic(event, {}, resolution=resolution) is True


def test_group_legacy_command_traffic_does_not_use_global_command_trie(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        activation.TrieRule.prefix,
        "longest_prefix",
        lambda _plain: SimpleNamespace(key="同意"),
    )
    monkeypatch.setattr(activation, "is_group_plugin_command_plaintext", lambda _plain: False)

    assert activation.legacy_command_traffic("同意", group_only=True) is False
    assert activation.legacy_command_traffic("同意") is True


def test_select_priority_matchers_filters_chatter_by_index(monkeypatch: pytest.MonkeyPatch) -> None:
    class Command(_PassiveMatcher):
        __pallas_plaintext_prefilter__ = staticmethod(lambda text: text.strip().startswith("牛牛决斗"))

    class Broken(_PassiveMatcher):
        __pallas_plaintext_prefilter__ = staticmethod(lambda text: 1 / 0)

    monkeypatch.setattr(activation, "route_index_enabled", lambda: True)
    monkeypatch.setattr(activation, "matcher_is_command_only", lambda matcher: matcher is _CommandMatcher)

    snapshot = route_index.RouteIndexSnapshot(
        prefix_to_modules={"牛牛帮助": frozenset({"help"})},
        exact_to_modules={},
        regex_entries=(),
        always_run_modules=frozenset(),
        passive_modules=frozenset({"repeater"}),
        indexed_modules=frozenset({"help", "duel"}),
    )
    monkeypatch.setattr(activation, "get_route_index", lambda: snapshot)

    resolution = route_index.RouteResolution(frozenset(), True)
    selected = activation.select_priority_matchers(
        [_CommandMatcher, _PassiveMatcher, _HelpMatcher, _DuelMatcher],
        command_traffic=False,
        resolution=resolution,
    )

    assert _CommandMatcher not in selected
    assert _PassiveMatcher in selected
    assert _HelpMatcher not in selected
    assert _DuelMatcher not in selected

    for text, expected in [("闲聊", [Broken]), (" 牛牛决斗 123 ", [Command, Broken])]:
        event = SimpleNamespace(get_plaintext=lambda: text)
        assert activation.select_priority_matchers(
            [Command, Broken], command_traffic=False, resolution=resolution, event=event
        ) == expected


def test_select_priority_matchers_skips_unrelated_block_matchers_on_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(activation, "route_index_enabled", lambda: True)

    snapshot = route_index.RouteIndexSnapshot(
        prefix_to_modules={"牛牛帮助": frozenset({"help"})},
        exact_to_modules={},
        regex_entries=(),
        always_run_modules=frozenset(),
        passive_modules=frozenset({"repeater"}),
        indexed_modules=frozenset({"help", "duel"}),
    )
    monkeypatch.setattr(activation, "get_route_index", lambda: snapshot)

    resolution = route_index.RouteResolution(frozenset({"help"}), True)
    selected = activation.select_priority_matchers(
        [_PassiveMatcher, _BlockMatcher, _HelpMatcher, _DuelMatcher],
        command_traffic=True,
        resolution=resolution,
    )

    assert _PassiveMatcher in selected
    assert _BlockMatcher not in selected
    assert _HelpMatcher in selected
    assert _DuelMatcher not in selected


def test_select_priority_matchers_safe_mode_fallback_without_index_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(activation, "route_index_enabled", lambda: True)
    monkeypatch.setattr(activation, "route_index_strict", lambda: False)
    monkeypatch.setattr(activation, "matcher_is_command_only", lambda matcher: matcher is _CommandMatcher)

    resolution = route_index.RouteResolution(frozenset(), False)
    pool = [_CommandMatcher, _PassiveMatcher]
    selected = activation.select_priority_matchers(pool, command_traffic=True, resolution=resolution)
    assert selected == pool

    monkeypatch.setattr(activation, "route_index_strict", lambda: pytest.fail("闲聊不应读取命令回退策略"))
    selected = activation.select_priority_matchers(pool, command_traffic=False, resolution=resolution)
    assert _CommandMatcher not in selected
    assert _PassiveMatcher in selected
