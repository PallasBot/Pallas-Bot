"""deploy_profile 与 apply_deploy_profile 工具。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from pallas.core.foundation.deploy_profile import (
    DEPLOY_PROFILES,
    clear_deploy_profile_cache,
    get_deploy_profile_spec,
    is_deploy_profile_active,
    record_deploy_profile,
    uv_sync_hint_for_profile,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def reset_deploy_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    marker = tmp_path / "deploy_profiles.json"
    monkeypatch.setattr(
        "pallas.core.foundation.deploy_profile.DEPLOY_MARKER_PATH",
        marker,
    )
    clear_deploy_profile_cache()
    yield
    clear_deploy_profile_cache()


def test_shard_deploy_profile_is_removed() -> None:
    assert "shard" not in DEPLOY_PROFILES
    with pytest.raises(ValueError, match="未知部署模板"):
        get_deploy_profile_spec("shard")


def test_record_deploy_profile_merges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "deploy_profiles.json"
    monkeypatch.setattr("pallas.core.foundation.deploy_profile.DEPLOY_MARKER_PATH", marker)
    clear_deploy_profile_cache()
    record_deploy_profile("default")
    record_deploy_profile("default")
    clear_deploy_profile_cache()
    assert is_deploy_profile_active("default")
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["extras"] == []


def test_uv_sync_hint_default() -> None:
    assert uv_sync_hint_for_profile("default") == "uv sync"
