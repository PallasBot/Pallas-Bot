from pallas.core.platform.bot_runtime.plugin_matrix import (
    BUNDLED_PLAY_PLUGIN_NAMES,
    CORE_PLUGIN_NAMES,
    EXTRA_PACKAGE_MODULES,
    EXTRA_PLUGIN_NAMES,
    extra_package_for_plugin,
    installed_extra_plugin_modules,
    is_bundled_play_plugin,
    is_core_plugin,
    is_extra_plugin,
    official_extension_description,
    official_extension_display_name,
    official_extension_visuals,
    should_load_bundled_plugin,
    uv_extra_for_plugin,
)


def test_core_plugins_include_repeater_and_help():
    assert "pb_core" in CORE_PLUGIN_NAMES
    assert "repeater" in CORE_PLUGIN_NAMES
    assert "llm_chat" in CORE_PLUGIN_NAMES
    assert "help" in CORE_PLUGIN_NAMES
    assert "pb_webui" in CORE_PLUGIN_NAMES
    assert "pb_stats" in CORE_PLUGIN_NAMES


def test_bundled_play_plugins_include_fun_games():
    assert "drink" in BUNDLED_PLAY_PLUGIN_NAMES
    assert "greeting" in BUNDLED_PLAY_PLUGIN_NAMES
    assert "roulette" in BUNDLED_PLAY_PLUGIN_NAMES
    assert "take_name" in BUNDLED_PLAY_PLUGIN_NAMES
    assert "drink" not in CORE_PLUGIN_NAMES
    assert "greeting" not in CORE_PLUGIN_NAMES
    assert "roulette" not in CORE_PLUGIN_NAMES
    assert "take_name" not in CORE_PLUGIN_NAMES


def test_extra_plugins_include_duel_and_maa():
    assert "duel" in EXTRA_PLUGIN_NAMES
    assert "maa" in EXTRA_PLUGIN_NAMES
    assert "draw" in EXTRA_PLUGIN_NAMES
    assert "bot_status" in EXTRA_PLUGIN_NAMES
    assert "pb_protocol" in EXTRA_PLUGIN_NAMES
    assert "relogin_bot" in EXTRA_PLUGIN_NAMES


def test_core_excludes_migrated_plugins():
    assert "llm_chat" not in EXTRA_PLUGIN_NAMES
    assert "community_stats" not in CORE_PLUGIN_NAMES
    assert "community_stats" not in EXTRA_PLUGIN_NAMES
    assert "pb_protocol" not in CORE_PLUGIN_NAMES
    assert "relogin_bot" not in CORE_PLUGIN_NAMES
    assert "block" not in CORE_PLUGIN_NAMES
    assert "callback" not in CORE_PLUGIN_NAMES
    assert "ingress_gate" not in CORE_PLUGIN_NAMES
    assert "bot_status" not in CORE_PLUGIN_NAMES
    assert "duel" not in CORE_PLUGIN_NAMES
    assert "connectivity" not in CORE_PLUGIN_NAMES
    assert "pb_webui" in CORE_PLUGIN_NAMES


def test_core_and_extra_disjoint():
    assert CORE_PLUGIN_NAMES.isdisjoint(EXTRA_PLUGIN_NAMES)
    assert CORE_PLUGIN_NAMES.isdisjoint(BUNDLED_PLAY_PLUGIN_NAMES)
    assert BUNDLED_PLAY_PLUGIN_NAMES.isdisjoint(EXTRA_PLUGIN_NAMES)


def test_extra_package_mapping():
    assert extra_package_for_plugin("duel") == "pallas-plugin-duel"
    assert extra_package_for_plugin("pb_protocol") == "pallas-plugin-protocol"
    assert extra_package_for_plugin("pallas_protocol") == "pallas-plugin-protocol"
    assert extra_package_for_plugin("chat") is None
    assert extra_package_for_plugin("sing") == "pallas-plugin-ai-media"
    assert extra_package_for_plugin("tts") == "pallas-plugin-ai-media"
    assert extra_package_for_plugin("bot_status") == "pallas-plugin-bot-status"
    assert uv_extra_for_plugin("duel") == "plugins-duel"
    assert uv_extra_for_plugin("bot_status") == "plugins-bot-status"


def test_should_load_bundled_plugin_slim_mode():
    assert should_load_bundled_plugin("repeater", load_bundled_extra=False) is True
    assert should_load_bundled_plugin("llm_chat", load_bundled_extra=False) is True
    assert should_load_bundled_plugin("pb_stats", load_bundled_extra=False) is True
    assert should_load_bundled_plugin("drink", load_bundled_extra=False) is True
    assert should_load_bundled_plugin("roulette", load_bundled_extra=False) is True
    assert should_load_bundled_plugin("duel", load_bundled_extra=False) is False
    assert should_load_bundled_plugin("duel", load_bundled_extra=True) is True
    assert should_load_bundled_plugin("pb_protocol", load_bundled_extra=False) is False
    assert should_load_bundled_plugin("pallas_protocol", load_bundled_extra=False) is False


def test_slim_core_supports_persona_without_extras():
    """G1：无扩展包时 core 含 repeater + llm_chat，不含 duel/maa；玩法插件仍默认加载。"""
    for name in ("repeater", "llm_chat", "help", "pb_webui"):
        assert should_load_bundled_plugin(name, load_bundled_extra=False) is True
    for name in ("drink", "greeting", "roulette", "take_name"):
        assert should_load_bundled_plugin(name, load_bundled_extra=False) is True
    for name in ("duel", "maa", "draw", "pb_protocol"):
        assert should_load_bundled_plugin(name, load_bundled_extra=False) is False


def test_should_load_bundled_plugin_auto_mode(monkeypatch):
    monkeypatch.setattr(
        "pallas.core.platform.bot_runtime.plugin_matrix.pip_extra_installed_for_plugin",
        lambda name: name == "duel",
    )
    assert should_load_bundled_plugin("duel", load_bundled_extra="auto") is False
    assert should_load_bundled_plugin("draw", load_bundled_extra="auto") is True


def test_protocol_extension_status_hides_public_install_hints(monkeypatch):
    from pallas.core.platform.bot_runtime import plugin_matrix

    monkeypatch.setattr(plugin_matrix, "protocol_plugin_loaded", lambda: False)

    row = plugin_matrix.protocol_extension_status()
    assert row["installed"] is False
    assert row["package"] == "pallas-plugin-protocol"
    assert row["install_cli"] is None
    assert row["repository_url"] is None
    assert row["activation_policy"] == "full-restart"


def test_protocol_extension_status_keeps_dynamic_loaded_state(monkeypatch):
    from pallas.core.platform.bot_runtime import plugin_matrix

    monkeypatch.setattr(plugin_matrix, "protocol_plugin_loaded", lambda: True)

    row = plugin_matrix.protocol_extension_status()

    assert row["installed"] is True
    assert row["package"] == "pallas-plugin-protocol"
    assert row["install_cli"] is None
    assert row["repository_url"] is None


def test_retired_protocol_modules_remain_runtime_discoverable(monkeypatch):
    from pallas.core.platform.bot_runtime import plugin_matrix

    modules = {
        "pallas_plugin_protocol",
        "pallas_plugin_relogin_bot",
        "pallas_plugin_relogin_forward",
    }
    monkeypatch.setattr(plugin_matrix, "pip_module_installed", lambda module: module in modules)

    assert set(plugin_matrix.installed_extra_plugin_modules()) == modules


def test_is_core_and_extra_helpers():
    assert is_core_plugin("repeater")
    assert is_core_plugin("pb_stats")
    assert not is_core_plugin("duel")
    assert not is_core_plugin("drink")
    assert is_bundled_play_plugin("drink")
    assert is_bundled_play_plugin("roulette")
    assert not is_bundled_play_plugin("repeater")
    assert is_extra_plugin("draw")
    assert not is_extra_plugin("help")
    assert not is_extra_plugin("community_stats")


def test_installed_extra_plugin_modules_includes_both_maa_entrypoints(monkeypatch):
    monkeypatch.setattr(
        "pallas.core.platform.bot_runtime.plugin_matrix.pip_module_installed",
        lambda mod: mod in {"pallas_plugin_maa", "pallas_plugin_maa_hub"},
    )
    modules = installed_extra_plugin_modules()
    assert "pallas_plugin_maa_hub" in modules
    assert "pallas_plugin_maa" in modules


def test_community_stats_canonical_alias():
    from pallas.core.platform.bot_runtime.plugin_package_aliases import canonical_plugin_package

    assert canonical_plugin_package("community_stats") == "pb_stats"
    assert canonical_plugin_package("ollama") == "llm_chat"
    assert canonical_plugin_package("pallas_plugin_llm_chat") == "llm_chat"
    assert canonical_plugin_package("pallas_plugin_draw") == "draw"
    assert is_core_plugin("community_stats")
    assert is_core_plugin("ollama")

    expected_pip_aliases = {
        "pallas_plugin_protocol": "pb_protocol",
        "pallas_plugin_relogin_bot": "relogin_bot",
        "pallas_plugin_relogin_forward": "relogin_forward",
        "pallas_plugin_duel": "duel",
        "pallas_plugin_who_is_spy": "who_is_spy",
        "pallas_plugin_dream": "dream",
        "pallas_plugin_maa": "maa",
        "pallas_plugin_maa_hub": "maa_hub",
        "pallas_plugin_draw": "draw",
        "pallas_plugin_sing": "sing",
        "pallas_plugin_tts": "tts",
        "pallas_plugin_bot_status": "bot_status",
    }
    all_modules = {mod for modules in EXTRA_PACKAGE_MODULES.values() for mod in modules}
    for mod, canonical in expected_pip_aliases.items():
        assert mod in all_modules
        assert canonical_plugin_package(mod) == canonical


def test_official_extension_description_prefers_readme_summary():
    assert official_extension_description("pallas-plugin-draw") == (
        "跟牛牛说想画什么，它就会按你的描述画一张；带张参考图，还能让它照着改。"
    )


def test_retired_protocol_extension_falls_back_to_static_description():
    """已下架的协议端插件不再有 README，描述回退到静态表。"""
    assert official_extension_description("pallas-plugin-protocol") == (
        "协议端管理（NapCat / SnowLuma）与牛牛重新上号。"
    )


def test_official_extension_description_falls_back_for_multi_plugin_package():
    assert official_extension_description("pallas-plugin-ai-media") == ("牛牛唱歌（翻唱 / 点歌）与牛牛说（TTS）。")


def test_official_extension_display_name_uses_chinese_titles():
    assert official_extension_display_name("pallas-plugin-maa") == "MAA 远控"
    assert official_extension_display_name("pallas-plugin-ai-media") == "牛牛唱歌 / 牛牛说"
    assert official_extension_display_name("pallas-plugin-unknown") == "unknown"


def test_official_extension_visuals_use_official_repo_assets() -> None:
    visuals = official_extension_visuals("pallas-plugin-draw")
    assert visuals["avatar"] is None
    assert visuals["icon"] == visuals["cover"]
    assert visuals["cover"] == "https://raw.githubusercontent.com/PallasBot/Plugin-Draw/main/assets/brand-avatar.png"


def test_discover_installed_nonebot_plugin_modules_lists_all_toplevel() -> None:
    from pallas.core.platform.bot_runtime.plugin_matrix import discover_installed_nonebot_plugin_modules

    mods = discover_installed_nonebot_plugin_modules()
    # 结果都是 nonebot_plugin_* 顶层模块
    assert all(m.startswith("nonebot_plugin_") and "." not in m for m in mods)
    assert len(mods) == len(set(mods))


def test_discover_installed_nonebot_plugin_modules_respects_skip() -> None:
    from pallas.core.platform.bot_runtime.plugin_matrix import discover_installed_nonebot_plugin_modules

    all_mods = discover_installed_nonebot_plugin_modules()
    if not all_mods:
        return  # 无第三方插件时跳过
    first = all_mods[0]
    filtered = discover_installed_nonebot_plugin_modules(skip={first})
    assert first not in filtered
