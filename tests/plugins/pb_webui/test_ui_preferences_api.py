"""UI preferences CAS, private wallpaper and failed-write recovery."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from packages.pb_webui import ui_preferences_api as prefs
from packages.pb_webui.config import Config
from packages.pb_webui.extended_api import register_extended_api

BASE = "/pallas/api/preferences"
HEADERS = {"X-Pallas-Token": "test-ui-token"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(prefs, "pb_webui_data_dir", lambda **_: tmp_path)
    from packages.pb_webui import extended_common

    monkeypatch.setattr(extended_common, "current_http_request", lambda: SimpleNamespace(cookies={}, client=None))
    monkeypatch.setattr(extended_common, "is_console_auth_configured", lambda: True)
    monkeypatch.setattr(
        extended_common, "extract_session_from_request", lambda **kwargs: kwargs["header_token"] == "test-ui-token"
    )
    app = FastAPI()
    register_extended_api(
        app, api_base="/pallas/api", plugin_config=Config(pallas_webui_dev_mode=False), enable_runtime_hooks=False
    )
    return TestClient(app)


def test_font_install_requires_consent_and_shares_active_download(client, monkeypatch):
    from threading import Event

    from packages.pb_webui import misans

    url = f"{BASE}/misans"
    release = Event()
    started = Event()
    calls = []

    def install(directory, on_progress):
        calls.append(directory)
        on_progress({"event": "percent", "milestone_percent": 50, "received": 10, "total": 20})
        started.set()
        release.wait(5)

    monkeypatch.setattr(misans, "ensure_misans", install)
    consent = {"accepted": True}
    with client:
        assert client.post(url, json=consent).status_code == 401
        assert client.post(url, headers=HEADERS, json={"accepted": False}).status_code == 422
        assert client.get(url, headers=HEADERS).json()["status"] == "idle"
        try:
            assert client.post(url, headers=HEADERS, json=consent).json()["status"] == "running"
            assert started.wait(2)
            assert client.post(url, headers=HEADERS, json=consent).json()["percent"] == 50
            assert len(calls) == 1
        finally:
            release.set()


def image_data(fmt="PNG", size=(12, 20)):
    buf = BytesIO()
    Image.new("RGB", size, "blue").save(buf, format=fmt)
    return buf.getvalue()


def get(client):
    response = client.get(f"{BASE}/ui", headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def upload(client, revision, content):
    return client.post(
        f"{BASE}/wallpaper",
        headers=HEADERS,
        data={"revision": revision or ""},
        files={"file": ("cover.dat", content, "text/plain")},
    )


def test_authenticated_read_defaults_and_cas(client, tmp_path):
    assert client.get(f"{BASE}/ui").status_code == 401
    assert client.patch(f"{BASE}/ui", json={"revision": None}).status_code == 401
    assert (
        client.post(f"{BASE}/wallpaper", data={"revision": ""}, files={"file": ("test.png", image_data())}).status_code
        == 401
    )
    s = get(client)
    assert not s["initialized"]
    assert s["revision"] is None
    assert not (tmp_path / "ui-preferences").exists()
    assert s["prefs"]["controlRadius"] == 10
    assert s["prefs"]["tablePageSize"] == 12
    patch = {"revision": None, "prefs": {"theme": "dark", "tablePageSize": 24, "controlRadius": 16}}
    first = client.patch(f"{BASE}/ui", headers=HEADERS, json=patch)
    assert first.status_code == 200, first.text
    assert first.json()["data"]["prefs"]["radius"] == "round"
    assert first.json()["data"]["prefs"]["tablePageSize"] == 24
    assert client.patch(f"{BASE}/ui", headers=HEADERS, json=patch).status_code == 409
    assert get(client) == first.json()["data"]
    assert get(client)["wallpaper"]["scrim"] == 80
    for scrim in (0, 40, 100):
        changed = client.patch(
            f"{BASE}/ui", headers=HEADERS, json={"revision": get(client)["revision"], "wallpaper": {"scrim": scrim}}
        )
        assert changed.status_code == 200
        assert get(client)["wallpaper"]["scrim"] == scrim
    for radius, glass_blur, opacity, shadow, wallpaper_blur in ((0, 0, 0.0, 0.0, 0), (24, 60, 1.0, 2.5, 48)):
        visual = {
            "controlRadius": radius, "glassBlur": glass_blur,
            "cardGlassOpacity": opacity, "shadowIntensity": shadow,
        }
        changed = client.patch(
            f"{BASE}/ui", headers=HEADERS,
            json={"revision": get(client)["revision"], "prefs": visual, "wallpaper": {"blur": wallpaper_blur}},
        )
        assert changed.status_code == 200
        state = get(client)
        assert all(state["prefs"][key] == value for key, value in visual.items())
        assert state["wallpaper"]["blur"] == wallpaper_blur
    liquid = client.patch(
        f"{BASE}/ui", headers=HEADERS, json={"revision": get(client)["revision"], "prefs": {"surfaceStyle": "liquid"}}
    )
    assert liquid.status_code == 200
    assert get(client)["prefs"]["surfaceStyle"] == "liquid"
    for bad in [
        {"prefs": {"controlRadius": 25}},
        {"prefs": {"controlRadius": -1}},
        {"prefs": {"glassBlur": 61}},
        {"prefs": {"shadowIntensity": 2.6}},
        {"prefs": {"theme": "evil"}},
        {"prefs": {"theme": None}},
        {"prefs": {"sidebarCollapsed": "true"}},
        {"wallpaper": {"image": "https://example.com"}},
        {"prefs": {"cardGlassOpacity": 1.01}},
        {"wallpaper": {"blur": 49}},
        {"wallpaper": {"scrim": -1}},
        {"wallpaper": {"scrim": 101}},
        {"prefs": {"unknown": True}},
    ]:
        assert (
            client.patch(f"{BASE}/ui", headers=HEADERS, json={"revision": get(client)["revision"], **bad}).status_code
            == 422
        )


def test_upload_private_image_and_preset_delete(client, tmp_path):
    for fmt in ("PNG", "JPEG", "WEBP", "AVIF", "BMP", "GIF"):
        response = upload(client, get(client)["revision"], image_data(fmt))
        assert response.status_code == 200, response.text
        state = response.json()["data"]
        image = state["wallpaper"]["image"]
        url = f"{BASE}/wallpaper/image?revision={image['revision']}"
        assert client.get(url).status_code == 401
        assert client.get(f"{BASE}/wallpaper/image?revision=../../secret", headers=HEADERS).status_code == 422
        result = client.get(url, headers=HEADERS)
        assert result.status_code == 200
        assert result.headers["cache-control"] == "private, no-store"
        assert len(result.content) == image["size"]
        with Image.open(BytesIO(result.content)) as normalized:
            assert normalized.format == "WEBP"
            assert normalized.size == (12, 20)
        assert len(list((tmp_path / "ui-preferences").glob("*.webp"))) == 1
    animation = BytesIO()
    Image.new("RGB", (12, 20), "blue").save(
        animation, format="GIF", save_all=True, append_images=[Image.new("RGB", (12, 20), "red")], duration=100
    )
    animated = upload(client, get(client)["revision"], animation.getvalue()).json()["data"]["wallpaper"]["image"]
    url = f"{BASE}/wallpaper/image?revision={animated['revision']}"
    with Image.open(BytesIO(client.get(url, headers=HEADERS).content)) as single:
        assert not getattr(single, "is_animated", False)
        assert single.convert("RGB").getpixel((0, 0))[2] > 200
    assert upload(client, None, image_data()).status_code == 409
    state = get(client)
    changed = client.patch(
        f"{BASE}/ui", headers=HEADERS, json={"revision": state["revision"], "wallpaper": {"scrim": 85}}
    )
    assert changed.json()["data"]["wallpaper"]["image"] == state["wallpaper"]["image"]
    state = changed.json()["data"]
    cleared = client.patch(
        f"{BASE}/ui", headers=HEADERS, json={"revision": state["revision"], "wallpaper": {"preset": "none"}}
    )
    assert cleared.json()["data"]["wallpaper"]["image"] is None
    assert client.get(url, headers=HEADERS).status_code == 404
    assert upload(client, cleared.json()["data"]["revision"], image_data()).status_code == 200
    revision = get(client)["revision"]
    deleted = client.request("DELETE", f"{BASE}/wallpaper", headers=HEADERS, json={"revision": revision})
    assert deleted.json()["data"]["wallpaper"] == {
        "image": None,
        "preset": "none",
        "fit": "cover",
        "blur": 0,
        "scrim": 85,
    }


def test_invalid_image_and_size_guard(client, monkeypatch):
    assert upload(client, None, b"<svg></svg>").status_code == 422
    assert upload(client, None, b"bad").status_code == 422
    assert upload(client, None, b"x" * (20 * 1024 * 1024 + 1)).status_code == 413
    monkeypatch.setattr(prefs, "_MAX_PIXELS", 100)
    assert upload(client, None, image_data()).status_code == 413
    monkeypatch.setattr(prefs, "_MAX_BYTES", 10)
    assert upload(client, None, image_data()).status_code == 413
    monkeypatch.setattr(prefs, "_MAX_BODY", 20)
    assert upload(client, None, image_data()).status_code == 413
    # Misleading length cannot bypass actual streamed byte limit.
    oversized = client.post(
        f"{BASE}/wallpaper",
        headers={**HEADERS, "Content-Type": "multipart/form-data; boundary=test", "Content-Length": "1"},
        content=b"--test\r\n" + b"a" * 200,
    )
    assert oversized.status_code == 413
    assert not get(client)["initialized"]


def test_storage_failure_preserves_old_image(client, monkeypatch):
    state = upload(client, None, image_data()).json()["data"]
    image = state["wallpaper"]["image"]
    old_write = prefs._write

    def failing_write(path, data):
        if path.name == "prefs.json":
            raise OSError("disk full")
        old_write(path, data)

    monkeypatch.setattr(prefs, "_write", failing_write)
    assert upload(client, state["revision"], image_data("JPEG")).status_code == 503
    assert get(client) == state
    assert client.get(f"{BASE}/wallpaper/image?revision={image['revision']}", headers=HEADERS).status_code == 200
    monkeypatch.setattr(prefs, "_write", old_write)
    assert upload(client, state["revision"], image_data("JPEG")).status_code == 200


def test_concurrent_initial_cas(client):
    def patch(theme):
        return client.patch(
            f"{BASE}/ui", headers=HEADERS, json={"revision": None, "prefs": {"theme": theme}}
        ).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(patch, ["dark", "light"])) == [200, 409]


def test_custom_accent_roundtrip_and_legacy_patch(client, tmp_path):
    state = get(client)
    assert state["prefs"]["accentPreset"] == "violet"
    assert state["prefs"]["customAccent"] == "#A78BFA"

    # Existing deployments do not yet have customAccent; GET migrates in
    # memory only, retaining the original revision and every other preference.
    root = tmp_path / "ui-preferences"
    root.mkdir()
    path = root / "prefs.json"
    state["prefs"].pop("customAccent")
    state["prefs"]["accentPreset"] = "emerald"
    state["initialized"] = True
    state["revision"] = "0" * 32
    import json

    path.write_text(json.dumps(state), encoding="utf-8")
    legacy_bytes = path.read_bytes()
    migrated = get(client)
    assert migrated["prefs"]["accentPreset"] == "emerald"
    assert migrated["prefs"]["customAccent"] == "#A78BFA"
    assert migrated["revision"] == state["revision"]
    assert path.read_bytes() == legacy_bytes

    response = client.patch(
        f"{BASE}/ui",
        headers=HEADERS,
        json={"revision": migrated["revision"], "prefs": {"accentPreset": "custom", "customAccent": "#12abEF"}},
    )
    assert response.status_code == 200
    saved = response.json()["data"]
    assert saved["prefs"]["accentPreset"] == "custom"
    assert saved["prefs"]["customAccent"] == "#12ABEF"
    assert get(client) == saved
    assert json.loads(path.read_bytes())["prefs"]["customAccent"] == "#12ABEF"

    # Older WebUI clients normalize unknown colors to violet and submit full
    # preferences without the custom color key. Their unrelated edits must not
    # discard the saved custom color.
    old_prefs = dict(saved["prefs"])
    old_prefs.pop("customAccent")
    old_prefs.update(accentPreset="violet", tablePageSize=25)
    older = client.patch(
        f"{BASE}/ui", headers=HEADERS, json={"revision": saved["revision"], "prefs": old_prefs}
    ).json()["data"]
    assert older["prefs"]["accentPreset"] == "custom"
    assert older["prefs"]["customAccent"] == "#12ABEF"
    assert older["prefs"]["tablePageSize"] == 25

    # A current client can deliberately select a built-in preset without
    # discarding its stored custom color and can reset the color explicitly.
    switched = client.patch(
        f"{BASE}/ui",
        headers=HEADERS,
        json={"revision": older["revision"], "prefs": {"accentPreset": "sky", "customAccent": "#12ABEF"}},
    ).json()["data"]
    assert switched["prefs"]["accentPreset"] == "sky"
    assert switched["prefs"]["customAccent"] == "#12ABEF"
    reset = client.patch(
        f"{BASE}/ui",
        headers=HEADERS,
        json={"revision": switched["revision"], "prefs": {"accentPreset": "violet", "customAccent": "#A78BFA"}},
    ).json()["data"]
    assert reset["prefs"]["customAccent"] == "#A78BFA"
    assert reset["prefs"]["accentPreset"] == "violet"


def test_custom_accent_rejects_invalid_values_and_stale_patch(client):
    first = client.patch(
        f"{BASE}/ui",
        headers=HEADERS,
        json={"revision": None, "prefs": {"accentPreset": "custom", "customAccent": "#000000"}},
    )
    assert first.status_code == 200
    saved = first.json()["data"]
    assert saved["prefs"]["customAccent"] == "#000000"
    for color in ("#abc", "#12345678", "red", "rgb(0,0,0)", "var(--accent)", "#123456\n", " #123456", 123456, None):
        rejected = client.patch(
            f"{BASE}/ui",
            headers=HEADERS,
            json={"revision": saved["revision"], "prefs": {"accentPreset": "custom", "customAccent": color}},
        )
        assert rejected.status_code == 422, rejected.text
    assert (
        client.patch(
            f"{BASE}/ui",
            headers=HEADERS,
            json={"revision": None, "prefs": {"accentPreset": "custom", "customAccent": "#FFFFFF"}},
        ).status_code
        == 409
    )
    assert get(client) == saved


def test_font_preferences_persist_and_legacy_clients_preserve_selection(client, tmp_path):
    import json

    state = get(client)
    root = tmp_path / "ui-preferences"
    root.mkdir()
    path = root / "prefs.json"
    state["prefs"].pop("fontMode")
    state["prefs"].pop("customFontFamily")
    state.update(initialized=True, revision="0" * 32)
    path.write_text(json.dumps(state), encoding="utf-8")
    legacy = path.read_bytes()
    migrated = get(client)
    assert migrated["prefs"]["fontMode"] == "misans"
    assert migrated["prefs"]["customFontFamily"] == ""
    assert path.read_bytes() == legacy

    saved = client.patch(
        f"{BASE}/ui",
        headers=HEADERS,
        json={"revision": state["revision"], "prefs": {"fontMode": "custom", "customFontFamily": " 思源黑体 "}},
    )
    assert saved.status_code == 200
    current = saved.json()["data"]
    assert current["prefs"]["customFontFamily"] == "思源黑体"
    assert current["prefs"]["fontMode"] == "custom"
    assert get(client) == current
    older = client.patch(
        f"{BASE}/ui", headers=HEADERS, json={"revision": current["revision"], "prefs": {"theme": "dark"}}
    ).json()["data"]
    assert older["prefs"]["customFontFamily"] == "思源黑体"
    assert older["prefs"]["fontMode"] == "custom"
    restored = client.patch(
        f"{BASE}/ui",
        headers=HEADERS,
        json={"revision": older["revision"], "prefs": {"fontMode": "misans", "customFontFamily": ""}},
    ).json()["data"]
    assert restored["prefs"]["fontMode"] == "misans"
    assert restored["prefs"]["customFontFamily"] == ""


def test_font_preferences_validate_single_local_name_and_revision(client):
    initial = get(client)
    for family in ("", " ", "name; color:red", "a,b", "https://example.com/font", 'x"y', "a\n", "a" * 81, 123):
        response = client.patch(
            f"{BASE}/ui",
            headers=HEADERS,
            json={"revision": initial["revision"], "prefs": {"fontMode": "custom", "customFontFamily": family}},
        )
        assert response.status_code == 422, response.text
    assert get(client) == initial
    saved = client.patch(
        f"{BASE}/ui",
        headers=HEADERS,
        json={"revision": initial["revision"], "prefs": {"fontMode": "custom", "customFontFamily": "Noto Sans CJK SC"}},
    )
    assert saved.status_code == 200
    assert client.patch(
        f"{BASE}/ui", headers=HEADERS, json={"revision": None, "prefs": {"fontMode": "system", "customFontFamily": ""}}
    ).status_code == 409
    assert get(client) == saved.json()["data"]
