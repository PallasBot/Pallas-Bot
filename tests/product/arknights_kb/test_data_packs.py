import asyncio
from unittest.mock import Mock

import pytest

from pallas.core.platform import data_packs as dp


@pytest.mark.asyncio
async def test_schedule_control_and_failure_retains_last_version(tmp_path):
    run = Mock(side_effect=["v1", OSError("private-url")])
    pack = dp.Pack("demo", "示例", "local", run, lambda: (True, 10, ""), False)
    manager = dp.Manager(tmp_path, [pack])
    assert not manager.schedule(automatic=True)
    manager.configure(pack_id="demo", enabled=True, auto_update=True, interval_hours=1)
    tasks = manager.schedule(automatic=True)
    assert not manager.schedule("demo")
    await asyncio.gather(*tasks)
    assert not manager.schedule(automatic=True)
    await asyncio.gather(*manager.schedule("demo"))
    state = dp.Manager(tmp_path, [pack]).status()["packs"][0]
    assert state["version"] == "v1"
    assert state["last_success"]
    assert state["error"] and "private" not in state["error"]
    manager.configure(auto_update=False)
    assert not manager.schedule(automatic=True)
    with pytest.raises(ValueError):
        manager.schedule("../demo")


def test_endfield_rejects_incomplete_update(tmp_path, monkeypatch):
    import json
    import hashlib
    from pallas.product.arknights_kb import endfield as ef

    target = tmp_path / "catalog.json"
    monkeypatch.setattr(ef, "CATALOG", target)
    files = {
        "CharacterTable.json": json.dumps({"chr_0004_pelica": {"name": {"id": 1}}}).encode(),
        "I18nTextTable_CN.json": json.dumps({"1": "佩丽卡"}).encode(),
    }
    root = "public/1.2.3/123-4/TableCfg"
    index = {
        "root": root,
        "files": {
            k: {"size": len(v), "md5": hashlib.md5(v, usedforsecurity=False).hexdigest()} for k, v in files.items()
        },
    }
    files["asset-sync-index.json"] = json.dumps({"tableCfgData": {"versions": {"v1": index, "v2": index}}}).encode()

    def download(url, dest, **kwargs):
        dest.write_bytes(files[url.split("/")[-1]])

    monkeypatch.setattr(ef, "sync_stream_download_to_file", download)
    files["manifest.json"] = b'{"latest":"v1"}'
    assert ef.update() == "v1"
    assert json.loads(target.read_text())["characters"][0]["name"] == "佩丽卡"
    files["manifest.json"] = b'{"latest":"v2"}'
    files["CharacterTable.json"] = b"{}"
    with pytest.raises(ValueError):
        ef.update()
    assert json.loads(target.read_text())["version"] == "v1"


def test_portrait_opt_in_cache_and_failed_refresh(tmp_path, monkeypatch):
    import json
    from PIL import Image
    from pallas.product.arknights_kb import portraits

    root = tmp_path / "portraits"
    monkeypatch.setattr(portraits, "ROOT", root)
    monkeypatch.setattr(portraits, "INDEX", root / "index.json")

    def download(url, dest, **kwargs):
        Image.new("RGB", (8, 8)).save(dest)

    fetch = Mock(side_effect=download)
    monkeypatch.setattr(portraits, "sync_stream_download_to_file", fetch)
    cid = "char_002_amiya"
    assert portraits.reference(cid) is None
    fetch.assert_not_called()
    (tmp_path / "config.json").write_text(json.dumps({"draw_portraits": {"enabled": True}}))
    data = portraits.reference(cid)
    assert data and portraits.reference(cid) == data
    fetch.assert_called_once()
    portraits.INDEX.write_text(json.dumps({"arknights": "a" * 40}))
    fetch.side_effect = OSError()
    assert portraits.reference(cid) == data
    assert fetch.call_count == 2
