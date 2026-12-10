from __future__ import annotations

from types import SimpleNamespace

from pallas.core.platform.ingress.plugin_command_plaintext import (
    clear_plugin_command_plaintext_cache,
    extract_command_prefixes_from_menu_data,
    is_group_plugin_command_plaintext,
    is_plugin_command_plaintext,
)


def test_extract_command_prefixes_from_menu_data_skips_chat_like_trigger() -> None:
    menu_data = [
        {"trigger_condition": "@牛牛 / 牛牛 + 文本"},
        {"trigger_condition": "牛牛唱歌 歌曲名 [key=±N]"},
        {"trigger_condition": "牛牛继续唱 / 牛牛接着唱"},
        {"trigger_condition": "决斗事件重载"},
    ]

    prefixes = extract_command_prefixes_from_menu_data(menu_data)

    assert "牛牛" not in prefixes
    assert "牛牛唱歌" in prefixes
    assert "牛牛继续唱" in prefixes
    assert "牛牛接着唱" in prefixes
    assert "决斗事件重载" in prefixes


def test_extract_command_prefixes_keeps_command_before_plus_args() -> None:
    menu_data = [
        {"trigger_condition": "牛牛表情列表 / 表情包制作"},
        {"trigger_condition": "牛牛表情搜索 + 关键词"},
        {"trigger_condition": "牛牛表情详情 + 关键词"},
        {"trigger_condition": "牛牛表情推荐 + 意图"},
        {"trigger_condition": "牛牛表情 + 关键词 + 图片/文字"},
        {"trigger_condition": "牛牛拉黑 / 牛牛屏蔽 / 牛牛解禁 + QQ 或 @"},
    ]

    prefixes = extract_command_prefixes_from_menu_data(menu_data)

    assert "牛牛表情列表" in prefixes
    assert "表情包制作" in prefixes
    assert "牛牛表情搜索" in prefixes
    assert "牛牛表情详情" in prefixes
    assert "牛牛表情推荐" in prefixes
    assert "牛牛表情" in prefixes
    assert "牛牛拉黑" in prefixes
    assert "牛牛屏蔽" in prefixes
    assert "牛牛解禁" in prefixes
    assert "文字" not in prefixes
    assert "关键词" not in prefixes
    assert "牛牛" not in prefixes


def test_group_command_prefixes_exclude_private_only_menu_rows() -> None:
    menu_data = [
        {"trigger_condition": "同意", "trigger_scene": "私聊"},
        {"trigger_condition": "牛牛帮助", "trigger_scene": "群内"},
        {"trigger_condition": "牛牛状态", "trigger_scene": "群内或私聊"},
        {"trigger_condition": "牛牛版本"},
    ]

    assert "同意" in extract_command_prefixes_from_menu_data(menu_data)
    assert extract_command_prefixes_from_menu_data(menu_data, scene="group") == (
        "牛牛帮助",
        "牛牛状态",
        "牛牛版本",
    )


def test_group_command_plaintext_excludes_private_only_menu_rows(monkeypatch) -> None:
    fake_plugins = [
        SimpleNamespace(
            metadata=SimpleNamespace(
                extra={
                    "menu_data": [
                        {"trigger_condition": "同意", "trigger_scene": "私聊"},
                        {"trigger_condition": "牛牛帮助", "trigger_scene": "群内"},
                    ]
                }
            )
        )
    ]
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.get_loaded_plugins",
        lambda: fake_plugins,
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.TrieRule.prefix.longest_prefix",
        lambda text: SimpleNamespace(key="同意") if text == "同意" else None,
    )
    clear_plugin_command_plaintext_cache()

    assert not is_group_plugin_command_plaintext("同意")
    assert is_plugin_command_plaintext("同意")
    assert is_group_plugin_command_plaintext("牛牛帮助")


def test_is_plugin_command_plaintext_uses_trie_and_menu_prefixes(monkeypatch) -> None:
    fake_plugins = [
        SimpleNamespace(
            metadata=SimpleNamespace(
                extra={
                    "menu_data": [
                        {"trigger_condition": "牛牛唱歌 歌曲名 [key=±N]"},
                        {"trigger_condition": "牛牛点歌 歌曲名"},
                        {"trigger_condition": "牛牛MAA状态"},
                    ]
                }
            )
        )
    ]
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.get_loaded_plugins",
        lambda: fake_plugins,
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.TrieRule.prefix.longest_prefix",
        lambda text: SimpleNamespace(key="牛牛画画") if text.startswith("牛牛画画") else None,
    )
    clear_plugin_command_plaintext_cache()

    assert is_plugin_command_plaintext("牛牛画画")
    assert is_plugin_command_plaintext("牛牛唱歌 海阔天空")
    assert is_plugin_command_plaintext("牛牛点歌 晴天")
    assert is_plugin_command_plaintext("牛牛MAA状态")
    assert not is_plugin_command_plaintext("牛牛 今天吃什么")


def test_is_plugin_command_plaintext_uses_explicit_command_prefixes(monkeypatch) -> None:
    fake_plugins = [
        SimpleNamespace(
            metadata=SimpleNamespace(
                extra={
                    "command_prefixes": ["一歌唱歌", "一歌点歌"],
                    "menu_data": [
                        {"trigger_condition": "牛牛唱歌 歌曲名 [key=±N]"},
                    ],
                }
            )
        )
    ]
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.get_loaded_plugins",
        lambda: fake_plugins,
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.TrieRule.prefix.longest_prefix",
        lambda _text: None,
    )
    clear_plugin_command_plaintext_cache()

    assert is_plugin_command_plaintext("一歌唱歌 皆大欢喜")
    assert is_plugin_command_plaintext("一歌点歌")
    assert is_plugin_command_plaintext("牛牛唱歌 海阔天空")
    assert not is_plugin_command_plaintext("一歌随便聊")


def test_group_plugin_command_plaintext_respects_declared_prefix_boundaries(monkeypatch) -> None:
    fake_plugins = [
        SimpleNamespace(
            metadata=SimpleNamespace(
                extra={
                    "command_prefixes": ["ef", "zmd", "终末地签到"],
                    "command_prefix_boundaries": ["ef", "zmd", "终末地签到"],
                }
            )
        ),
        SimpleNamespace(metadata=SimpleNamespace(extra={"command_prefixes": ["小助手"]})),
    ]
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.get_loaded_plugins",
        lambda: fake_plugins,
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext._collect_matcher_command_words",
        lambda: ["ef", "zmd", "终末地签到"],
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.TrieRule.prefix.longest_prefix",
        lambda text: SimpleNamespace(key="ef") if text.casefold().startswith("ef") else None,
    )
    clear_plugin_command_plaintext_cache()

    assert is_group_plugin_command_plaintext("ef")
    assert is_group_plugin_command_plaintext("ef -r 1")
    assert not is_group_plugin_command_plaintext("eff")
    assert is_group_plugin_command_plaintext("zmd 123")
    assert not is_group_plugin_command_plaintext("zmd终末地")
    assert is_group_plugin_command_plaintext("终末地签到 -r 1")
    assert not is_group_plugin_command_plaintext("终末地签到活动")
    assert is_group_plugin_command_plaintext("小助手你好")
    assert is_plugin_command_plaintext("ef")
    assert is_plugin_command_plaintext("ef -r 1")
    assert not is_plugin_command_plaintext("eff")
    assert is_plugin_command_plaintext("小助手你好")


def test_unbounded_matcher_prefix_from_another_plugin_survives_boundary_declaration(monkeypatch) -> None:
    boundary_plugin = SimpleNamespace(
        metadata=SimpleNamespace(
            extra={
                "command_prefixes": ["ef"],
                "command_prefix_boundaries": ["ef"],
            }
        ),
        matcher=[],
    )
    matcher_plugin = SimpleNamespace(
        metadata=SimpleNamespace(extra={}),
        matcher=[object()],
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.get_loaded_plugins",
        lambda: [boundary_plugin, matcher_plugin],
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.matcher_command_words.collect_command_words_for_matcher",
        lambda _matcher: ("ef",),
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext._collect_matcher_command_words",
        lambda: [],
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.TrieRule.prefix.longest_prefix",
        lambda _text: None,
    )
    clear_plugin_command_plaintext_cache()

    assert is_group_plugin_command_plaintext("eff")


def test_segmented_onebot_messages_keep_only_text_segment_whitespace(monkeypatch) -> None:
    from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message, MessageSegment
    from nonebot.adapters.onebot.v11.event import Sender

    fake_plugins = [
        SimpleNamespace(
            metadata=SimpleNamespace(
                extra={
                    "command_prefixes": ["ef"],
                    "command_prefix_boundaries": ["ef"],
                }
            )
        )
    ]
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.get_loaded_plugins",
        lambda: fake_plugins,
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.TrieRule.prefix.longest_prefix",
        lambda _text: None,
    )
    clear_plugin_command_plaintext_cache()

    def event(message: Message) -> GroupMessageEvent:
        return GroupMessageEvent(
            time=1,
            self_id=1,
            post_type="message",
            sub_type="normal",
            user_id=123,
            message_type="group",
            message_id=1,
            message=message,
            original_message=message,
            raw_message="",
            font=0,
            sender=Sender(user_id=123, nickname="test"),
            group_id=456,
        )

    image_separated = event(
        Message(
            [
                MessageSegment.text("ef"),
                MessageSegment.image("https://example.com/image.png"),
                MessageSegment.text("-r 1"),
            ]
        )
    )
    whitespace_separated_at = event(
        Message(
            [
                MessageSegment.text("ef "),
                MessageSegment.at("123"),
                MessageSegment.text(" -r 1"),
            ]
        )
    )
    adjacent_at = event(
        Message(
            [
                MessageSegment.text("ef"),
                MessageSegment.at("123"),
                MessageSegment.text("-r 1"),
            ]
        )
    )

    assert image_separated.get_plaintext() == "ef-r 1"
    assert not is_group_plugin_command_plaintext(image_separated.get_plaintext())
    assert whitespace_separated_at.get_plaintext() == "ef  -r 1"
    assert is_group_plugin_command_plaintext(whitespace_separated_at.get_plaintext())
    assert adjacent_at.get_plaintext() == "ef-r 1"
    assert not is_group_plugin_command_plaintext(adjacent_at.get_plaintext())


def test_is_plugin_command_plaintext_builds_plugin_prefix_cache_once(monkeypatch) -> None:
    fake_plugins = [
        SimpleNamespace(
            metadata=SimpleNamespace(
                extra={
                    "menu_data": [
                        {"trigger_condition": "牛牛唱歌 歌曲名 [key=±N]"},
                    ]
                }
            )
        )
    ]
    load_count = 0

    def fake_loaded_plugins():
        nonlocal load_count
        load_count += 1
        return fake_plugins

    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.get_loaded_plugins",
        fake_loaded_plugins,
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.plugin_command_plaintext.TrieRule.prefix.longest_prefix",
        lambda _text: None,
    )
    clear_plugin_command_plaintext_cache()

    assert is_plugin_command_plaintext("牛牛唱歌 海阔天空")
    assert is_plugin_command_plaintext("牛牛唱歌 晴天")
    assert load_count == 1
