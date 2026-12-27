from hashlib import sha256
from io import BytesIO
from os import urandom
from zipfile import ZipFile

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from packages.pb_webui import misans
from packages.pb_webui.config import Config
from packages.pb_webui.public import register_routes


def test_misans_install_and_serve(tmp_path, monkeypatch):
    font = b"variable font"
    license_pdf = b"license"
    monkeypatch.setattr(misans, "FONT_SHA", sha256(font).hexdigest())
    monkeypatch.setattr(misans, "LICENSE_SHA", sha256(license_pdf).hexdigest())
    monkeypatch.setattr("packages.pb_webui.public.pb_webui_data_dir", lambda **kwargs: tmp_path)
    app = FastAPI()
    register_routes(app, public_dir=tmp_path / "dist", base="/console", plugin_config=Config())
    client = TestClient(app)
    url = "/console/fonts/misans/MiSans-VF-0ddef9064899.ttf"
    css = "/console/fonts/misans/font.css"
    assert client.get(css).text == ""
    assert client.get(url).status_code == 404
    calls = []

    def download(url, path, **kwargs):
        calls.append(url)
        assert url.endswith(".pdf")
        path.write_bytes(license_pdf)

    def download_face(path, on_progress):
        calls.append("face")
        path.write_bytes(font if len(calls) > 2 else b"invalid")

    monkeypatch.setattr(misans, "sync_stream_download_to_file", download)
    monkeypatch.setattr(misans, "download_misans_face", download_face)
    with pytest.raises(ValueError, match="SHA-256"):
        misans.ensure_misans(tmp_path)
    assert client.get(url).status_code == 404
    misans.ensure_misans(tmp_path)
    misans.ensure_misans(tmp_path)
    assert len(calls) == 4
    assert (tmp_path / "fonts/misans/LICENSE.pdf").read_bytes() == license_pdf
    assert not list(tmp_path.rglob("unexpected"))
    response = client.get(url)
    assert url.split("/")[-1] in client.get(css).text
    assert response.content == font
    assert response.headers["content-type"] == "font/ttf"
    assert "immutable" in response.headers["cache-control"]


def test_font_download_reads_only_official_zip_ranges(tmp_path, monkeypatch):
    font = urandom(256 * 1024)
    archive = BytesIO()
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("unrelated.bin", urandom(2 * 1024 * 1024))
        bundle.writestr(misans.FONT_MEMBER, font)
        bundle.writestr("../unexpected", b"other")
    source = archive.getvalue()
    requests = []
    transferred = 0

    def respond(request):
        nonlocal transferred
        assert str(request.url) == f"{misans.OFFICIAL}/MiSans.zip"
        assert request.headers["accept-encoding"] == "identity"
        byte_range = request.headers["range"].removeprefix("bytes=")
        if byte_range.startswith("-"):
            start, end = max(0, len(source) - int(byte_range[1:])), len(source) - 1
        else:
            start, end = map(int, byte_range.split("-"))
            assert request.headers["if-range"] == '"fixture-etag"'
        payload = source[start : end + 1]
        requests.append(byte_range)
        transferred += len(payload)
        return httpx.Response(
            206,
            headers={
                "Content-Range": f"bytes {start}-{end}/{len(source)}",
                "ETag": '"fixture-etag"',
            },
            content=payload,
        )

    client = httpx.Client
    monkeypatch.setattr(misans.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(respond)))
    path = tmp_path / "font.ttf"
    progress = []
    misans.download_misans_face(path, progress.append)
    assert path.read_bytes() == font
    assert len(requests) >= 2
    assert transferred < len(source) // 2
    assert progress[-1]["received"] == transferred
    assert not list(tmp_path.rglob("unexpected"))


@pytest.mark.parametrize(
    ("status", "headers", "body"),
    [
        (200, {}, b"full archive"),
        (206, {"Content-Range": "bytes 0-1/100"}, b"no"),
        (206, {"Content-Range": "bytes 0-9/10"}, b"short"),
    ],
)
def test_font_range_rejects_unsafe_or_incomplete_response(status, headers, body, tmp_path, monkeypatch):
    client = httpx.Client
    transport = httpx.MockTransport(lambda _: httpx.Response(status, headers=headers, content=body))
    monkeypatch.setattr(misans.httpx, "Client", lambda **kwargs: client(transport=transport))
    path = tmp_path / "font.ttf"
    with pytest.raises(ValueError, match="分段"):
        misans.download_misans_face(path, None)
    assert not path.exists()
