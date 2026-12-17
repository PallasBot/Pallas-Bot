"""Static representations with the same middleware and routes as production."""

from __future__ import annotations

import base64
import gzip
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from packages.pb_webui.config import Config
from packages.pb_webui.public import register_routes
from packages.pb_webui.static_encoding import DistAwareGZipMiddleware

if TYPE_CHECKING:
    from pathlib import Path

_CONTENT = b"console.log(12345);\n" * 300
_BROTLI = base64.b64decode("G28X+B0JNi7yLdzdRpQDjpkWLpUKbG/lclaFHFgj8OLd4gFAh5yOBw==")
_ASSET = "/pallas/assets/index-AbCdEf12.js"


@pytest.fixture
def static_app(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("packages.pb_webui.public.pb_webui_data_dir", lambda **kw: tmp_path)
    monkeypatch.setattr("packages.pb_webui.public.verify_session_token", lambda token: token == "allowed")
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_bytes(b"<!doctype html><title>protected</title>" + b" " * 2_000)
    (dist / "index.html.gz").write_bytes(gzip.compress((dist / "index.html").read_bytes()))
    (dist / "assets" / "index-AbCdEf12.js").write_bytes(_CONTENT)
    (dist / "assets" / "index-AbCdEf12.js.br").write_bytes(_BROTLI)
    (dist / "assets" / "index-AbCdEf12.js.gz").write_bytes(gzip.compress(_CONTENT))
    app = FastAPI()
    app.add_middleware(DistAwareGZipMiddleware)

    @app.get("/pallas/api/example")
    def _api():
        return {"text": "data" * 1000}

    register_routes(app, public_dir=dist, base="/pallas", plugin_config=Config())
    return TestClient(app), dist


@pytest.mark.parametrize(("accept", "encoding"), [
    ("gzip, br", "br"),
    ("br;q=0.3, GZIP;q=1", "gzip"),
    ("gzip;q=0, br;q=0.1", "br"),
    ("br;q=0, gzip;q=0", None),
    ("gzip;q=0.4, identity;q=0.5", None),
    ("*;q=0, gzip;q=0.4", "gzip"),
    ("br;q=bad, gzip;q=0.2", "gzip"),
    ("gzip;q=0, *;q=0.2", "br"),
    ("", None),
])
def test_asset_negotiation_delivers_the_correct_bytes(static_app, accept, encoding) -> None:
    client, _ = static_app
    with client.stream("GET", _ASSET, headers={"Accept-Encoding": accept}) as response:
        assert response.status_code == 200
        expected = {"br": _BROTLI, "gzip": gzip.compress(_CONTENT, mtime=0), None: _CONTENT}[encoding]
        raw = b"".join(response.iter_raw())
        if encoding == "gzip":
            assert gzip.decompress(raw) == _CONTENT
        else:
            assert raw == expected
        assert response.headers.get("content-encoding") == encoding
        assert response.headers["vary"].lower() == "accept-encoding"
        assert "javascript" in response.headers["content-type"]
        assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert int(response.headers["content-length"]) == len(raw)


def test_negotiated_representations_have_independent_validators(static_app) -> None:
    client, _ = static_app
    with client.stream("GET", _ASSET, headers={"Accept-Encoding": "br"}) as br_response:
        br_tag = br_response.headers["etag"]
    identity = client.get(_ASSET, headers={"Accept-Encoding": "identity", "If-None-Match": br_tag})
    assert identity.status_code == 200
    assert identity.headers["etag"] != br_tag
    response = client.get(_ASSET, headers={"Accept-Encoding": "br", "If-None-Match": br_tag})
    assert response.status_code == 304
    assert not response.content
    assert response.headers["vary"] == "Accept-Encoding"
    assert "immutable" in response.headers["cache-control"]


def test_missing_or_outside_sidecar_falls_back_to_dynamic_gzip_only_if_accepted(static_app, tmp_path) -> None:
    client, dist = static_app
    asset = dist / "assets" / "index-AbCdEf12.js"
    outside = tmp_path / "outside.br"
    outside.write_bytes(_BROTLI)
    asset.with_suffix(".js.br").unlink()
    asset.with_suffix(".js.br").symlink_to(outside)
    asset.with_suffix(".js.gz").unlink()
    response = client.get(_ASSET, headers={"Accept-Encoding": "br, gzip"})
    assert response.status_code == 200
    assert response.content == _CONTENT
    assert response.headers.get("content-encoding") == "gzip"
    tag = response.headers["etag"]
    assert tag.startswith('W/"')
    assert tag.endswith('-dynamic-gzip"')
    unchanged = client.get(_ASSET, headers={"Accept-Encoding": "gzip", "If-None-Match": tag})
    assert unchanged.status_code == 304
    assert unchanged.headers["vary"] == "Accept-Encoding"
    identity = client.get(_ASSET, headers={"Accept-Encoding": "gzip;q=0.3, identity;q=1", "If-None-Match": tag})
    assert identity.status_code == 200
    assert identity.headers.get("content-encoding") is None
    assert identity.headers["etag"] != tag
    no_gzip = client.get(_ASSET, headers={"Accept-Encoding": "gzip;q=0, br;q=1"})
    assert no_gzip.headers.get("content-encoding") is None
    encoded_only = client.get(_ASSET, headers={"Accept-Encoding": "br, gzip, identity;q=0"})
    assert encoded_only.status_code == 200
    assert encoded_only.headers["content-encoding"] == "gzip"
    assert encoded_only.content == _CONTENT
    rejected = client.get(_ASSET, headers={"Accept-Encoding": "br, gzip;q=0, identity;q=0"})
    assert rejected.status_code == 406
    assert rejected.headers["vary"] == "Accept-Encoding"
    ranged = client.get(_ASSET, headers={"Accept-Encoding": "gzip", "Range": "bytes=0-8"})
    assert ranged.status_code == 206
    assert ranged.content == _CONTENT[:9]
    assert ranged.headers.get("content-encoding") is None
    with client.stream("GET", _ASSET, headers={"Accept-Encoding": "gzip"}) as streamed:
        assert gzip.decompress(b"".join(streamed.iter_raw())) == _CONTENT
    # Existing ordinary JSON still takes the original dynamic compression path.
    api = client.get("/pallas/api/example", headers={"Accept-Encoding": "gzip"})
    assert api.headers["content-encoding"] == "gzip"
    assert api.json() == {"text": "data" * 1000}


def test_static_ranges_use_identity_or_a_full_encoded_object(static_app) -> None:
    client, _ = static_app
    response = client.get(_ASSET, headers={"Accept-Encoding": "gzip", "Range": "bytes=0-8"})
    assert response.status_code == 206
    assert response.content == _CONTENT[:9]
    assert "content-encoding" not in response.headers
    only_gzip = client.get(_ASSET, headers={"Accept-Encoding": "gzip, identity;q=0", "Range": "bytes=0-8"})
    assert only_gzip.status_code == 200
    assert only_gzip.content == _CONTENT
    assert only_gzip.headers["content-encoding"] == "gzip"


def test_negotiation_does_not_bypass_spa_auth_or_cache_html(static_app) -> None:
    client, _ = static_app
    for target in ("/pallas/", "/pallas/index.html", "/pallas/preferences"):
        redirect = client.get(target, headers={"Accept-Encoding": "gzip"}, follow_redirects=False)
        assert redirect.is_redirect
        assert "/pallas/login" in redirect.headers["location"]
    for target in ("/pallas/index.html.gz", _ASSET + ".br", _ASSET + ".gz"):
        direct = client.get(target, follow_redirects=False)
        assert direct.status_code == 404
    login = client.get("/pallas/login", headers={"Accept-Encoding": "gzip"})
    assert login.status_code == 200
    assert login.headers["content-encoding"] == "gzip"
    assert "no-store" in login.headers["cache-control"]
    assert "text/html" in login.headers["content-type"]
    authorized = client.get("/pallas/?token=allowed", headers={"Accept-Encoding": "gzip", "If-None-Match": "*"})
    assert authorized.status_code == 200
    assert authorized.content == login.content
    assert authorized.headers["content-encoding"] == "gzip"
    assert "set-cookie" in authorized.headers
    assert authorized.headers["vary"] == "Accept-Encoding"
