"""单进程 unified：迁移 enabled 账号的直连 WS 地址，保留现有代理 URL。"""

from __future__ import annotations

import json
import shutil
from ipaddress import ip_address
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from pallas.core.platform.shard.registry.sync_protocol_ports import (
    ProtocolPortSyncResult,
    apply_onebot_instance_sync,
    build_ws_url,
    format_sync_user_message,
    load_accounts,
    normalize_ws_path,
    parse_onebot_ws_url,
    read_dotenv,
    ws_url_aligned_with_worker,
)

if TYPE_CHECKING:
    from pathlib import Path


def resolve_unified_listen_port(*, env_path: Path | None = None) -> int:
    """优先 PORT，其次 pallas.toml [bootstrap].port。"""
    import os

    from pallas.core.foundation.config.repo_settings import repo_config_path

    env: dict[str, str] = {}
    if env_path is not None and env_path.is_file():
        env = read_dotenv(env_path)
    raw = (os.environ.get("PORT") or env.get("PORT") or "").strip()
    if raw.isdigit():
        return int(raw)

    cfg_path = repo_config_path()
    if cfg_path.is_file():
        try:
            import tomllib
        except ImportError:
            import tomli as tomllib  # type: ignore[no-redef]
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        bootstrap = data.get("bootstrap") if isinstance(data, dict) else None
        if isinstance(bootstrap, dict):
            port = bootstrap.get("port")
            if isinstance(port, int) and port > 0:
                return port
            if isinstance(port, str) and port.strip().isdigit():
                return int(port.strip())
    return 8088


def resolve_unified_ws_path(*, env_path: Path | None = None, account_url: str = "") -> str:
    """优先使用环境变量 / .env 显式路径，其次保留账号路径，最后使用 OneBot 默认路径。"""
    import os

    env: dict[str, str] = {}
    if env_path is not None and env_path.is_file():
        env = read_dotenv(env_path)
    raw = (os.environ.get("PALLAS_SHARD_WS_PATH") or env.get("PALLAS_SHARD_WS_PATH") or "").strip()
    if raw:
        return normalize_ws_path(raw)
    parsed = parse_onebot_ws_url(account_url)
    return parsed[2] if parsed else "/onebot/v11/ws"


def resolve_unified_ws_host(*, env_path: Path | None = None) -> str:
    """解析账号 URL 缺少主机时的回退值；账号已有主机由同步逻辑保留。"""
    import os

    env: dict[str, str] = {}
    if env_path is not None and env_path.is_file():
        env = read_dotenv(env_path)
    return (
        os.environ.get("PALLAS_SHARD_WS_HOST")
        or env.get("PALLAS_SHARD_WS_HOST")
        or os.environ.get("HOST")
        or env.get("HOST")
        or "127.0.0.1"
    ).strip() or "127.0.0.1"


def _is_direct_unified_ws_url(url: str) -> bool:
    """仅迁移带端口的本机明文 WS 地址；其它 URL 视为用户管理的代理端点。"""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() != "ws" or parsed.username or parsed.password or port is None:
        return False
    host = parsed.hostname
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def sync_accounts_ws_urls_unified(
    accounts_path: Path,
    *,
    env_path: Path | None = None,
    backup_path: Path | None = None,
    dry_run: bool = False,
    port: int | None = None,
) -> ProtocolPortSyncResult:
    """迁移本机直连账号的 ws_url；已有代理地址保持原样。"""
    accounts = load_accounts(accounts_path)
    listen_port = int(port) if port is not None else resolve_unified_listen_port(env_path=env_path)
    ws_host = resolve_unified_ws_host(env_path=env_path)

    changed: list[dict[str, object]] = []
    skipped_disabled = 0
    skipped_invalid = 0

    for aid, acc in accounts.items():
        if not isinstance(acc, dict):
            skipped_invalid += 1
            continue
        qq = str(acc.get("qq") or acc.get("id") or aid).strip()
        if not qq.isdigit():
            skipped_invalid += 1
            continue
        if not acc.get("enabled", True):
            skipped_disabled += 1
            continue

        old_url = str(acc.get("ws_url", "")).strip()
        if old_url and not _is_direct_unified_ws_url(old_url):
            continue

        ws_path = resolve_unified_ws_path(env_path=env_path, account_url=old_url)
        if ws_url_aligned_with_worker(old_url, expected_port=listen_port, expected_path=ws_path):
            continue
        if old_url:
            parsed = urlsplit(old_url)
            host = parsed.hostname or ws_host
            host = f"[{host}]" if ":" in host else host
            merged_url = urlunsplit(("ws", f"{host}:{listen_port}", ws_path, parsed.query, parsed.fragment))
        else:
            merged_url = build_ws_url(ws_host, listen_port, ws_path)
        changed.append({
            "qq": qq,
            "shard_id": None,
            "port": listen_port,
            "old": old_url,
            "new": merged_url,
        })
        if not dry_run:
            acc["ws_url"] = merged_url

    result = ProtocolPortSyncResult(
        changed_count=len(changed),
        details=changed,
        skipped_disabled=skipped_disabled,
        skipped_invalid=skipped_invalid,
        dry_run=dry_run,
    )
    if changed and not dry_run:
        accounts_path.parent.mkdir(parents=True, exist_ok=True)
        if backup_path is not None:
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(accounts_path, backup_path)
        accounts_path.write_text(
            json.dumps(accounts, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    apply_onebot_instance_sync(result, accounts, dry_run=dry_run)
    return result


def format_unified_sync_user_message(result: ProtocolPortSyncResult, *, backup_path: Path | None) -> str:
    msg = format_sync_user_message(result, backup_path=backup_path)
    return msg.replace("分片 worker 端口", "单进程 unified 端口")
