"""记忆读取范围：本群、Bot 全局与互通组 memory 能力的统一解析。"""

from __future__ import annotations

from pallas.product.llm.session_models import normalize_group_scope
from pallas.product.sharing_groups import resolve_shared_group_ids


def readable_memory_group_ids(group_id: int | None, *, include_global: bool = True) -> tuple[int, ...]:
    """返回当前轮可读记忆的 group_id 范围（当前群 + 直接互通组成员）。"""
    scope_gid = normalize_group_scope(group_id)
    if scope_gid <= 0:
        return (0,)
    try:
        shared = resolve_shared_group_ids(scope_gid, "memory")
    except Exception:  # noqa: BLE001
        shared = {scope_gid}
    ids = {scope_gid, *(int(item) for item in shared if int(item) > 0)}
    if include_global:
        ids.add(0)
    return tuple(sorted(ids))


def shared_memory_group_ids(group_id: int | None) -> tuple[int, ...]:
    """返回当前群通过 memory 能力可读的其他成员群号（不含本群与 0）。"""
    scope_gid = normalize_group_scope(group_id)
    if scope_gid <= 0:
        return ()
    return tuple(item for item in readable_memory_group_ids(scope_gid, include_global=False) if item != scope_gid)
