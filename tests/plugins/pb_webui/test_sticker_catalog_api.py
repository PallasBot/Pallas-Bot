from __future__ import annotations

import io

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin

from packages.pb_webui import extended_api as mod
from packages.pb_webui.config import Config
from pallas.core.foundation import db
from pallas.core.foundation.db import blob_store
from pallas.product.llm.sticker_labels import StickerSemanticLabel, content_hash_for_bytes

_BASE = "/pallas/api/common-config/llm/persona/sticker-labels/items"


class FakeLabels:
    def __init__(self, labels: list[StickerSemanticLabel]) -> None:
        self.rows = {label.content_hash: label for label in labels}
        self.last_query = None

    async def list_labels(self, **kwargs):
        self.last_query = kwargs
        return list(self.rows.values())

    async def get(self, content_hash: str) -> StickerSemanticLabel | None:
        return self.rows.get(content_hash)


def _build_client(monkeypatch, *, allow: bool = True) -> TestClient:
    def guard(*_args, **_kwargs):
        if not allow:
            raise HTTPException(status_code=401, detail="Invalid token")

    monkeypatch.setattr(mod, "_require_pallas_token_configured", guard)
    app = FastAPI()
    mod.register_extended_api(app, api_base="/pallas/api", plugin_config=Config(), enable_runtime_hooks=False)
    return TestClient(app)


def _png(color: str) -> bytes:
    buf = io.BytesIO()
    meta = PngImagePlugin.PngInfo()
    meta.add_text("comment", "provisioning-test-metadata")
    Image.new("RGB", (320, 200), color=color).save(buf, format="PNG", pnginfo=meta)
    return buf.getvalue()


def test_catalog_uses_existing_access_guard(monkeypatch) -> None:
    client = _build_client(monkeypatch, allow=False)
    assert client.get(_BASE).status_code == 401
    assert client.get(f"{_BASE}/{'a' * 64}/preview").status_code == 401


def test_catalog_lists_labels_with_bounded_clean_preview(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(blob_store, "_BLOB_ROOT", tmp_path / "blobs")
    sticker, ordinary = _png("red"), _png("blue")
    sticker_hash, ordinary_hash = content_hash_for_bytes(sticker), content_hash_for_bytes(ordinary)
    blob_store.write_image_blob(sticker_hash, sticker)
    blob_store.write_image_blob(ordinary_hash, ordinary)
    labels = FakeLabels([
        StickerSemanticLabel(content_hash=sticker_hash, is_sticker=True, caption="猫猫摆手", confidence=0.35),
        StickerSemanticLabel(content_hash=ordinary_hash, is_sticker=False, caption="普通照片不显示"),
    ])
    monkeypatch.setattr(db, "make_sticker_label_repository", lambda: labels)
    client = _build_client(monkeypatch)
    response = client.get(_BASE, params={"status": "all", "q": "猫", "limit": 1, "offset": 2})
    assert response.status_code == 200
    assert labels.last_query["status"] == "all"
    assert labels.last_query["query"] == "猫"
    assert labels.last_query["offset"] == 2
    assert labels.last_query["limit"] == 2
    data = response.json()["data"]
    assert data["has_more"] is True
    assert data["items"][0]["content_hash"] == sticker_hash
    assert data["items"][0]["needs_review"] is True
    assert data["items"][0]["has_preview"] is True
    items = client.get(_BASE).json()["data"]["items"]
    assert items[1]["description"] == ""
    assert items[1]["has_preview"] is False

    thumbnail = client.get(f"{_BASE}/{sticker_hash}/preview")
    assert thumbnail.status_code == 200
    assert thumbnail.headers["content-type"] == "image/png"
    assert thumbnail.headers["cache-control"] == "private, no-store"
    assert thumbnail.headers["x-content-type-options"] == "nosniff"
    with Image.open(io.BytesIO(thumbnail.content)) as image:
        assert image.size == (192, 120)
        assert image.info == {}
    assert client.get(f"{_BASE}/{ordinary_hash}/preview").status_code == 404
    assert client.get(f"{_BASE}/not-a-hash/preview").status_code == 422
    assert client.get(f"{_BASE}/{'f' * 64}/preview").status_code == 404
    assert client.get(_BASE, params={"limit": 10000}).status_code == 422


def test_preview_rejects_stale_hash_and_symlink(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(blob_store, "_BLOB_ROOT", tmp_path / "blobs")
    original, different = _png("green"), _png("blue")
    expected = content_hash_for_bytes(original)
    labels = FakeLabels([StickerSemanticLabel(content_hash=expected, is_sticker=True)])
    monkeypatch.setattr(db, "make_sticker_label_repository", lambda: labels)
    client = _build_client(monkeypatch)

    blob_store.write_image_blob(expected, different)
    assert client.get(f"{_BASE}/{expected}/preview").status_code == 404
    path = blob_store.image_blob_abs_path(expected)
    path.unlink()
    outside = tmp_path / "outside.png"
    outside.write_bytes(original)
    path.symlink_to(outside)
    assert client.get(f"{_BASE}/{expected}/preview").status_code == 404
