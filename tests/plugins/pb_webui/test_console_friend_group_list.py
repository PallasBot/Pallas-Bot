from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from packages.pb_webui import extended_api as mod


def test_console_bot_connection_meta_from_local_bot(monkeypatch) -> None:
    bot = SimpleNamespace(self_id="10001", adapter=SimpleNamespace(get_name=lambda: "OneBot V11"))
    monkeypatch.setattr("packages.pb_webui.social_api.get_bots", lambda: {"conn-10001": bot})
    monkeypatch.setattr("packages.pb_webui.social_api._is_onebot_v11_bot", lambda _bot: True)

    conn, adapter = mod._console_bot_connection_meta(10001)
    assert conn == "conn-10001"
    assert adapter == "OneBot V11"


def test_console_bot_connection_meta_not_connected_locally(monkeypatch) -> None:
    monkeypatch.setattr("packages.pb_webui.social_api.get_bots", dict)
    with pytest.raises(HTTPException) as exc:
        mod._console_bot_connection_meta(10001)
    assert exc.value.status_code == 404


def test_parse_friend_list_raw_truncates() -> None:
    raw = [{"user_id": i, "nickname": str(i)} for i in range(1, 5)]
    friends, err, truncated = mod._parse_friend_list_raw(raw, limit=2)
    assert err is None
    assert truncated is True
    assert len(friends) == 2
