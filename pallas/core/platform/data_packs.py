"""Deployment-local update policies and single-flight checks for trusted package adapters."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nonebot import logger

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock, try_interprocess_file_lock

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


@dataclass(frozen=True)
class Pack:
    id: str
    label: str
    source: str
    update: Callable[[], str]
    inspect: Callable[[], tuple[bool, int, str]]
    enabled: bool | Callable[[], bool]
    automatic: bool | Callable[[], bool] = True


def read_state(path: Path) -> dict:
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(result, dict):
        raise ValueError("数据包状态文件损坏")
    return result


class Manager:
    def __init__(self, root: Path, packs: list[Pack]):
        self.root = root
        self.packs = {p.id: p for p in packs}
        self.tasks: dict[str, asyncio.Task] = {}
        self.queue = asyncio.Lock()
        self.legacy_enabled: set[str] = set()

    def configure(
        self, *, auto_update: bool, pack_id: str | None = None, enabled: bool | None = None, interval_hours: int = 24
    ) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        with interprocess_file_lock(self.root / "config.lock"):
            path = self.root / "config.json"
            cfg = read_state(path)
            if pack_id is None:
                cfg["auto_update"] = auto_update
            elif pack_id in self.packs and enabled is not None and 1 <= interval_hours <= 720:
                cfg[pack_id] = {"enabled": enabled, "auto_update": auto_update, "interval_hours": interval_hours}
            else:
                raise ValueError("无效数据包配置")
            atomic_write_text(path, json.dumps(cfg))

    def policy(self, pack: Pack, cfg: dict) -> dict:
        if pack.id in cfg:
            return cfg[pack.id]
        return {
            "enabled": pack.id in self.legacy_enabled or (pack.enabled() if callable(pack.enabled) else pack.enabled),
            "auto_update": pack.automatic() if callable(pack.automatic) else pack.automatic,
            "interval_hours": 24,
        }

    async def prepare(self, pack_id: str) -> bool:
        """旧版显式准备入口允许首次安装，尊重已保存的禁用策略。"""
        if pack_id not in read_state(self.root / "config.json"):
            self.legacy_enabled.add(pack_id)
        task = self.tasks.get(pack_id)
        if task is None:
            tasks = self.schedule(pack_id)
            if not tasks:
                return False
            task = tasks[0]
        return await asyncio.shield(task)

    def history(self, pack: Pack) -> dict:
        return {
            "last_check": 0,
            "last_success": 0,
            "error": "",
            "version": "",
            **read_state(self.root / f"{pack.id}.json"),
        }

    def status(self) -> dict:
        cfg = read_state(self.root / "config.json")
        rows = []
        for pack in self.packs.values():
            history = self.history(pack)
            try:
                installed, size, version = pack.inspect()
            except (OSError, ValueError, RuntimeError):
                installed, size, version = False, 0, ""
                history["error"] = "本地资料无法读取，请检查文件后重试"
            history["version"] = (version or history["version"] or "本地已有") if installed else ""
            rows.append(
                dict(
                    id=pack.id,
                    label=pack.label,
                    source=pack.source,
                    installed=installed,
                    size_bytes=size,
                    running=pack.id in self.tasks,
                    **self.policy(pack, cfg),
                    **history,
                )
            )
        return {"auto_update": cfg.get("auto_update", True), "packs": rows}

    def due(self, pack: Pack, automatic: bool) -> bool:
        cfg = read_state(self.root / "config.json")
        policy = self.policy(pack, cfg)
        if not automatic or not policy["enabled"]:
            return policy["enabled"]
        if not cfg.get("auto_update", True) or not policy["auto_update"]:
            return False
        record = self.history(pack)
        interval = policy["interval_hours"] * 3600
        if record["error"]:
            interval = min(interval, 3600)
        return time.time() >= record["last_check"] + interval

    def schedule(self, pack_id: str | None = None, *, automatic: bool = False) -> list[asyncio.Task]:
        if pack_id is not None and pack_id not in self.packs:
            raise ValueError("未知数据包")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            if automatic:
                return []
            raise
        started = []
        for pack in self.packs.values():
            if pack_id is not None and pack.id != pack_id or pack.id in self.tasks or not self.due(pack, automatic):
                continue
            task = loop.create_task(self.run(pack, automatic), name=f"pack:{pack.id}")
            self.tasks[pack.id] = task
            started.append(task)
        return started

    async def run(self, pack: Pack, automatic: bool) -> bool:
        try:
            async with self.queue:
                return await asyncio.to_thread(self.check, pack, automatic)
        except (OSError, ValueError) as exc:
            logger.warning("数据包 [{}] 状态读写失败 [{}]", pack.id, type(exc).__name__)
            return False
        finally:
            self.tasks.pop(pack.id, None)

    def check(self, pack: Pack, automatic: bool) -> bool:
        self.root.mkdir(parents=True, exist_ok=True)
        with try_interprocess_file_lock(self.root / f"{pack.id}.lock") as acquired:
            if not acquired or not self.due(pack, automatic):
                return False
            state = self.history(pack)
            try:
                version = pack.update()
            except Exception as exc:
                state["error"] = f"更新失败（{type(exc).__name__}），请检查数据源与存储空间"
                logger.warning("数据包 [{}] 更新失败 [{}]", pack.id, type(exc).__name__)
            else:
                state.update(version=version, last_success=int(time.time()), error="")
                logger.info("数据包 [{}] 检查完成，当前版本 [{}]", pack.id, version)
            state["last_check"] = int(time.time())
            atomic_write_text(self.root / f"{pack.id}.json", json.dumps(state))
            return not state["error"]
