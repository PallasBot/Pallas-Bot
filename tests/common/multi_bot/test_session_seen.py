from __future__ import annotations

from pallas.core.platform.multi_bot import fleet as fleet_mod
from pallas.core.platform.multi_bot import session_seen as mod


def test_unified_session_seen_from_fleet_memory(monkeypatch):
    monkeypatch.setattr(fleet_mod, "get_enabled_protocol_bot_ids", lambda: frozenset({999}))
    fleet_mod.invalidate_fleet_bot_cache()
    fleet_mod._session_connected.clear()
    fleet_mod.note_fleet_bot_session_connected(999)

    assert mod.get_session_seen_bot_ids() == frozenset({999})
    fleet_mod._session_connected.clear()


def test_session_seen_intersects_enabled_protocol(monkeypatch):
    monkeypatch.setattr(fleet_mod, "get_enabled_protocol_bot_ids", lambda: frozenset({100}))
    fleet_mod._session_connected.clear()
    fleet_mod.note_fleet_bot_session_connected(100)
    fleet_mod.note_fleet_bot_session_connected(200)

    assert mod.get_session_seen_bot_ids() == frozenset({100})
    fleet_mod._session_connected.clear()
