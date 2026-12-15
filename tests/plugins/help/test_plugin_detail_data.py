from types import SimpleNamespace

from packages.help.markdown_generator import HelpMarkdownIssue
from packages.help.plugin_detail_data import (
    build_function_detail_data,
    build_plugin_detail_data,
    command_match_tokens,
    find_help_keyword_example,
    function_keyword_candidates,
    normalize_plugin_usage_text,
    search_command_help_targets,
)


def test_normalize_plugin_usage_text_numbered() -> None:
    raw = "1. 牛牛帮助 — 总览\n2. 牛牛帮助 1 — 详情"
    out = normalize_plugin_usage_text(raw)
    assert out.startswith("1. ")
    assert "2. " in out


def test_normalize_plugin_usage_text_dot_separator() -> None:
    out = normalize_plugin_usage_text("牛牛帮助 · 牛牛帮助 1 · 牛牛开启")
    assert out.splitlines()[0].startswith("1. ")
    assert len(out.splitlines()) == 3


def _make_plugin(name: str, menu_data: list[dict], *, display: str | None = None):
    return SimpleNamespace(
        name=name,
        metadata=SimpleNamespace(name=display or name, extra={"menu_data": menu_data}),
    )


def test_command_match_tokens_splits_alternatives_and_drops_placeholders() -> None:
    tokens = command_match_tokens({"func": "牛牛喝酒", "trigger_condition": "牛牛喝酒 / 牛牛干杯 / 牛牛继续喝"})
    assert tokens == ["牛牛喝酒", "牛牛喝酒", "牛牛干杯", "牛牛继续喝"]

    placeholder = command_match_tokens({"func": "牛牛拉黑", "trigger_condition": "牛牛拉黑 / 牛牛屏蔽 + QQ 或 @"})
    assert placeholder == ["牛牛拉黑", "牛牛拉黑", "牛牛屏蔽"]

    bracketed = command_match_tokens({"func": "同意好友", "trigger_condition": "同意好友 <QQ号>"})
    assert bracketed == ["同意好友"]


def test_search_command_help_targets_exact_by_func() -> None:
    plugins = [
        _make_plugin(
            "drink",
            [{"func": "牛牛喝酒", "trigger_condition": "牛牛喝酒 / 牛牛干杯"}],
            display="喝酒",
        )
    ]
    targets = search_command_help_targets("牛牛喝酒", plugins)
    assert len(targets) == 1
    assert targets[0].plugin_name == "drink"
    assert targets[0].func_name == "牛牛喝酒"
    assert targets[0].plugin_display == "喝酒"


def test_search_command_help_targets_matches_trigger_alias() -> None:
    plugins = [_make_plugin("drink", [{"func": "牛牛喝酒", "trigger_condition": "牛牛喝酒 / 牛牛干杯"}])]
    targets = search_command_help_targets("牛牛干杯", plugins)
    assert len(targets) == 1
    assert targets[0].func_name == "牛牛喝酒"


def test_search_command_help_targets_substring_fallback() -> None:
    plugins = [_make_plugin("drink", [{"func": "牛牛喝酒", "trigger_condition": "牛牛喝酒 / 牛牛干杯"}])]
    targets = search_command_help_targets("喝酒", plugins)
    assert len(targets) == 1
    assert targets[0].func_name == "牛牛喝酒"


def test_search_command_help_targets_exact_beats_substring() -> None:
    plugins = [
        _make_plugin("drink", [{"func": "牛牛喝酒", "trigger_condition": "牛牛喝酒"}]),
        _make_plugin("sober", [{"func": "牛牛喝酒醒酒", "trigger_condition": "牛牛喝酒醒酒"}]),
    ]
    targets = search_command_help_targets("牛牛喝酒", plugins)
    assert [(t.plugin_name, t.func_name) for t in targets] == [("drink", "牛牛喝酒")]


def test_search_command_help_targets_multiple_candidates() -> None:
    plugins = [
        _make_plugin("a", [{"func": "牛牛签到", "trigger_condition": "牛牛签到"}]),
        _make_plugin("b", [{"func": "牛牛签到提醒", "trigger_condition": "牛牛签到提醒"}]),
    ]
    targets = search_command_help_targets("牛牛签到", plugins)
    # 「牛牛签到」对 a 精确、对 b 子串；精确优先只返回 a
    assert [(t.plugin_name, t.func_name) for t in targets] == [("a", "牛牛签到")]

    targets2 = search_command_help_targets("签到", plugins)
    assert {t.plugin_name for t in targets2} == {"a", "b"}


def test_search_command_help_targets_no_match() -> None:
    plugins = [_make_plugin("drink", [{"func": "牛牛喝酒", "trigger_condition": "牛牛喝酒"}])]
    assert search_command_help_targets("不存在的命令", plugins) == []


def test_search_command_help_targets_indices_and_exact_only() -> None:
    plugins = [
        _make_plugin(
            "drink",
            [
                {"func": "牛牛喝酒", "trigger_condition": "牛牛喝酒 / 牛牛干杯"},
                {"func": "牛牛醒酒", "trigger_condition": "牛牛醒一醒"},
            ],
        )
    ]

    targets = search_command_help_targets("牛牛干杯", plugins)
    assert len(targets) == 1
    assert targets[0].plugin_index == 1
    assert targets[0].func_index == 1
    assert search_command_help_targets("喝酒", plugins, exact_only=True) == []


def test_function_keyword_candidates_strip_prefix_and_skip_noise() -> None:
    assert function_keyword_candidates({"func": "参与轮盘", "trigger_condition": "牛牛开枪"}) == [
        "牛牛开枪",
        "开枪",
    ]
    assert function_keyword_candidates({"func": "拉黑", "trigger_condition": "牛牛拉黑 + QQ 或 @"}) == [
        "牛牛拉黑",
        "拉黑",
    ]
    assert function_keyword_candidates({"func": "审批", "trigger_condition": "同意好友 <QQ号>"}) == []


def test_find_help_keyword_example_prefers_short_unique_function_keyword() -> None:
    drink = _make_plugin(
        "drink",
        [{"func": "牛牛喝酒", "trigger_condition": "牛牛喝酒 / 牛牛干杯"}],
        display="牛牛喝酒",
    )
    roulette = _make_plugin(
        "roulette",
        [{"func": "参与轮盘", "trigger_condition": "牛牛开枪"}],
        display="牛牛轮盘",
    )

    example = find_help_keyword_example([drink, roulette], enabled_plugins=[drink, roulette])

    assert example is not None
    assert example.plugin_name == "roulette"
    assert example.plugin_display == "牛牛轮盘"
    assert example.plugin_keyword == "轮盘"
    assert example.function_keyword == "开枪"


def test_find_help_keyword_example_skips_function_conflict_but_keeps_plugin_shorthand() -> None:
    roulette = _make_plugin(
        "roulette",
        [{"func": "牛牛轮盘", "trigger_condition": "牛牛轮盘"}],
        display="牛牛轮盘",
    )

    example = find_help_keyword_example([roulette], enabled_plugins=[roulette])

    assert example is not None
    assert example.plugin_display == "牛牛轮盘"
    assert example.plugin_keyword == "轮盘"
    assert example.function_keyword == ""


def _maa_plugin(name: str, func_names: list[str]) -> SimpleNamespace:
    menu = [{"func": n} for n in func_names]
    return SimpleNamespace(
        name=name,
        metadata=SimpleNamespace(name="MAA 远控", extra={"menu_data": menu}),
    )


def test_build_plugin_detail_data_maa_section_for_full_module_name(monkeypatch) -> None:
    plugin = _maa_plugin("pallas_plugin_maa", ["绑定设备"])
    monkeypatch.setattr("packages.help.plugin_detail_data.find_plugin", lambda _name: plugin)

    data, issue = build_plugin_detail_data("pallas_plugin_maa", plugin_enabled=True)

    assert issue == HelpMarkdownIssue.OK
    assert any(title == "MAA 对接地址" for title, _ in data.extra_sections)


def test_build_plugin_detail_data_no_maa_section_for_other_plugin(monkeypatch) -> None:
    plugin = _make_plugin("drink", [{"func": "牛牛喝酒"}], display="喝酒")
    monkeypatch.setattr("packages.help.plugin_detail_data.find_plugin", lambda _name: plugin)

    data, issue = build_plugin_detail_data("drink", plugin_enabled=True)

    assert issue == HelpMarkdownIssue.OK
    assert not data.extra_sections


def test_build_function_detail_data_maa_section_for_full_module_name(monkeypatch) -> None:
    plugin = _maa_plugin("pallas_plugin_maa", ["绑定设备"])
    monkeypatch.setattr("packages.help.plugin_detail_data.find_plugin", lambda _name: plugin)

    data, issue = build_function_detail_data("pallas_plugin_maa", "绑定设备")

    assert issue == HelpMarkdownIssue.OK
    assert any(title == "MAA 对接地址" for title, _ in data.extra_sections)


def test_build_function_detail_data_no_maa_section_for_other_func(monkeypatch) -> None:
    plugin = _maa_plugin("pallas_plugin_maa", ["其他功能"])
    monkeypatch.setattr("packages.help.plugin_detail_data.find_plugin", lambda _name: plugin)

    data, issue = build_function_detail_data("pallas_plugin_maa", "其他功能")

    assert issue == HelpMarkdownIssue.OK
    assert not data.extra_sections
