"""默认日志路径（unified+aux 心智；分片为进阶）与实时跟随。"""

from __future__ import annotations

import os
import stat
import time
from collections.abc import Callable, Iterator, Sequence  # noqa: TC003
from dataclasses import dataclass, field
from pathlib import Path  # noqa: TC003

from pallas.core.foundation.paths import PROJECT_ROOT

BOT_LOG_DIR = PROJECT_ROOT / "data" / "bot"
UNIFIED_LAUNCHER_LOG_DIR = PROJECT_ROOT / "data" / "pallas_unified" / "logs"
UNIFIED_BOT_LOG = UNIFIED_LAUNCHER_LOG_DIR / "bot.log"
EMBED_AUX_LOG = PROJECT_ROOT / "data" / "pallas_embed" / "logs" / "embed.log"
WORK_AUX_LOG = PROJECT_ROOT / "data" / "pallas_work" / "logs" / "work.log"


def default_primary_log() -> Path:
    return UNIFIED_BOT_LOG


def latest_bot_log() -> Path | None:
    try:
        return max(BOT_LOG_DIR.glob("nonebot_*.log"), key=lambda path: path.stat().st_mtime)
    except (OSError, ValueError):
        return None


def list_default_log_targets() -> list[tuple[str, Path]]:
    """返回 (标签, 路径)，优先业务日志。"""
    bot_log = latest_bot_log()
    bot_targets = [("Bot 业务日志", bot_log)] if bot_log is not None else []
    return [
        *bot_targets,
        ("启动器日志目录", UNIFIED_LAUNCHER_LOG_DIR),
        ("work 辅进程", WORK_AUX_LOG),
        ("embed 辅进程", EMBED_AUX_LOG),
    ]


def read_log_tail(path: Path, *, lines: int = 40) -> str:
    if not path.is_file():
        return ""
    try:
        if lines <= 0:
            return path.read_text(encoding="utf-8", errors="replace")
        with path.open("rb") as stream:
            offset = stream.seek(0, 2)
            chunks = []
            newlines = 0
            # 多找一个换行，避免把首块截断的 UTF-8 字符或半行返回给调用方。
            while offset and newlines <= lines:
                size = min(offset, 65536)
                offset -= size
                stream.seek(offset)
                block = stream.read(size)
                chunks.append(block)
                newlines += block.count(b"\n")
    except OSError:
        return ""
    text = b"".join(reversed(chunks)).decode("utf-8", errors="replace")
    return "\n".join(text.splitlines()[-lines:])


def latest_unified_launcher_log() -> Path | None:
    """最新启动器日志 ``bot_*.log``；后台运行每次启动生成一个新文件。"""
    try:
        return max(UNIFIED_LAUNCHER_LOG_DIR.glob("bot_*.log"), key=lambda path: path.stat().st_mtime)
    except (OSError, ValueError):
        return None


FollowTarget = Path | Callable[[], Path | None]


def resolve_follow_targets() -> list[tuple[str, FollowTarget]]:
    """实时跟随目标：目录项解析为动态的最新启动器日志，Bot 业务日志保持最新文件。"""
    targets: list[tuple[str, FollowTarget]] = []
    for label, path in list_default_log_targets():
        if path.is_dir():
            targets.append(("启动器日志", latest_unified_launcher_log))
        else:
            targets.append((label, path))
    return targets


def primary_follow_target() -> tuple[str, FollowTarget]:
    """默认实时跟随 Bot 业务日志。"""
    targets = resolve_follow_targets()
    if targets:
        return targets[0]
    return ("启动器日志", latest_unified_launcher_log)


@dataclass
class _FollowState:
    path: Path | None = None
    identity: tuple[int, int] | None = None
    offset: int = 0
    size: int | None = None
    pending: str = field(default_factory=str)


def stream_log_targets(
    targets: Sequence[tuple[str, FollowTarget]],
    *,
    lines: int = 10,
    poll: float = 0.2,
) -> Iterator[tuple[str, str]]:
    """持续产出 ``(label, line)``：先补打各文件末尾 N 行，随后跟随新增行。

    文件被截断/重建（轮转）或动态解析到新文件时自动切换跟随；目录或缺失文件跳过，
    之后出现时也会被跟上。无新增内容时不产出（等待轮询）。
    """
    states: dict[str, _FollowState] = {}
    while True:
        for label, target in targets:
            path = target() if callable(target) else target
            state = states.setdefault(label, _FollowState())
            if path is None:
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            size = info.st_size
            identity = (info.st_dev, info.st_ino)
            if state.path != path:
                if state.path is not None:
                    yield label, f"== 日志切换，跟随 {path.name} =="
                state.path = path
                state.identity = identity
                state.offset = size
                state.size = size
                state.pending = ""
                if lines > 0:
                    for line in read_log_tail(path, lines=lines).splitlines():
                        yield label, line
                continue
            if identity != state.identity or (state.size is not None and size < state.size):
                yield label, f"== {path.name} 已轮转，重新跟随 =="
                state.offset = 0
                state.pending = ""
            state.identity = identity
            if size > state.offset:
                try:
                    with path.open("r", encoding="utf-8", errors="replace") as fh:
                        opened = os.fstat(fh.fileno())
                        if (opened.st_dev, opened.st_ino) != identity:
                            continue
                        fh.seek(state.offset)
                        chunk = fh.read()
                except OSError:
                    continue
                raw = state.pending + chunk
                parts = raw.split("\n")
                *complete, tail = parts
                for line in complete:
                    if line:
                        yield label, line
                state.pending = tail
                state.offset = size
            state.size = size
        time.sleep(poll)
