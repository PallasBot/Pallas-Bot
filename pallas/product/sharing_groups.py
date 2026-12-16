"""跨群共享组：按能力划分的群集合，供接话语料等读取范围对齐。

存储位于 ``data/pallas_config/sharing_groups.json``，与 ``webui.json`` 同目录；
写入使用跨进程文件锁与原子替换，读取按文件元数据缓存并在异常时按未配置降级。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

from nonebot import logger
from pydantic import BaseModel, ConfigDict, Field, field_validator

from pallas.core.foundation.config.repo_settings import repo_webui_settings_path
from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.logging import log_rate_limited

SHARING_GROUP_CAPABILITIES: dict[str, str] = {
    "corpus": "接话语料",
    "jargon": "黑话",
    "memory": "群记忆",
}
DEFAULT_SHARING_GROUP_COLOR = "#39845A"

_store_lock = threading.Lock()
_cache_signature: tuple[str, int, int, int] | None = None
_cache_groups: tuple[SharingGroup, ...] = ()


class SharingGroupStoreError(ValueError):
    """互通组存储无法安全读取或写入。"""


class SharingGroupNotFoundError(KeyError):
    """互通组不存在。"""


class SharingGroupConflictError(ValueError):
    """互通组版本已被修改。"""


class SharingGroup(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    group_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    name: str = Field(min_length=1, max_length=100)
    color: str = Field(default=DEFAULT_SHARING_GROUP_COLOR, pattern=r"^#[0-9a-fA-F]{6}$")
    note: str = Field(default="", max_length=4000)
    enabled: bool = True
    member_group_ids: list[int] = Field(default_factory=list)
    capabilities: dict[str, bool] = Field(default_factory=lambda: dict.fromkeys(SHARING_GROUP_CAPABILITIES, False))
    revision: int = Field(default=1, ge=1)
    created_at: int = Field(default_factory=lambda: int(time.time()))
    updated_at: int = Field(default_factory=lambda: int(time.time()))

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("互通组名称不能为空")
        return text

    @field_validator("member_group_ids")
    @classmethod
    def validate_member_group_ids(cls, value: list[int]) -> list[int]:
        groups = [int(item) for item in value]
        if any(item <= 0 for item in groups):
            raise ValueError("群号必须为正整数")
        if len(set(groups)) != len(groups):
            raise ValueError("成员群号不能重复")
        return sorted(groups)

    @field_validator("capabilities", mode="before")
    @classmethod
    def validate_capabilities(cls, value: object) -> dict[str, bool]:
        raw = value if isinstance(value, dict) else {}
        unknown = sorted(str(key) for key in raw if str(key) not in SHARING_GROUP_CAPABILITIES)
        if unknown:
            raise ValueError(f"未知的共享能力：{', '.join(unknown)}")
        return {name: bool(raw.get(name, False)) for name in SHARING_GROUP_CAPABILITIES}


def sharing_groups_path() -> Path:
    override = str(os.environ.get("PALLAS_SHARING_GROUPS_PATH") or "").strip()
    if override:
        return Path(override)
    return repo_webui_settings_path().with_name("sharing_groups.json")


def clear_sharing_groups_cache() -> None:
    global _cache_signature, _cache_groups
    with _store_lock:
        _cache_signature = None
        _cache_groups = ()


def read_sharing_groups_strict(path: Path | None = None) -> list[SharingGroup]:
    target = path or sharing_groups_path()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        if os.path.lexists(target):
            raise SharingGroupStoreError("互通组存储目标缺失") from None
        return []
    if not text.strip():
        return []
    try:
        raw = json.loads(text)
    except (OSError, ValueError) as exc:
        raise SharingGroupStoreError(f"互通组存储 JSON 无法解析：{exc}") from exc
    items = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise SharingGroupStoreError("互通组存储结构无效")
    groups: list[SharingGroup] = []
    for item in items:
        if not isinstance(item, dict):
            raise SharingGroupStoreError("互通组条目结构无效")
        try:
            groups.append(SharingGroup.model_validate(item))
        except ValueError as exc:
            raise SharingGroupStoreError(f"互通组条目校验失败：{exc}") from exc
    return groups


def _write_sharing_groups_strict(groups: list[SharingGroup], path: Path | None = None) -> None:
    target = path or sharing_groups_path()
    payload = {
        "version": 1,
        "items": [group.model_dump(mode="json") for group in groups],
    }
    atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _file_signature(path: Path) -> tuple[str, int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (str(path), int(stat.st_mtime_ns), int(stat.st_size), int(stat.st_ino))


def _load_cached_groups() -> list[SharingGroup]:
    global _cache_signature, _cache_groups
    path = sharing_groups_path()
    signature = _file_signature(path)
    with _store_lock:
        if signature is None:
            _cache_signature = None
            _cache_groups = ()
            return []
        if _cache_signature == signature:
            return list(_cache_groups)
    groups = read_sharing_groups_strict(path)
    with _store_lock:
        _cache_signature = signature
        _cache_groups = tuple(groups)
    return list(groups)


def list_sharing_groups() -> list[SharingGroup]:
    groups = read_sharing_groups_strict()
    groups.sort(key=lambda item: (item.created_at, item.group_id))
    return groups


def get_sharing_group(group_id: str) -> SharingGroup | None:
    key = str(group_id or "").strip()
    if not key:
        return None
    for group in read_sharing_groups_strict():
        if group.group_id == key:
            return group
    return None


def _validated_group(
    *,
    group_id: str | None,
    name: str,
    color: str,
    note: str,
    enabled: bool,
    member_group_ids: list[int],
    capabilities: dict[str, bool] | None,
    revision: int,
    created_at: int,
    updated_at: int,
) -> SharingGroup:
    return SharingGroup(
        group_id=group_id or uuid.uuid4().hex,
        name=name,
        color=color,
        note=note,
        enabled=bool(enabled),
        member_group_ids=list(member_group_ids),
        capabilities=capabilities or {},
        revision=revision,
        created_at=created_at,
        updated_at=updated_at,
    )


def create_sharing_group(
    *,
    name: str,
    color: str = DEFAULT_SHARING_GROUP_COLOR,
    note: str = "",
    enabled: bool = True,
    member_group_ids: list[int] | None = None,
    capabilities: dict[str, bool] | None = None,
) -> SharingGroup:
    path = sharing_groups_path()
    now = int(time.time())
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        groups = read_sharing_groups_strict(path)
        group = _validated_group(
            group_id=None,
            name=name,
            color=color,
            note=note,
            enabled=enabled,
            member_group_ids=list(member_group_ids or []),
            capabilities=capabilities,
            revision=1,
            created_at=now,
            updated_at=now,
        )
        groups.append(group)
        _write_sharing_groups_strict(groups, path)
    clear_sharing_groups_cache()
    return group


def update_sharing_group(
    group_id: str,
    *,
    revision: int,
    name: str,
    color: str = DEFAULT_SHARING_GROUP_COLOR,
    note: str = "",
    enabled: bool = True,
    member_group_ids: list[int] | None = None,
    capabilities: dict[str, bool] | None = None,
) -> SharingGroup:
    key = str(group_id or "").strip()
    path = sharing_groups_path()
    now = int(time.time())
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        groups = read_sharing_groups_strict(path)
        current = next((group for group in groups if group.group_id == key), None)
        if current is None:
            raise SharingGroupNotFoundError(key)
        if int(revision) != int(current.revision):
            raise SharingGroupConflictError("互通组已被修改，请刷新后重试")
        updated = _validated_group(
            group_id=current.group_id,
            name=name,
            color=color,
            note=note,
            enabled=enabled,
            member_group_ids=list(member_group_ids or []),
            capabilities=capabilities,
            revision=current.revision + 1,
            created_at=current.created_at,
            updated_at=now,
        )
        groups = [updated if group.group_id == key else group for group in groups]
        _write_sharing_groups_strict(groups, path)
    clear_sharing_groups_cache()
    return updated


def delete_sharing_group(group_id: str, *, revision: int) -> None:
    key = str(group_id or "").strip()
    path = sharing_groups_path()
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        groups = read_sharing_groups_strict(path)
        current = next((group for group in groups if group.group_id == key), None)
        if current is None:
            raise SharingGroupNotFoundError(key)
        if int(revision) != int(current.revision):
            raise SharingGroupConflictError("互通组已被修改，请刷新后重试")
        groups = [group for group in groups if group.group_id != key]
        _write_sharing_groups_strict(groups, path)
    clear_sharing_groups_cache()


def resolve_shared_group_ids(group_id: int, capability: str = "corpus") -> set[int]:
    """返回本群与直接所属、已启用且开启该能力的互通组成员群并集（不传递扩展）。"""
    current_group_id = int(group_id)
    result = {current_group_id}
    if capability not in SHARING_GROUP_CAPABILITIES:
        return result
    try:
        groups = _load_cached_groups()
    except (SharingGroupStoreError, OSError) as exc:
        log_rate_limited(
            logger,
            "warning",
            "sharing_groups.read_failed",
            "互通组配置读取失败，按未配置处理，仅保留本群范围：[{}]",
            exc,
        )
        return result
    for group in groups:
        if not group.enabled or not group.capabilities.get(capability, False):
            continue
        if current_group_id in group.member_group_ids:
            result.update(group.member_group_ids)
    return result
