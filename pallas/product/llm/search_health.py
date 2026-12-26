"""当前进程内的搜索调度和服务健康统计，不记录密钥、搜索词或响应。"""

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock

from pallas.product.llm.search_providers import PROVIDERS

FAILURE_LIMIT = 3
COOLDOWN_SECONDS = 60


@dataclass
class ServiceStats:
    requests: int = 0
    successes: int = 0
    total_ms: int = 0
    consecutive_failures: int = 0
    retry_after: float = 0
    recovering: bool = False
    last_status: str = ""
    last_ms: int = 0

    def available(self, now: float) -> bool:
        return not self.recovering and now >= self.retry_after


class SearchHealth:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.lock = Lock()
        self.stats = {name: ServiceStats() for name in PROVIDERS}
        self.next_index = 0

    def order(self, names: list[str], *, rotate: bool) -> list[str]:
        with self.lock:
            now = self.clock()
            available = [name for name in names if self.stats[name].available(now)]
            if not rotate or not available:
                return available
            start = self.next_index % len(available)
            self.next_index = start + 1
            return available[start:] + available[:start]

    def acquire(self, name: str) -> bool:
        with self.lock:
            row = self.stats[name]
            if not row.available(self.clock()):
                return False
            # 冷却到期只放行一个恢复请求。
            row.recovering = bool(row.retry_after)
            return True

    def finish(self, name: str, status: str, elapsed_ms: int, *, probe: bool = False) -> None:
        with self.lock:
            row = self.stats[name]
            if not probe:
                row.recovering = False
            if not status:
                return
            ok = status in {"ok", "empty"}
            row.last_status = status
            row.last_ms = elapsed_ms
            if not probe:
                row.requests += 1
                row.successes += int(ok)
                row.total_ms += elapsed_ms
            if ok:
                row.consecutive_failures = 0
                row.retry_after = 0
            elif not probe:
                row.consecutive_failures += 1
                if row.consecutive_failures >= FAILURE_LIMIT:
                    row.retry_after = self.clock() + COOLDOWN_SECONDS

    def snapshot(self) -> dict[str, dict[str, int | str]]:
        with self.lock:
            now = self.clock()
            return {
                name: {
                    "requests": row.requests,
                    "successes": row.successes,
                    "average_ms": round(row.total_ms / row.requests) if row.requests else 0,
                    "last_status": row.last_status,
                    "last_ms": row.last_ms,
                    "consecutive_failures": row.consecutive_failures,
                    "cooldown_seconds": max(0, math.ceil(row.retry_after - now)),
                }
                for name, row in self.stats.items()
            }


search_health = SearchHealth()
