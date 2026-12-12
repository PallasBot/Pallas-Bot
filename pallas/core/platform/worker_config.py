"""Worker process-specific startup configuration."""

from __future__ import annotations

import json
import os

from pallas.core.foundation.paths import PACKAGE_ROOT


def pin_worker_listen_port() -> None:
    """覆盖 .env 中 PORT，避免 getenv 读到首个 PORT 导致各 worker 抢同一端口。"""
    shard_id = int(os.environ.get("PALLAS_SHARD_ID", "0") or 0)
    port = int(os.environ.get("PORT", "0") or 0)
    reg_path = PACKAGE_ROOT.parent / "data/pallas_shard/registry.json"
    if reg_path.is_file():
        try:
            data = json.loads(reg_path.read_text(encoding="utf-8"))
            for row in data.get("shards") or []:
                if int(row.get("id", -1)) == shard_id:
                    port = int(row.get("port") or port)
                    break
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            pass
    if port > 0:
        os.environ["PORT"] = str(port)
