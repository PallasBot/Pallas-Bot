from __future__ import annotations

import json
from typing import TYPE_CHECKING

from pallas.core.platform.shard.registry.sync_unified_protocol_ports import (
    resolve_unified_listen_port,
    resolve_unified_ws_host,
    resolve_unified_ws_path,
    sync_accounts_ws_urls_unified,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_resolve_unified_listen_port_from_env(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("PORT=9001\n", encoding="utf-8")
    assert resolve_unified_listen_port(env_path=env_path) == 9001


def test_unified_sync_uses_legacy_ws_settings_but_ignores_shard_port(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "pallas.toml"
    config_path.write_text('[bootstrap]\nport = 8123\nhost = "0.0.0.0"\n', encoding="utf-8")
    env_path = tmp_path / ".env"
    env_path.write_text(
        """\
PALLAS_SHARD_HUB_PORT=8999
PALLAS_SHARD_WS_HOST=198.51.100.10
PALLAS_SHARD_WS_PATH=/legacy/ws
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.repo_config_path",
        lambda: config_path,
    )
    for key in ("PORT", "HOST", "PALLAS_SHARD_HUB_PORT", "PALLAS_SHARD_WS_HOST", "PALLAS_SHARD_WS_PATH"):
        monkeypatch.delenv(key, raising=False)

    assert resolve_unified_listen_port(env_path=env_path) == 8123
    assert resolve_unified_ws_host(env_path=env_path) == "198.51.100.10"
    assert resolve_unified_ws_path(env_path=env_path) == "/legacy/ws"
    monkeypatch.setenv("PALLAS_SHARD_WS_PATH", "/process/ws")
    assert resolve_unified_ws_path(env_path=env_path) == "/process/ws"


def test_sync_unified_preserves_proxy_urls(tmp_path: Path, monkeypatch) -> None:
    accounts_path = tmp_path / "accounts.json"
    proxy_urls = (
        "wss://proxy.example/custom/ws",
        "wss://proxy.example:443/custom/ws",
        "wss://proxy.example:8088/custom/ws",
        "wss://proxy.example:8443/custom/ws?token=secret",
        "ws://proxy.example:8090/custom/ws?token=secret",
    )
    accounts = {
        str(index): {"qq": str(100 + index), "enabled": True, "ws_url": url} for index, url in enumerate(proxy_urls)
    }
    accounts_path.write_text(json.dumps(accounts), encoding="utf-8")
    original_content = accounts_path.read_text(encoding="utf-8")
    env_path = tmp_path / ".env"
    env_path.write_text("PORT=8088\n", encoding="utf-8")
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("PALLAS_SHARD_WS_PATH", raising=False)

    result = sync_accounts_ws_urls_unified(accounts_path, env_path=env_path)

    assert result.changed_count == 0
    assert result.details == []
    assert accounts_path.read_text(encoding="utf-8") == original_content


def test_sync_unified_migrates_direct_url_to_configured_path(
    tmp_path: Path,
) -> None:
    accounts_path = tmp_path / "accounts.json"
    accounts_path.write_text(
        json.dumps({
            "temporary": {
                "qq": "100",
                "enabled": True,
                "ws_url": "ws://127.0.0.1:8090/old/ws",
            }
        }),
        encoding="utf-8",
    )
    env_path = tmp_path / ".env"
    env_path.write_text("PORT=8088\nPALLAS_SHARD_WS_PATH=/custom/ws\n", encoding="utf-8")

    result = sync_accounts_ws_urls_unified(accounts_path, env_path=env_path, dry_run=True)

    assert result.changed_count == 1
    assert result.details[0]["new"] == "ws://127.0.0.1:8088/custom/ws"


def test_sync_unified_protocol_ports_no_change_when_aligned(tmp_path: Path) -> None:
    proto = tmp_path / "pallas_protocol"
    proto.mkdir(parents=True)
    accounts_path = proto / "accounts.json"
    env_path = tmp_path / ".env"
    env_path.write_text("PORT=8088\nHOST=127.0.0.1\n", encoding="utf-8")
    accounts_path.write_text(
        json.dumps({
            "a1": {
                "qq": "100",
                "enabled": True,
                "ws_url": "ws://127.0.0.1:8088/onebot/v11/ws",
            }
        }),
        encoding="utf-8",
    )

    result = sync_accounts_ws_urls_unified(accounts_path, env_path=env_path, dry_run=True)
    assert result.changed_count == 0


def test_sync_unified_protocol_ports_updates_worker_url(tmp_path: Path) -> None:
    proto = tmp_path / "pallas_protocol"
    proto.mkdir(parents=True)
    accounts_path = proto / "accounts.json"
    env_path = tmp_path / ".env"
    env_path.write_text("PORT=8088\nHOST=127.0.0.1\n", encoding="utf-8")
    accounts_path.write_text(
        json.dumps({
            "a1": {
                "qq": "100",
                "enabled": True,
                "ws_url": "ws://127.0.0.1:8090/onebot/v11/ws?access_token=secret",
            }
        }),
        encoding="utf-8",
    )

    result = sync_accounts_ws_urls_unified(accounts_path, env_path=env_path, dry_run=True)
    assert result.changed_count == 1
    assert result.details[0]["new"] == "ws://127.0.0.1:8088/onebot/v11/ws?access_token=secret"
