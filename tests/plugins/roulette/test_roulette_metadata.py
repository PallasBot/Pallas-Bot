from packages.roulette import __plugin_meta__


def test_roulette_metadata_uses_sdk_declarations():
    perms = __plugin_meta__.extra.get("command_permissions") or []
    assert len(perms) >= 1
    assert all(isinstance(p, dict) and p.get("id") for p in perms)
    assert __plugin_meta__.extra.get("reload_policy") == "metadata"


def test_roulette_help_declares_group_admin_requirement():
    menu_data = __plugin_meta__.extra.get("menu_data") or []
    start_item = next(
        item for item in menu_data if item.get("trigger_condition") == "牛牛轮盘 / 牛牛轮盘踢人 / 牛牛轮盘禁言"
    )
    assert "管理员或群主" in start_item["detail_des"]
