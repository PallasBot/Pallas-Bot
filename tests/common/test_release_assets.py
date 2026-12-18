import json
from zipfile import ZipFile

import pytest

from tools.refresh_release_notes import replace_announcement
from tools.repack_webui import repack


def test_webui_release_repack(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    manifest = tmp_path / "pallas-webui/release-manifest.json"
    manifest.parent.mkdir()
    manifest.write_bytes(b'{"schema_version":1}')
    with ZipFile("upstream.zip", "w") as source:
        source.writestr("index.html", b"webui")
        source.writestr("console-version.json", json.dumps({"version": "v1.0.0", "commit": "a" * 40}))
        source.write(manifest, manifest.name)
    with pytest.raises(ValueError, match="commit mismatch"):
        repack("v1.0.0", "b" * 40)
    repack("v1.0.0", "a" * 40)
    with ZipFile("dist.zip") as bundle:
        assert bundle.read("public-react/index.html") == b"webui"
    with ZipFile("upstream.zip", "a") as source:
        source.writestr("../escape", b"invalid")
    with pytest.raises(ValueError, match="archive path"):
        repack("v1.0.0", "a" * 40)


def test_refresh_preserves_release_metadata():
    log = "## [Unreleased]\n### 更新公告\nnext\n## [1.0.0]\n### 更新公告\nnew\n### Fixed\nfix"
    footer = "完整变更与修复细节见[本版 CHANGELOG](/blob/v1.0.0/CHANGELOG.md)"
    body = f"> [!IMPORTANT]\n> v4\n\n## 更新内容\n\nold\n\n{footer}"
    assert replace_announcement(body, log, "v1.0.0") == body.replace("old", "new")
    with pytest.raises(ValueError, match="停止自动覆盖"):
        replace_announcement("custom body", log, "v1.0.0")
