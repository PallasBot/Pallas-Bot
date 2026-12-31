import json
from io import BytesIO
from random import Random

import pytest
from PIL import Image

from pallas.core.domain.arknights import duel_sync, packs, sync

VERSION = "a" * 40
NEXT_VERSION = "b" * 40
CHAR_ID = "char_001_test"
OTHER_ID = "char_002_test"


@pytest.fixture
def pack_paths(tmp_path, monkeypatch):
    bundled = tmp_path / "resource" / "arknights"
    bundled.mkdir(parents=True)
    monkeypatch.setattr(packs, "ARKNIGHTS_DIR", bundled)
    monkeypatch.setattr(packs, "OPERATORS_PACK_DIR", tmp_path / "data" / "pallas_data_packs" / "arknights")
    monkeypatch.setattr(packs, "AVATARS_PACK_DIR", tmp_path / "data" / "pallas_data_packs" / "avatars")
    monkeypatch.setattr(duel_sync, "AVATARS_DIR", bundled / "avatars")
    return bundled


@pytest.fixture
def upstream(monkeypatch):
    state = {"version": VERSION, "enemies": {"enemy_test": {"name": "测试敌人"}}, "tables": []}

    def fetch(url, **_kwargs):
        if url.startswith("https://api.github.com/"):
            return {"sha": state["version"]}
        assert f"/{state['version']}/zh_CN/" in url
        table = url.rsplit("/", 1)[-1]
        state["tables"].append(table)
        return {
            "character_table.json": {
                CHAR_ID: {"name": "六星测试", "rarity": "TIER_6"},
                OTHER_ID: {"name": "五星测试", "rarity": "TIER_5"},
            },
            "skill_table.json": {},
            "handbook_info_table.json": {
                "handbookDict": {CHAR_ID: {"infoTextAudio": [{"infoList": [{"infoText": "测试档案"}]}]}},
            },
            "enemy_handbook_table.json": {"enemyData": state["enemies"]},
        }[table]

    monkeypatch.setattr(duel_sync, "fetch_json_sync", fetch)
    monkeypatch.setattr(sync, "fetch_json_sync", fetch)
    return state


def test_operator_pack_switches_readers_and_repairs_missing_same_version(pack_paths, upstream):
    bundled_operators = pack_paths / "operators_6star.json"
    bundled_operators.write_text('{"operators": [{"name": "内置"}]}', encoding="utf-8")
    assert packs.active_dir() == pack_paths
    assert duel_sync.load_operators_payload()["operators"][0]["name"] == "内置"

    assert packs.update_operators() == VERSION
    installed = packs.active_dir()
    assert installed.parent == packs.OPERATORS_PACK_DIR
    assert [row["id"] for row in duel_sync.load_kb_operators_payload()["operators"]] == [CHAR_ID, OTHER_ID]
    assert [row["id"] for row in duel_sync.load_operators_payload()["operators"]] == [CHAR_ID]
    assert sync.load_enemies_payload()["enemies"][0]["id"] == "enemy_test"
    assert json.loads(bundled_operators.read_text(encoding="utf-8"))["operators"][0]["name"] == "内置"

    upstream["tables"].clear()
    assert packs.update_operators() == VERSION
    assert packs.active_dir() == installed
    assert upstream["tables"] == []

    (installed / "enemies_handbook.json").unlink()
    assert packs.active_dir() == pack_paths
    assert packs.update_operators() == VERSION
    assert packs.active_dir() != installed
    assert sync.load_enemies_payload()["count"] == 1


def test_operator_pack_retains_active_data_if_validation_or_publish_fails(pack_paths, upstream, monkeypatch):
    assert packs.update_operators() == VERSION
    installed = packs.active_dir()
    upstream["version"] = NEXT_VERSION
    upstream["enemies"] = {}

    with pytest.raises(ValueError, match="enemies"):
        packs.update_operators()
    assert packs.active_dir() == installed
    assert sync.load_enemies_payload()["count"] == 1

    def fail_publish(*_args):
        raise OSError("pointer write failed")

    upstream["enemies"] = {"enemy_new": {"name": "新敌人"}}
    with monkeypatch.context() as patch:
        patch.setattr(packs, "atomic_write_text", fail_publish)
        with pytest.raises(OSError, match="pointer write failed"):
            packs.update_operators()
    assert packs.active_dir() == installed
    assert list(packs.OPERATORS_PACK_DIR.glob(f"{NEXT_VERSION}-*")) == []
    assert packs.update_operators() == NEXT_VERSION
    assert sync.load_enemies_payload()["enemies"][0]["id"] == "enemy_new"


def test_avatar_pack_reuses_bundled_png_and_retries_invalid_download(pack_paths, monkeypatch):
    payload = {"count": 2, "operators": [{"id": CHAR_ID}, {"id": OTHER_ID}]}
    (pack_paths / "operators_6star.json").write_text(json.dumps(payload), encoding="utf-8")
    bundled = pack_paths / "avatars" / f"{CHAR_ID}.png"
    bundled.parent.mkdir()
    with BytesIO() as buffer:
        Image.frombytes("RGB", (24, 24), Random(1).randbytes(24 * 24 * 3)).save(buffer, format="PNG")
        png = buffer.getvalue()
    bundled.write_bytes(png)
    downloaded = packs.AVATARS_PACK_DIR / f"{OTHER_ID}.png"
    attempts = []
    result = png[:-4]

    def download(char_id, destination):
        attempts.append(char_id)
        destination.write_bytes(result)
        return True

    monkeypatch.setattr(duel_sync, "download_avatar_sync", download)
    with pytest.raises(RuntimeError, match=OTHER_ID):
        packs.update_avatars()
    assert not downloaded.exists()
    assert not (bundled.parent / downloaded.name).exists()
    assert bundled.read_bytes() == png

    result = png
    version = packs.update_avatars()
    assert isinstance(version, str)
    assert version
    assert packs.update_avatars() == version
    assert attempts == [OTHER_ID, OTHER_ID]
    assert duel_sync.avatar_local_path(CHAR_ID) == bundled
    assert duel_sync.avatar_local_path(OTHER_ID) == downloaded
    assert duel_sync.operator_avatar_bytes(OTHER_ID) == png
