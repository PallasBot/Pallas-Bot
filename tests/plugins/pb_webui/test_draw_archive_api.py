from __future__ import annotations

import hashlib
import io
import json
import time

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from packages.pb_webui import draw_archive_api as gallery
from packages.pb_webui.config import Config
from packages.pb_webui.media_tasks_api import register_media_tasks_router
from pallas.core.platform.ai_callback import media_task_ledger as ledger


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setattr(gallery, "DATA_ROOT", tmp_path)
    directory = tmp_path / "draw" / "draw_archive"
    directory.mkdir(parents=True)
    now = time.time()
    record = {
        "request_id": "draw-1",
        "capability": "draw",
        "state": "succeeded",
        "bot_id": 10,
        "group_id": 20,
        "user_id": 30,
        "submitted_at": now - 1,
        "updated_at": now,
    }
    task_key = hashlib.sha256(
        json.dumps(
            [record[key] for key in ("request_id", "bot_id", "group_id", "user_id", "submitted_at")],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    linked = directory / f"{int(now * 1000)}_20_30_10_{task_key}_{'a' * 32}.png"
    legacy = directory / f"{int((now - 10) * 1000)}_40_50.png"
    with Image.new("RGB", (700, 350), "red") as image:
        image.save(linked, "JPEG")  # historical suffix is always .png, even for JPEG
        image.save(legacy, "PNG")
    external = tmp_path / "outside.png"
    external.write_bytes(legacy.read_bytes())
    (directory / f"{int((now - 20) * 1000)}_60_70.png").symlink_to(external)
    (directory / "index.json").write_text(json.dumps([{"path": str(external)}]))
    app = FastAPI()
    router = APIRouter()
    gallery.register_draw_archive_router(router, x="/api", plugin_config=Config())
    register_media_tasks_router(router, x="/api", plugin_config=Config())
    app.include_router(router)

    monkeypatch.setattr(
        ledger,
        "get_media_task",
        lambda task_id, **scope: (
            record
            if task_id == "draw-1"
            and (scope.get("bot_id") is None or scope["bot_id"] == 10)
            and (scope.get("group_id") is None or scope["group_id"] == 20)
            else None
        ),
    )
    enabled = {"value": False}
    monkeypatch.setattr(
        ledger,
        "read_media_task_body",
        lambda _: {"input_text": "a picture", "expires_at": now + 100} if enabled["value"] else None,
    )

    def auth(_config, *, x_pallas_token, token):
        if x_pallas_token != "test":
            raise HTTPException(status_code=403)

    monkeypatch.setattr(gallery, "check_pallas_write_token", auth)
    return TestClient(app), linked, legacy, external, enabled


def test_gallery_filters_thumbnail_download_delete_restore_and_path_safety(archive):
    client, linked, legacy, external, _ = archive
    response = client.get("/api/draw-archive")
    assert response.headers["cache-control"] == "private, no-store"
    data = response.json()["data"]
    assert data["total"] == 2
    first, second = data["items"]
    assert first["bot_id"] == "10"
    assert second["bot_id"] is None
    assert "path" not in first
    assert "task_key" not in first
    assert client.get("/api/draw-archive", params={"bot_id": "10", "group_id": "20", "limit": 1}).json()["data"][
        "items"
    ] == [first]
    assert client.get("/api/draw-archive", params={"user_id": "50"}).json()["data"]["items"] == [second]
    url = f"/api/draw-archive/{first['id']}/image"
    preview = client.get(url, params={"thumbnail": True})
    with Image.open(io.BytesIO(preview.content)) as image:
        assert image.size == (384, 192)
    download = client.get(url, params={"download": True})
    assert download.content == linked.read_bytes()
    assert download.headers["content-type"] == "image/jpeg"
    assert "attachment" in download.headers["content-disposition"]
    assert client.get("/api/draw-archive/index.json/image").status_code == 404
    assert client.post("/api/draw-archive/delete", json={"ids": [first["id"]]}).status_code == 403
    assert linked.exists()
    assert (
        client.post("/api/draw-archive/delete", headers={"X-Pallas-Token": "test"}, json={"ids": [first["id"]]}).json()[
            "data"
        ]["removed"]
        == 1
    )
    assert not linked.exists()
    assert legacy.exists()
    assert external.exists()
    assert client.get(url).status_code == 404
    assert (
        client.post(
            "/api/draw-archive/restore",
            headers={"X-Pallas-Token": "test"},
            json={"ids": [first["id"]]},
        ).json()["data"]["restored"]
        == 1
    )
    assert linked.exists()
    assert client.get(url).status_code == 200


def test_exact_scoped_task_image_requires_live_body(archive):
    client, linked, _, _, enabled = archive
    url = "/api/llm/media-tasks/draw-1"
    assert client.get(url).json()["data"]["generated_image"] is False
    assert client.get(url + "/draw-image").status_code == 404
    enabled["value"] = True
    assert client.get(url).json()["data"]["generated_image"] is True
    assert client.get(url + "/draw-image", params={"group_id": 99}).status_code == 404
    assert client.get(url + "/draw-image").content == linked.read_bytes()
    enabled["value"] = False
    assert client.get(url + "/draw-image").status_code == 404
