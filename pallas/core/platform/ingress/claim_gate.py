"""统一运行时 ingress claim。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pallas.core.platform.ingress.unified_pass import mark_unified_ingress_once_won
from pallas.core.platform.multi_bot.dedup import try_claim_group_message_once

if TYPE_CHECKING:
    from nonebot.adapters.onebot.v11 import GroupMessageEvent

INGRESS_CLAIM_PLUGIN = "ingress_gate"


class IngressClaimError(Exception):
    """ingress claim 未胜出。"""

    def __init__(self, outcome: str, *, message: str, record_claim_lost: bool = False) -> None:
        self.outcome = outcome
        self.record_claim_lost = record_claim_lost
        super().__init__(message)


def ingress_gate_runtime_active() -> bool:
    """当前统一运行时始终启用 ingress gate。"""
    return True


async def unified_ingress_once_claim(
    event: GroupMessageEvent,
    *,
    body: str,
    user_id: int,
) -> None:
    """单进程 once claim；胜出后写入 unified_pass。"""
    if not await try_claim_group_message_once(
        INGRESS_CLAIM_PLUGIN,
        event.group_id,
        user_id,
        body,
        event.time,
        use_plaintext=True,
        include_message_time=True,
    ):
        raise IngressClaimError(
            "once_claim_lost",
            message="ingress unified once claim lost",
            record_claim_lost=True,
        )
    mark_unified_ingress_once_won(event, body=body)


async def run_ingress_message_claim(
    event: GroupMessageEvent,
    *,
    body: str,
    user_id: int,
) -> list[str]:
    """执行本地 once claim；返回计时标记名。"""
    await unified_ingress_once_claim(event, body=body, user_id=user_id)
    return ["once_claim"]
