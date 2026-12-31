"""安装方舟结构化数据与决斗头像的同步适配器。"""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from pallas.core.domain.arknights.sources import GAMEDATA_REPO
from pallas.core.foundation.fs_lock import atomic_write_text
from pallas.core.foundation.paths import DATA_ROOT, resource_dir

ARKNIGHTS_DIR = resource_dir("arknights")
OPERATORS_PACK_DIR = DATA_ROOT / "pallas_data_packs" / "arknights"
AVATARS_PACK_DIR = DATA_ROOT / "pallas_data_packs" / "avatars"
OPERATOR_FILES = ("operators.json", "operators_6star.json", "enemies_handbook.json")
LATEST_COMMIT_URL = f"https://api.github.com/repos/{GAMEDATA_REPO}/commits/master"
REVISION_PATTERN = r"[0-9a-f]{40}"
OPERATOR_ID_PATTERN = r"char_[A-Za-z0-9_]+"


def active_dir() -> Path:
    """返回当前已发布的数据代，缺失时使用随仓库提供的数据。"""
    try:
        generation = (OPERATORS_PACK_DIR / "current").read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return ARKNIGHTS_DIR
    if re.fullmatch(rf"{REVISION_PATTERN}-[0-9a-f]{{32}}", generation):
        directory = OPERATORS_PACK_DIR / generation
        if all((directory / name).is_file() for name in OPERATOR_FILES):
            return directory
    return ARKNIGHTS_DIR


def checked_rows(payload: dict[str, Any], key: str, path: Path) -> dict[str, dict[str, Any]]:
    rows = payload.get(key)
    if not isinstance(rows, list) or not rows or payload.get("count") != len(rows):
        msg = f"Invalid Arknights data in {path.name}"
        raise ValueError(msg)
    indexed = {
        row["id"]: row
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("id"), str)
        and row["id"]
        and isinstance(row.get("name"), str)
        and row["name"].strip()
    }
    if len(indexed) != len(rows):
        msg = f"Invalid or duplicate entries in {path.name}"
        raise ValueError(msg)
    return indexed


def validate_operator_pack(directory: Path) -> None:
    from pallas.core.domain.arknights.duel_sync import load_operators_payload
    from pallas.core.domain.arknights.sync import load_enemies_payload

    full_path, six_path, enemies_path = (directory / name for name in OPERATOR_FILES)
    full = load_operators_payload(full_path) or {}
    six = load_operators_payload(six_path) or {}
    full_rows = checked_rows(full, "operators", full_path)
    six_rows = checked_rows(six, "operators", six_path)
    checked_rows(load_enemies_payload(enemies_path) or {}, "enemies", enemies_path)
    if full.get("rarity_filter") != "ALL" or len(full_rows) <= len(six_rows):
        msg = f"Missing full operator roster in {full_path.name}"
        raise ValueError(msg)
    if not all(re.fullmatch(OPERATOR_ID_PATTERN, cid) for cid in full_rows):
        msg = f"Invalid operator IDs in {full_path.name}"
        raise ValueError(msg)
    if not full.get("handbook_enriched") or not any(row.get("handbook_lines") for row in full_rows.values()):
        msg = f"Missing handbook data in {full_path.name}"
        raise ValueError(msg)
    if six.get("rarity_filter") != "TIER_6" or six_rows != {
        cid: row for cid, row in full_rows.items() if row.get("rarity") == "TIER_6"
    }:
        msg = f"Six-star operator roster in {six_path.name} disagrees with {full_path.name}"
        raise ValueError(msg)


def publish_operator_pack(staging: Path, revision: str) -> None:
    previous = active_dir()
    destination = OPERATORS_PACK_DIR / f"{revision}-{uuid4().hex}"
    staging.replace(destination)
    try:
        atomic_write_text(OPERATORS_PACK_DIR / "current", f"{destination.name}\n")
    except OSError:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    for old in OPERATORS_PACK_DIR.iterdir():
        if old not in (destination, previous) and re.fullmatch(rf"{REVISION_PATTERN}-[0-9a-f]{{32}}", old.name):
            shutil.rmtree(old, ignore_errors=True)


def update_operators() -> str:
    """更新结构化表并返回 GitHub 提交 SHA。发布前异常保留当前数据代。"""
    from pallas.core.domain.arknights.duel_sync import fetch_json_sync
    from pallas.core.domain.arknights.sync import kb_sync_plan, run_arknights_sync

    revision = fetch_json_sync(LATEST_COMMIT_URL).get("sha")
    if not isinstance(revision, str) or not re.fullmatch(REVISION_PATTERN, revision):
        msg = f"Invalid commit SHA from {LATEST_COMMIT_URL}"
        raise ValueError(msg)
    current = active_dir()
    if current.parent == OPERATORS_PACK_DIR and current.name.startswith(f"{revision}-"):
        try:
            validate_operator_pack(current)
        except ValueError:
            pass
        else:
            return revision

    OPERATORS_PACK_DIR.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=OPERATORS_PACK_DIR) as temporary:
        staging = Path(temporary) / "snapshot"
        plan = kb_sync_plan()
        plan.gamedata_revision = revision
        plan.operators_kb_path, plan.operators_path, plan.enemies_path = (staging / name for name in OPERATOR_FILES)
        run_arknights_sync(plan)
        validate_operator_pack(staging)
        publish_operator_pack(staging, revision)
    return revision


def download_verified_avatar(char_id: str) -> bytes | None:
    from pallas.core.domain.arknights.duel_sync import avatar_install_path, download_avatar_sync, read_verified_avatar

    destination = avatar_install_path(char_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temporary:
        staging = Path(temporary) / destination.name
        if download_avatar_sync(char_id, staging) and (data := read_verified_avatar(staging)) is not None:
            staging.replace(destination)
            return data
    return None


def update_avatars() -> str:
    """补全六星头像并返回已验证头像集合的内容摘要。"""
    from pallas.core.domain.arknights.duel_sync import (
        load_operators_payload,
        operator_avatar_bytes,
        operator_ids_from_payload,
    )

    roster = load_operators_payload() or {}
    operator_ids = operator_ids_from_payload(roster)
    if not operator_ids or roster.get("count") != len(operator_ids):
        msg = "Missing or incomplete six-star operator roster for avatar sync"
        raise ValueError(msg)
    if not all(re.fullmatch(OPERATOR_ID_PATTERN, cid) for cid in operator_ids):
        msg = "Invalid operator ID in six-star avatar roster"
        raise ValueError(msg)

    digest = hashlib.sha256()
    missing = []
    for char_id in sorted(set(operator_ids)):
        data = operator_avatar_bytes(char_id) or download_verified_avatar(char_id)
        if data is None:
            missing.append(char_id)
            continue
        digest.update(char_id.encode("ascii"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(data).digest())
    if missing:
        msg = f"Missing valid Arknights avatars: {', '.join(missing)}"
        raise RuntimeError(msg)
    return digest.hexdigest()
