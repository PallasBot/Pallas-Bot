"""静态资源缩略图协议、磁盘限额与异常降级。"""

from __future__ import annotations

import asyncio
import errno
import io
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from starlette.requests import Request

from packages.pb_webui import asset_thumbnails as thumbs
from packages.pb_webui.config import Config
from packages.pb_webui.public import register_routes
from pallas.console.webui import plugin_package_assets


@pytest.fixture
def assets(tmp_path, monkeypatch):
    public = tmp_path / "public"
    public.mkdir()
    (public / "index.html").write_text("<!doctype html><title>spa</title>")
    package = tmp_path / "package"
    (package / "assets").mkdir(parents=True)
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr("packages.pb_webui.public.pb_webui_data_dir", lambda *, create=True: data)
    monkeypatch.setattr(plugin_package_assets, "plugin_roots_for_id", lambda _pid: [package])
    app = FastAPI()
    register_routes(app, public_dir=public, base="/pallas", plugin_config=Config(pallas_webui_dev_mode=False))
    return package / "assets", data / "store-assets", data / "asset-thumbnails", TestClient(app)


def make_image(path: Path, *, size=(800, 400), color=(55, 110, 200, 120)):
    path.parent.mkdir(parents=True, exist_ok=True)
    with Image.new(
        "RGB" if path.suffix == ".jpg" else "RGBA", size, color[:3] if path.suffix == ".jpg" else color
    ) as image:
        image.save(path)
    return path


def decode(content):
    with Image.open(io.BytesIO(content)) as image:
        return image.format, image.size, image.convert("RGBA").getpixel((0, 0))


def test_both_asset_paths_preserve_original_and_return_bounded_transparent_png(assets):
    package, store, cache, client = assets
    sources = [
        (make_image(package / "cover.png"), "/pallas/plugin-assets/demo/assets/cover.png", (128, 64), (384, 192), 120),
        (make_image(store / "cover" / "demo.webp"), "/pallas/store-assets/cover/demo.webp", (128, 64), (384, 192), 120),
        (make_image(package / "cover.jpg"), "/pallas/plugin-assets/demo/assets/cover.jpg", (128, 64), (384, 192), 255),
        (
            make_image(store / "icon" / "small.png", size=(24, 60)),
            "/pallas/store-assets/icon/small.png",
            (24, 60),
            (24, 60),
            120,
        ),
    ]
    for source, url, small, large, alpha in sources:
        original = source.read_bytes()
        assert client.get(url).content == original
        assert client.get(url + "?pb_thumb=127").content == original
        assert client.get(url + "?pb_thumb=128&pb_thumb=384").content == original
        for size, expected in [(128, small), (384, large)]:
            response = client.get(f"{url}?pb_thumb={size}")
            assert response.status_code == 200
            assert response.headers["content-type"] == "image/png"
            fmt, dimensions, pixel = decode(response.content)
            assert fmt == "PNG" and dimensions == expected and pixel[3] == alpha
            assert source.read_bytes() == original
            assert response.headers["cache-control"] == "public, no-cache"
            assert (
                client.get(f"{url}?pb_thumb={size}", headers={"If-None-Match": response.headers["etag"]}).status_code
                == 304
            )
    assert len(list(cache.glob("*.png"))) == 8
    assert client.head("/pallas/store-assets/cover/demo.webp?pb_thumb=128").headers["content-length"] == str(
        len(client.get("/pallas/store-assets/cover/demo.webp?pb_thumb=128").content)
    )
    # 路由鉴权保持原样：资源公开但页面仍需登录。
    assert client.get("/pallas/", follow_redirects=False).status_code == 307


def test_updated_source_new_thumbnail_and_conditional_request(assets, monkeypatch):
    package, _, cache, client = assets
    path = make_image(package / "cover.png", color=(255, 0, 0, 255))
    url = "/pallas/plugin-assets/demo/assets/cover.png?pb_thumb=128"
    first = client.get(url)
    with monkeypatch.context() as patch:
        patch.setattr(thumbs, "_render", lambda *_: pytest.fail("cache should be reused"))
        assert client.get(url).content == first.content
    cached_file = next(cache.glob("*.png"))
    cached_file.write_bytes(b"\x89PNG\r\n\x1a\nbroken")
    assert client.get(url).content == first.content
    assert cached_file.read_bytes() == first.content
    old = path.stat().st_mtime_ns
    make_image(path, color=(0, 255, 0, 255))
    os.utime(path, ns=(old + 1_000_000_000, old + 1_000_000_000))
    newer = client.get(url, headers={"If-None-Match": first.headers["etag"]})
    assert newer.status_code == 200 and newer.headers["etag"] != first.headers["etag"]
    assert decode(newer.content)[2] == (0, 255, 0, 255)
    assert len(list(cache.glob("*.png"))) == 2


def test_original_fallback_and_safe_resolution(assets, tmp_path, monkeypatch):
    package, store, cache, client = assets
    broken = package / "cover.png"
    broken.write_bytes(b"broken png")
    svg = package / "icon.svg"
    svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    gif = store / "cover" / "animated.gif"
    gif.parent.mkdir()
    with Image.new("RGB", (20, 20), "red") as first, Image.new("RGB", (20, 20), "blue") as second:
        first.save(gif, save_all=True, append_images=[second], duration=100, loop=0)
        webp = gif.with_suffix(".webp")
        first.save(webp, save_all=True, append_images=[second], duration=100, loop=0, lossless=True)
    readme = store / "readme" / "demo.md"
    readme.parent.mkdir()
    readme.write_text("# README")
    # README 图像不经过缩略图转换。
    doc_img = make_image(store / "readme" / "doc.png")
    for path, url in [
        (broken, "/pallas/plugin-assets/demo/assets/cover.png"),
        (svg, "/pallas/plugin-assets/demo/assets/icon.svg"),
        (gif, "/pallas/store-assets/cover/animated.gif"),
        (webp, "/pallas/store-assets/cover/animated.webp"),
        (readme, "/pallas/store-assets/readme/demo.md"),
        (doc_img, "/pallas/store-assets/readme/doc.png"),
    ]:
        response = client.get(url + "?pb_thumb=128")
        assert response.status_code == 200 and response.content == path.read_bytes()
    valid = make_image(store / "cover" / "limited.png")
    url = "/pallas/store-assets/cover/limited.png?pb_thumb=384"
    with monkeypatch.context() as patch:
        patch.setattr(thumbs, "_MAX_SOURCE_PIXELS", 100)
        assert client.get(url).content == valid.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(thumbs, "_MAX_SOURCE_BYTES", 10)
        assert client.get(url).content == valid.read_bytes()
    outside = make_image(tmp_path / "private.png")
    broken.unlink()
    try:
        broken.symlink_to(outside)
        (store / "cover" / "private.png").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不支持符号链接")
    for url in [
        "/pallas/plugin-assets/demo/assets/cover.png",
        "/pallas/plugin-assets/demo/private.png",
        "/pallas/store-assets/cover/private.png",
        "/pallas/store-assets/cover/%2e%2e/%2e%2e/private.png",
    ]:
        assert client.get(url + "?pb_thumb=128").status_code == 404
    assert list(cache.glob("*.png")) == []


def test_disk_cache_is_bounded_and_disk_failure_returns_small_image(tmp_path, monkeypatch):
    cache_dir = tmp_path / "thumbs"
    cache = thumbs.AssetThumbnailCache(cache_dir)
    source = make_image(tmp_path / "cover.png")
    small = cache.get(source, 128)
    assert small is not None
    # 一次只容纳一项，字节预算同样生效。
    monkeypatch.setattr(thumbs, "_MAX_CACHE_ENTRIES", 1)
    large = cache.get(source, 384)
    assert large is not None and len(list(cache_dir.glob("*.png"))) == 1
    monkeypatch.setattr(thumbs, "_MAX_CACHE_BYTES", 1)
    assert cache.get(source, 128) is not None and list(cache_dir.glob("*.png")) == []
    monkeypatch.setattr(thumbs, "_MAX_CACHE_BYTES", 1_000_000)
    monkeypatch.setattr(thumbs.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    assert decode(cache.get(source, 128)[0])[1] == (128, 64)
    assert list(cache_dir.glob("*.png")) == []
    monkeypatch.setattr(thumbs.shutil, "disk_usage", lambda _: SimpleNamespace(free=10**9))

    def disk_full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(thumbs.tempfile, "NamedTemporaryFile", disk_full)
    assert decode(cache.get(source, 384)[0])[1] == (384, 192)
    assert list(cache_dir.glob("*.png")) == []

    target = tmp_path / "unrelated"
    target.mkdir()
    symlink = tmp_path / "linked-cache"
    try:
        symlink.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        return
    assert thumbs.AssetThumbnailCache(symlink).get(source, 128) is not None
    assert list(target.iterdir()) == []


@pytest.mark.asyncio
async def test_thumbnail_work_is_off_loop_and_limited(tmp_path, monkeypatch):
    cache = thumbs.AssetThumbnailCache(tmp_path / "thumbs")
    main_thread = threading.get_ident()
    active = maximum = 0
    lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def slow(_source, _size):
        nonlocal active, maximum
        assert threading.get_ident() != main_thread
        with lock:
            active += 1
            maximum = max(active, maximum)
            if active == 2:
                entered.set()
        assert release.wait(timeout=4)
        with lock:
            active -= 1
        return None

    monkeypatch.setattr(cache, "get", slow)
    request = Request({"type": "http", "method": "GET", "headers": [], "query_string": b""})
    tasks = [asyncio.create_task(cache.response(request, tmp_path / "cover.png", 128)) for _ in range(5)]
    try:
        for _ in range(100):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set() and maximum == 2
    finally:
        release.set()
        assert await asyncio.gather(*tasks) == [None] * 5
    assert maximum == 2
