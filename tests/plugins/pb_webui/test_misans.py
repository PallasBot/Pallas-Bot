from hashlib import sha256
from zipfile import ZipFile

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
        if url.endswith(".pdf"):
            path.write_bytes(license_pdf)
        else:
            with ZipFile(path, "w") as archive:
                archive.writestr("MiSans/可变字体/MiSansVF.ttf", font if len(calls) > 2 else b"invalid")
                archive.writestr("../unexpected", b"other")

    monkeypatch.setattr(misans, "sync_stream_download_to_file", download)
    with pytest.raises(ValueError):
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
