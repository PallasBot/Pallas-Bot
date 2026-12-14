from __future__ import annotations

import json

from pallas.core.platform.multi_bot import fleet as mod


def test_load_enabled_account_qq(tmp_path, monkeypatch):
    proto = tmp_path / "pb_protocol"
    proto.mkdir()
    acc = {
        "100": {"qq": "100", "enabled": False},
        "200": {"qq": "200", "enabled": True},
    }
    (proto / "accounts.json").write_text(json.dumps(acc), encoding="utf-8")

    monkeypatch.setattr(mod, "_accounts_path", lambda: proto / "accounts.json")
    mod.invalidate_fleet_bot_cache()
    ids = mod._load_fleet_bot_ids()
    assert 200 in ids
    assert 100 not in ids


def test_get_catalog_bot_ids_uses_connected_roster(monkeypatch):
    import pallas.core.platform.multi_bot.connected_roster as roster_mod

    monkeypatch.setattr(roster_mod, "connected_bot_ids", lambda: {111, 222})
    assert mod.get_catalog_bot_ids() == frozenset({111, 222})
