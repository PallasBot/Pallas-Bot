import json
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest

from pallas.core.shared.utils.stream_download import sync_stream_download_to_file
from tools.generate_release_contributors import (
    extract_pr_numbers,
    format_thanks,
    is_external_contributor,
)
from tools.refresh_release_notes import replace_announcement
from tools.repack_webui import repack


def test_stream_download_size_limit_preserves_destination(tmp_path, monkeypatch):
    target = tmp_path / "asset"
    target.write_bytes(b"old")
    client = httpx.Client
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=httpx.ByteStream(b"too large")))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=transport, **kwargs))
    with pytest.raises(ValueError, match="大小限制"):
        sync_stream_download_to_file("https://example.org/asset", target, max_bytes=4, chunk_size=3)
    assert target.read_bytes() == b"old"
    assert not target.with_suffix(".download").exists()



class UnreadErrorStream(httpx.SyncByteStream):
    def __iter__(self):
        pytest.fail("HTTP 错误摘要不应该读取未消费的响应体")
        yield b"unreachable"


def test_stream_error_formatter_retains_status_without_reading_body():
    from pallas.core.shared.utils.format_exception import format_exception_for_log

    transport = httpx.MockTransport(lambda request: httpx.Response(404, stream=UnreadErrorStream()))
    with httpx.Client(transport=transport) as client:
        with client.stream("GET", "https://example.org/asset?token=private-query") as response:
            with pytest.raises(httpx.HTTPStatusError) as error:
                response.raise_for_status()
            open_summary = format_exception_for_log(error.value)
        assert format_exception_for_log(error.value) == open_summary
    assert "404 Not Found" in open_summary
    assert "private-query" not in open_summary

    request = httpx.Request("GET", "https://user:private-pass@example.org/asset")
    read = httpx.Response(503, request=request, text="safe summary\n" + "x" * 500)
    with pytest.raises(httpx.HTTPStatusError) as error:
        read.raise_for_status()
    summary = format_exception_for_log(error.value)
    assert "503 Service Unavailable" in summary
    assert "safe summary " in summary and summary.endswith("...'") and len(summary) < 520
    assert "private-pass" not in summary


@pytest.mark.asyncio
async def test_webui_streaming_http_failure_reports_each_source_and_keeps_live_version(
    webui_modules, monkeypatch, tmp_path
):
    from io import BytesIO
    from unittest.mock import AsyncMock

    from pallas.console.cli import update_ops
    from pallas.console.webui import update_manager as manager
    from pallas.core.shared.utils import git_mirror, stream_download

    github = git_mirror.BUILTIN_MIRRORS[0]
    mirror = git_mirror.BUILTIN_MIRRORS[-1]
    repo = manager.DEFAULT_WEBUI_DIST_ZIP_REPO
    asset_url = f"https://github.com/{repo}/releases/download/v1.3.0/dist.zip"
    fake_commit = "1" * 40
    manifest = {"schema_version": 1, "requires": {"bot": {"min_commit": fake_commit}}}
    monkeypatch.setattr(
        manager,
        "resolve_compatible_webui_release",
        AsyncMock(
            return_value={
                "tag": "v1.3.0",
                "asset_url": asset_url,
                "bot_commit": fake_commit,
            }
        ),
    )
    monkeypatch.setattr(manager, "is_bot_commit_compatible", AsyncMock(return_value=True))
    monkeypatch.setattr(manager, "pb_webui_data_dir", lambda: tmp_path)
    monkeypatch.setattr(manager, "iter_mirrors_for_failover", lambda _: iter([mirror, github]))
    monkeypatch.setattr(stream_download, "update_httpx_options", lambda: {"trust_env": False})
    public = manager.webui_public_path()
    public.mkdir(parents=True)
    entry = public / "index.html"
    entry.write_text("old")
    manager.save_installed_webui_version("v1.2.2")
    old_version = manager.webui_version_path().read_bytes()
    archive = BytesIO()
    with ZipFile(archive, "w") as zf:
        zf.writestr("index.html", "new")
        zf.writestr("release-manifest.json", json.dumps(manifest))
        zf.writestr("console-version.json", json.dumps({"version": "v1.3.0"}))
    requests = []
    github_ok = False
    client_class = httpx.Client

    def respond(request):
        requests.append((request.url.host, request.headers.get("Authorization")))
        if request.url.host != "github.com":
            return httpx.Response(404, stream=UnreadErrorStream())
        if github_ok:
            return httpx.Response(200, stream=httpx.ByteStream(archive.getvalue()))
        return httpx.Response(302, headers={"Location": "https://cdn.example.org/asset?token=private-query"})

    def transport(request):
        if request.url.host == "cdn.example.org":
            requests.append((request.url.host, request.headers.get("Authorization")))
            return httpx.Response(502, stream=UnreadErrorStream())
        return respond(request)

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        return client_class(transport=httpx.MockTransport(transport), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    monkeypatch.setattr(
        update_ops,
        "webui_update_settings_from_repo",
        lambda: {
            "repo": repo,
            "asset": "dist.zip",
            "tag": "",
            "github_token": "test-pat",
        },
    )
    with pytest.raises(update_ops.WebuiUpdateError) as error:
        await update_ops.apply_webui_dist_update()
    assert "github-akams: GitHub HTTP 404" in error.value.detail
    assert "github: GitHub HTTP 502" in error.value.detail
    assert "ResponseNotRead" not in error.value.detail and "private-query" not in error.value.detail
    assert requests == [("github.akams.cn", None), ("github.com", None), ("cdn.example.org", None)]
    assert entry.read_text() == "old" and manager.webui_version_path().read_bytes() == old_version

    github_ok = True
    requests.clear()
    assert (await update_ops.apply_webui_dist_update())["tag"] == "v1.3.0"
    assert requests == [("github.akams.cn", None), ("github.com", None)]
    assert entry.read_text() == "new"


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


@pytest.mark.asyncio
async def test_webui_install_keeps_live_tree_on_invalid_assets_or_metadata_failure(webui_release_feed, monkeypatch):
    from packages.pb_webui import manager
    from pallas.console.cli import update_ops

    public = manager.webui_public_path()
    public.mkdir(parents=True)
    entry = public / "index.html"
    entry.write_text("previous")
    manager.save_installed_webui_version("v0.9.0")
    previous = manager.webui_version_path().read_bytes()

    def archive(url, path, **kwargs):
        with ZipFile(path, "w") as bundle:
            bundle.writestr(
                "release-manifest.json",
                json.dumps({
                    "schema_version": 1,
                    "requires": {"bot": {"min_commit": "1" * 40}},
                }),
            )
            if html:
                bundle.writestr("index.html", html)
            if version:
                bundle.writestr("console-version.json", json.dumps({"version": version}))

    monkeypatch.setattr(manager, "_sync_download_webui_zip", archive)
    version = "v1.0.0"
    for invalid_entry in (
        "",
        '<script src="/pallas/assets/missing.js"></script>',
        '<link rel="stylesheet" href="app.css">',
    ):
        html = invalid_entry
        with pytest.raises(update_ops.WebuiUpdateError):
            await update_ops.apply_webui_dist_update()
        assert entry.read_text() == "previous"
        assert manager.webui_version_path().read_bytes() == previous

    html = "<html>new</html>"
    version = ""
    with pytest.raises(update_ops.WebuiUpdateError, match="console-version.json"):
        await update_ops.apply_webui_dist_update()
    assert entry.read_text() == "previous"
    version = "v2.0.0"
    with pytest.raises(update_ops.WebuiUpdateError, match="不一致"):
        await update_ops.apply_webui_dist_update()
    version = "v1.0.0"

    def fail_save(*args, **kwargs):
        raise OSError("metadata write failed")

    monkeypatch.setattr(manager, "save_installed_webui_version", fail_save)
    with pytest.raises(update_ops.WebuiUpdateError, match="metadata write failed"):
        await update_ops.apply_webui_dist_update()
    assert entry.read_text() == "previous"
    assert manager.webui_version_path().read_bytes() == previous


@pytest.mark.asyncio
async def test_webui_update_refuses_busy_install_lock(webui_release_feed, tmp_path):
    from pallas.console.cli import update_ops
    from pallas.console.webui import update_manager as manager

    script = """
import sys
from pathlib import Path
from pallas.core.foundation.fs_lock import try_interprocess_file_lock
with try_interprocess_file_lock(Path(sys.argv[1])) as acquired:
    print(acquired, flush=True)
    sys.stdin.read()
"""
    with subprocess.Popen(  # noqa: ASYNC220 - 独立进程持锁，等待安装请求结束
        [sys.executable, "-c", script, str(tmp_path / "update.lock")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        assert holder.stdout.readline().strip() == "True"
        with pytest.raises(update_ops.WebuiUpdateError, match="更新任务"):
            await update_ops.apply_webui_dist_update()
        with pytest.raises(manager.BotGitUpdateError, match="更新任务"):
            await update_ops.apply_docker_bot_release(github_token="", repo="invalid")
    assert (await update_ops.apply_webui_dist_update())["tag"] == "v1.0.0"


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="Native directory exchange")
def test_webui_live_entry_survives_switch_and_rollback(webui_release_feed, tmp_path, monkeypatch):
    from packages.pb_webui import manager

    public = manager.webui_public_path()
    staged = tmp_path / "staged"
    for path, value in ((public, "old"), (staged, "new")):
        path.mkdir()
        (path / "index.html").write_text(value)
    if not manager.exchange_dist_dirs(public, staged):
        pytest.skip("Filesystem lacks native directory exchange")
    manager.exchange_dist_dirs(staged, public)
    entry = public / "index.html"
    rename = Path.rename
    observed = []

    def observe(path, target):
        result = rename(path, target)
        observed.append(entry.exists())
        return result

    def fail_save(*args):
        assert entry.read_text() == "new"
        raise OSError("metadata")

    monkeypatch.setattr(Path, "rename", observe)
    monkeypatch.setattr(manager, "save_installed_webui_version", fail_save)
    with pytest.raises(OSError, match="metadata"):
        manager.activate_dist(staged, public, "v1.0.0", "")
    assert all(observed)
    assert entry.read_text() == "old"


@pytest.mark.parametrize("switch", ["native", "fallback", "interrupted_before_exchange"])
def test_webui_interrupted_switch_restores_both_files(webui_release_feed, tmp_path, switch):
    if switch == "interrupted_before_exchange" and sys.platform not in {"linux", "darwin"}:
        pytest.skip("No directory exchange on this platform")
    from packages.pb_webui import manager

    public = manager.webui_public_path()
    public.mkdir()
    (public / "index.html").write_text("old")
    manager.save_installed_webui_version("v0.9.0")
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "index.html").write_text("new")
    script = """
import os, sys
from pathlib import Path
from pallas.console.webui import update_manager as manager
public = Path(sys.argv[1])
manager.pb_webui_data_dir = lambda: public.parent
save = manager.save_installed_webui_version
def interrupt(*args):
    save(*args)
    os._exit(42)
manager.save_installed_webui_version = interrupt
if sys.argv[2] == "fallback":
    manager.exchange_dist_dirs = lambda *_: False
elif sys.argv[2] == "interrupted_before_exchange":
    manager.exchange_dist_dirs = lambda *_: os._exit(42)
manager.activate_dist(public.parent / "staged", public, "v1.0.0", "")
"""
    assert subprocess.run([sys.executable, "-c", script, str(public), switch], timeout=15).returncode == 42
    if switch != "interrupted_before_exchange":
        assert (public / "index.html").read_text() == "new"
        assert manager.get_installed_webui_version()["tag"] == "v1.0.0"
    manager.recover_webui_install(public)
    assert (public / "index.html").read_text() == "old"
    assert manager.get_installed_webui_version()["tag"] == "v0.9.0"


def test_docker_rollback_restores_code_dependencies_and_merged_files(tmp_path, monkeypatch):
    from packages.pb_webui import bot_release_bundle as bundle
    from pallas.console.cli import update_ops

    live, staged = tmp_path / "live", tmp_path / "staged"
    for root, text in ((live, "old"), (staged, "new")):
        for name in ("packages/a", "pallas/b", ".pallas-deps/lib", "config/example", "config/pallas.toml", ".env"):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    (staged / "newfile").write_text("added")
    hook = tmp_path / "pallas_runtime_overlay.pth"
    hook.write_text("previous")

    def fail_import(root):
        assert root == live
        assert (live / ".pallas-deps/lib").read_text() == "new"
        assert (live / "config/pallas.toml").read_text() == (live / ".env").read_text() == "old"
        raise RuntimeError("import failed")

    monkeypatch.setattr(update_ops, "check_runtime", fail_import)
    with pytest.raises(RuntimeError, match="import failed"):
        update_ops.activate_docker_release(bundle.ReleaseBundle("v1", staged), live, tmp_path)
    assert hook.read_text() == "previous"
    assert not (live / "newfile").exists()
    assert all(file.read_text() == "old" for file in live.rglob("*") if file.is_file())


@pytest.mark.asyncio
async def test_webui_space_and_digest_prevent_switch(webui_release_feed, monkeypatch):
    from types import SimpleNamespace

    from packages.pb_webui import manager

    public = manager.webui_public_path()
    with pytest.raises(ValueError, match="SHA"):
        await manager.download_and_extract_dist_zip(public, "https://example.org/v1/dist", digest="sha256:" + "0" * 64)
    monkeypatch.setattr("shutil.disk_usage", lambda path: SimpleNamespace(free=1))
    with pytest.raises(ValueError, match="空间"):
        await manager.download_and_extract_dist_zip(public, "https://example.org/v1/dist")
    assert not public.exists()


@pytest.mark.asyncio
async def test_invalid_zip_contents_retry_next_source(webui_modules, tmp_path, monkeypatch):
    from packages.pb_webui import manager

    def download(url, dest, **kwargs):
        with ZipFile(dest, "w") as archive:
            archive.writestr("index.html", "ok" if url == "second" else '<script src="missing.js"></script>')

    monkeypatch.setattr(manager, "pb_webui_data_dir", lambda: tmp_path)
    monkeypatch.setattr(manager, "sync_stream_download_to_file", download)
    monkeypatch.setattr(manager, "iter_failover_download_attempts", lambda url: [("a", "first"), ("b", "second")])
    public = manager.webui_public_path()
    await manager.download_and_extract_dist_zip(public, "https://example.org/test")
    assert (public / "index.html").read_text() == "ok"


@pytest.mark.asyncio
async def test_archive_validation_failure_does_not_retry_mirrors(webui_modules, tmp_path, monkeypatch):
    from pallas.console.webui import update_manager as manager

    calls = []

    def download(url, dest, **kwargs):
        calls.append(url)
        with ZipFile(dest, "w") as archive:
            archive.writestr("index.html", "ok")

    monkeypatch.setattr(manager, "pb_webui_data_dir", lambda: tmp_path)
    monkeypatch.setattr(manager, "_sync_download_webui_zip", download)
    monkeypatch.setattr(
        manager,
        "iter_failover_download_attempts",
        lambda url: [("first", "first"), ("second", "second")],
    )
    monkeypatch.setattr(manager, "verify_digest", lambda *args: (_ for _ in ()).throw(ValueError("digest mismatch")))

    with pytest.raises(ValueError, match="digest mismatch"):
        await manager.download_and_extract_dist_zip(manager.webui_public_path(), "https://example.org/test")

    assert calls == ["first"]


def test_dist_tree_allows_runtime_font_asset(webui_modules, tmp_path):
    from pallas.console.webui import update_manager as manager

    (tmp_path / "index.html").write_text(
        '<link rel="stylesheet" href="/pallas/fonts/misans/font.css">',
        encoding="utf-8",
    )

    manager.validate_dist_tree(tmp_path, "")


def test_release_contributors_thank_only_external_pr_authors():
    subjects = [
        "feat(llm): 支持 TinyFish 联网搜索后端 (#420)",
        "fix(llm): 调整群聊主动接话的选题与反馈归因 (#424)",
        "Merge pull request #421 from external/feature",
        "chore: direct maintainer commit",
    ]
    assert extract_pr_numbers(subjects) == [420, 424, 421]
    assert is_external_contributor({
        "user": {"login": "KeithZhai", "type": "User"},
        "author_association": "FIRST_TIME_CONTRIBUTOR",
    })
    assert not is_external_contributor({
        "user": {"login": "TogetsuDo", "type": "User"},
        "author_association": "MEMBER",
    })
    assert not is_external_contributor({
        "user": {"login": "dependabot[bot]", "type": "Bot"},
        "author_association": "NONE",
    })
    assert format_thanks(["bob", "alice", "bob", ""]) == "## 致谢\n\n感谢 @alice、@bob 的贡献！\n\n"
    assert format_thanks([]) == ""


def test_release_announcement_validation_and_refresh():
    log = "## [Unreleased]\n### 更新公告\nnext\n## [1.0.0]\n### 更新公告\nnew\n### Fixed\nfix"
    footer = "完整变更与修复细节见[本版 CHANGELOG](/blob/v1.0.0/CHANGELOG.md)"
    body = f"> [!IMPORTANT]\n> v4\n\n## 更新内容\n\nold\n\n{footer}\n\n## 致谢\n\n感谢 @contributor 的贡献！"
    assert replace_announcement(body, log, "v1.0.0") == body.replace("old", "new")
    with pytest.raises(ValueError, match="停止自动覆盖"):
        replace_announcement("custom body", log, "v1.0.0")
    body = f"## 更新内容\n\nold\n\n{footer}"
    updated = replace_announcement(body, "", "v1.0.0", announcement="  new summary\n")
    assert updated == body.replace("old", "new summary")
    signed = "## 更新内容\n\nold\n\n完整变更见下方提交明细。<!-- release:v1.0.0 -->\n\n## 致谢"
    assert replace_announcement(signed, "", "v1.0.0", announcement="new") == signed.replace("old", "new")
    with pytest.raises(ValueError, match="停止自动覆盖"):
        replace_announcement(signed, "", "v1.0.1", announcement="new")
    with pytest.raises(ValueError, match="公告"):
        replace_announcement(body, "", "v1.0.0", announcement="  ")


def test_release_tag_range_and_notes(tmp_path, monkeypatch):
    from tools.release_tag import parse_message, previous_tag, verify

    monkeypatch.chdir(tmp_path)

    def git(*args):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "tag.gpgsign=false",
                *args,
            ],
            check=True,
        )

    git("init", "-b", "dev")
    git("commit", "--allow-empty", "-m", "initial")
    git("tag", "v1.0.0")
    git("commit", "--allow-empty", "-m", "preview")
    git("tag", "v2.0.0-rc.1")
    git("commit", "--allow-empty", "-m", "stable")
    git("tag", "v2.0.0")
    assert previous_tag("v2.0.0") == "v1.0.0"
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("update-ref", "refs/remotes/origin/dev", "HEAD")
    monkeypatch.setenv("GITHUB_REF", "refs/tags/v2.0.0")
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    # actions/checkout can replace the local annotated tag with its commit.
    remote = {"type": "tag", "sha": "b" * 40}
    signed = {
        "tag": "v2.0.0",
        "object": {"sha": sha, "type": "commit"},
        "verification": {"verified": True, "payload": f"object {sha}\ntype commit\ntag v2.0.0\n\n- 公告\n"},
    }
    responses = {
        "git/ref/tags/v2.0.0": {"object": remote},
        f"git/tags/{remote['sha']}": signed,
        f"actions/workflows/ci.yml/runs?branch=dev&event=push&head_sha={sha}&per_page=1": {
            "workflow_runs": [{"conclusion": "success"}]
        },
    }
    monkeypatch.setattr("tools.release_tag.api", lambda repo, path: responses[path])
    assert verify("test/repo", "v2.0.0", sha) == ("", "- 公告")
    signed["verification"]["verified"] = False
    with pytest.raises(ValueError, match="签名"):
        verify("test/repo", "v2.0.0", sha)
    remote["type"] = "commit"
    with pytest.raises(ValueError, match="签名"):
        verify("test/repo", "v2.0.0", sha)
    with pytest.raises(ValueError, match="目标"):
        verify("test/repo", "v2.0.0", "a" * 40)
    git("tag", "v1.1.0")
    with pytest.raises(ValueError, match="低于"):
        previous_tag("v1.1.0")
    assert parse_message("WebUI: v1.0.0\n\n- 公告\nEOF\n") == ("v1.0.0", "- 公告\nEOF")
    for bad in (" ", "WebUI: v1.0.0\n\n", "WebUI: invalid\n\nhello"):
        with pytest.raises(ValueError, match="公告|标签"):
            parse_message(bad)


def test_release_confirmation_binds_announcement_and_source():
    from dataclasses import replace

    from tools.release import BOT, Target, plan_id

    target = Target(BOT, "v1.1.0", "first", "a" * 40, "b" * 40)
    approved = plan_id({BOT: target})
    assert approved != plan_id({BOT: replace(target, message="changed")})
    assert approved != plan_id({BOT: replace(target, sha="c" * 40)})


def test_webui_update_cli_runs_without_initializing_nonebot(tmp_path):
    script = """
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

from pallas.console.webui import update_manager

with (
    patch.object(update_manager, "get_bot_current_commit", return_value="a" * 40),
    patch.object(update_manager, "pb_webui_data_dir", return_value=Path(sys.argv[1])),
    patch.object(update_manager, "github_release_pages") as releases,
):
    sys.argv = ["pallas", "update", "webui", "--channel", "dev"]
    try:
        runpy.run_module("pallas.console.cli", run_name="__main__")
    except SystemExit as error:
        assert error.code == 1
    else:
        raise AssertionError("empty release catalogue must fail gracefully")
    releases.assert_called_once()
    assert "packages.pb_webui" not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "没有找到与当前 Bot 兼容的 WebUI 开发版" in result.stderr


@pytest.fixture
def webui_release_feed(webui_modules, tmp_path, monkeypatch):
    from packages.pb_webui import manager

    repo = "PallasBot/Pallas-Bot-WebUI"
    current_bot = "1" * 40
    future_bot = "2" * 40
    stable = "v1.0.0"
    dev = "dev-" + "a" * 40
    newer = "dev-" + "b" * 40
    incomplete = "dev-" + "c" * 40

    def release(tag, published_at, *, prerelease=True, draft=False, archive=True):
        link = f"https://github.com/{repo}/releases/download/{tag}"
        names = ["release-manifest.json", "dist.zip"] if archive else ["release-manifest.json"]
        return {
            "tag": tag,
            "prerelease": prerelease,
            "draft": draft,
            "published_at": published_at,
            "body": f"发行说明：{tag}",
            "assets": [{"name": name, "url": f"{link}/{name}"} for name in names],
        }

    async def releases(value, **kwargs):
        assert value == repo
        yield [
            release(incomplete, "2026-12-21T04:00:00Z", archive=False),
            release("dev-latest", "2026-12-21T04:00:00Z"),
            release("dev-" + "d" * 40, "2026-12-21T04:00:00Z", draft=True),
            release("dev-" + "e" * 40, "2026-12-21T04:00:00Z", prerelease=False),
            release(dev, "2026-12-21T02:00:00Z"),
            release(stable, "2026-12-20T02:00:00Z", prerelease=False),
            release(newer, "2026-12-21T03:00:00Z"),
        ]

    async def manifest(url, *, token=""):
        return {
            "schema_version": 1,
            "requires": {
                "bot": {
                    "min_commit": future_bot if newer in url else current_bot,
                }
            },
        }

    async def compare(required, actual, *, token=""):
        return bool(required and required == actual)

    def archive(url, path, **_):
        tag = url.split("/")[-2]
        with ZipFile(path, "w") as bundle:
            bundle.writestr("index.html", f"{tag}\n")
            bundle.writestr("console-version.json", json.dumps({"version": tag, "commit": tag.removeprefix("dev-")}))
            bundle.writestr(
                "release-manifest.json",
                json.dumps({
                    "schema_version": 1,
                    "requires": {"bot": {"min_commit": current_bot}},
                }),
            )

    monkeypatch.setattr(manager, "github_release_pages", releases)
    monkeypatch.setattr(manager, "_fetch_webui_release_manifest", manifest)
    monkeypatch.setattr(manager, "is_bot_commit_compatible", compare)
    monkeypatch.setattr(manager, "get_bot_current_commit", lambda: current_bot)
    monkeypatch.setattr(manager, "pb_webui_data_dir", lambda: tmp_path)
    monkeypatch.setattr(manager, "_sync_download_webui_zip", archive)
    return repo, stable, dev, newer


def test_webui_cli_installs_latest_compatible_dev_then_returns_to_stable(webui_release_feed, monkeypatch):
    from packages.pb_webui import manager
    from pallas.console.cli import update_ops
    from pallas.console.cli.main import main

    repo, stable, dev, _ = webui_release_feed
    monkeypatch.setattr(
        update_ops,
        "webui_update_settings_from_repo",
        lambda: {
            "tag": stable,
            "repo": repo,
            "asset": "dist.zip",
            "github_token": "",
        },
    )
    assert main(["update", "webui", "--channel", "dev"]) == 0
    assert manager.get_installed_webui_version()["tag"] == dev
    assert (manager.webui_public_path() / "index.html").read_text().strip() == dev
    assert not manager.webui_has_release_update(latest_tag=stable, current_tag=dev)

    assert main(["update", "webui"]) == 0
    assert manager.get_installed_webui_version()["tag"] == stable
    assert (manager.webui_public_path() / "index.html").read_text().strip() == stable


@pytest.mark.asyncio
async def test_webui_api_lists_and_installs_only_the_requested_channel(webui_release_feed, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock

    import httpx
    from fastapi import APIRouter, FastAPI

    from packages.pb_webui import extended_common, manager, update_api, webui_auto_update
    from pallas.console.cli import update_ops
    from pallas.console.webui import update_apply_progress
    from pallas.core.foundation.config import repo_settings
    from pallas.core.shared.utils import github_release

    _, stable, dev, newer = webui_release_feed
    monkeypatch.setattr(
        repo_settings, "merged_repo_settings_upper", lambda: {"PALLAS_PROTOCOL_GITHUB_TOKEN": "test-pat"}
    )
    monkeypatch.setattr(extended_common, "current_http_request", lambda: SimpleNamespace(cookies={}, client=None))
    monkeypatch.setattr(extended_common, "is_console_auth_configured", lambda: True)
    monkeypatch.setattr(
        extended_common,
        "extract_session_from_request",
        lambda **kwargs: kwargs["header_token"] == "test-ui-token",
    )
    monkeypatch.setattr(update_api, "has_active_update_apply_job", lambda **_: False)
    completed = asyncio.Queue()
    install = update_ops.apply_webui_dist_update
    run_job = update_apply_progress.run_update_apply_job

    async def install_without_reloading(**kwargs):
        return await install(**{**kwargs, "refresh_runtime_meta": False})

    async def run_test_job(job, runner):
        await run_job(job, runner)
        await completed.put(job)

    async def no_release_notes(*args, **kwargs):
        pytest.fail("WebUI 检查不应再次请求发行列表")

    release_feed = Mock(wraps=manager.github_release_pages)
    monkeypatch.setattr(manager, "github_release_pages", release_feed)

    monkeypatch.setattr(github_release, "fetch_release_notes_range", no_release_notes)
    monkeypatch.setattr(webui_auto_update, "_patch_target", lambda *args, **kwargs: None)
    monkeypatch.setattr(update_ops, "apply_webui_dist_update", install_without_reloading)
    monkeypatch.setattr(update_apply_progress, "run_update_apply_job", run_test_job)
    app = FastAPI()
    router = APIRouter()
    config = SimpleNamespace(pallas_webui_dist_zip_tag=stable, pallas_webui_auto_update_enabled=True)
    update_api.register_update_router(router, x="/pallas/api", plugin_config=config)
    app.include_router(router)
    headers = {"X-Pallas-Token": "test-ui-token"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        status = (await client.get("/pallas/api/update/check")).json()["data"]
        assert status["latest_tag"] == stable
        assert f"发行说明：{stable}" in status["release_notes"]
        assert "release_history" not in status
        release_feed.assert_called_once()
        assert release_feed.call_args.kwargs["token"] == "test-pat"

        url = "/pallas/api/update/webui/versions"
        default = (await client.get(url)).json()["data"]
        assert default["channel"] == "stable"
        assert [item["tag"] for item in default["versions"]] == [stable]
        assert (await client.get(url)).json()["data"] == default
        assert release_feed.call_count == 2
        import threading

        owner = threading.get_ident()

        def read_commit():
            assert threading.get_ident() != owner
            return "1" * 40

        monkeypatch.setattr(manager, "get_bot_current_commit", read_commit)
        preview = (await client.get(url, params={"channel": "dev", "batch_start": -1})).json()["data"]
        assert preview["next_batch"] == 0
        assert all(row["pending"] and not row["compatible"] for row in preview["versions"])
        batch = (await client.get(url, params={"channel": "dev", "batch_start": 0})).json()["data"]
        assert batch["next_batch"] is None
        assert [(row["tag"], row["compatible"]) for row in batch["versions"]] == [(newer, False), (dev, True)]
        assert release_feed.call_count == 3
        result = (await client.get(url, params={"channel": "dev"})).json()["data"]
        assert result["channel"] == "dev"
        assert [(item["tag"], item["compatible"]) for item in result["versions"]] == [(newer, False), (dev, True)]

        url = "/pallas/api/update/apply"
        assert (await client.post(url, params={"channel": "dev", "tag": dev})).status_code == 401
        assert (await client.post(url, headers=headers, params={"channel": "dev", "tag": newer})).status_code == 200
        rejected = await asyncio.wait_for(completed.get(), 3)
        assert rejected.phase == "failed"
        assert not manager.get_installed_webui_version().get("tag")

        assert (await client.post(url, headers=headers, params={"channel": "dev", "tag": dev})).status_code == 200
        applied = await asyncio.wait_for(completed.get(), 3)
        assert applied.phase == "done"
        assert applied.result["tag"] == dev
        update_apply_progress.clear_update_apply_jobs_for_tests()
        history = (await client.get("/pallas/api/update/jobs/history")).json()["data"]
        assert history[0]["job_id"] == applied.job_id
        assert history[0]["result"]["tag"] == dev
        assert history[1]["phase"] == "failed"
        sse = await client.get(f"/pallas/api/update/jobs/{applied.job_id}/stream")
        assert '"type": "complete"' in sse.text
        assert dev in sse.text
        assert (await webui_auto_update._run_webui_target(config=config))["result"] == "up_to_date"
        assert manager.get_installed_webui_version()["tag"] == dev

        from nonebot.log import logger

        async def reject_release_metadata(*args, **kwargs):
            request = httpx.Request(
                "GET",
                "https://user:private-meta-pass@api.github.com/releases?token=private-meta-query",
                headers={"Authorization": "Bearer private-meta-header"},
            )
            httpx.Response(401, request=request, text="private-meta-body").raise_for_status()

        monkeypatch.setattr(manager, "resolve_compatible_webui_release", reject_release_metadata)
        logs = []
        sink = logger.add(lambda message: logs.append(str(message)), diagnose=True)
        try:
            assert (await client.post(url, headers=headers, params={"tag": stable})).status_code == 200
            failed = await asyncio.wait_for(completed.get(), 3)
        finally:
            logger.remove(sink)
        assert failed.phase == "failed" and "GitHub HTTP 401" in failed.error
        stream = await client.get(f"/pallas/api/update/jobs/{failed.job_id}/stream")
        assert "GitHub HTTP 401" in stream.text
        assert "private-meta-" not in stream.text + "\n".join(logs)
        assert manager.get_installed_webui_version()["tag"] == dev


@pytest.mark.asyncio
async def test_update_page_shows_stale_summary_without_waiting_and_fresh_check_preserves_last_success(
    webui_modules,
    monkeypatch,
    tmp_path,
):
    import asyncio
    import threading
    from types import SimpleNamespace

    import httpx
    from fastapi import APIRouter, FastAPI

    from packages.pb_webui import console_read_cache, manager, update_api

    console_read_cache.clear_extended_read_cache()
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    now = 1000.0
    monkeypatch.setattr(console_read_cache, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(update_api, "time", SimpleNamespace(time=lambda: now))

    async def webui(_):
        nonlocal calls
        calls += 1
        return {"latest_tag": f"v1.0.{calls}", "checked_at": now}

    async def bot(_, *, fresh=False):
        if now == 1000.0:
            return {"current_commit": "abc1234", "latest_tag": "v4.0.0", "checked_at": now}
        entered.set()
        await release.wait()
        return {"error": "GitHub unavailable", "checked_at": now}

    owner = threading.get_ident()

    def inspect():
        assert threading.get_ident() != owner
        return {"deployment_mode": "docker"}

    monkeypatch.setattr(manager, "inspect_bot_deployment", inspect)
    monkeypatch.setattr(manager, "get_installed_webui_version", lambda: {"tag": "v1.2.3"})
    monkeypatch.setattr(manager, "get_bot_current_version", lambda: {"tag": "v4.0.0", "commit": "abc1234"})
    monkeypatch.setattr(update_api, "_load_webui_update_check_payload", webui)
    monkeypatch.setattr(update_api, "_load_bot_update_check_payload", bot)
    app = FastAPI()
    router = APIRouter()
    update_api.register_update_router(router, x="/pallas/api", plugin_config=SimpleNamespace())
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = "/pallas/api/update/check-all"
        assert (await client.get("/pallas/api/update/auto/status")).json()["ok"]
        try:
            cold = (await client.get(url, params={"mode": "cached"})).json()["data"]
            assert cold["refresh_pending"]
            assert cold["checked_at"] == 0
            assert cold["webui"]["current_tag"] == "v1.2.3"
            assert cold["webui"]["refresh_pending"]
            assert cold["bot"]["current_commit"] == "abc1234"
            assert cold["bot"]["refresh_pending"]
            assert calls == 0
            initial = (await client.get(url)).json()["data"]
            # The button checks remotely even during the usual fresh window.
            now = 1050.0
            visible = (await client.get(url)).json()["data"]
            assert visible == initial
            assert calls == 1
            assert not entered.is_set()
            one = asyncio.create_task(client.get(url, params={"mode": "fresh"}))
            await asyncio.wait_for(entered.wait(), timeout=2)
            two = asyncio.create_task(client.get(url, params={"mode": "fresh"}))
            await asyncio.sleep(0)
            release.set()
            first, second = await asyncio.gather(one, two)
            data = first.json()["data"]
            assert data["webui"]["latest_tag"] == "v1.0.2"
            assert data["bot"] == {**initial["bot"], "using_cached_result": True, "error": "GitHub unavailable"}
            assert second.json()["data"]["bot"]["checked_at"] == 1000.0
            assert not data["refresh_pending"]
            assert (await client.get(url)).json()["data"]["bot"] == initial["bot"]

            now = 1171.0
            cached = (await client.get(url, params={"mode": "cached"})).json()["data"]
            assert cached["refresh_pending"]
            assert cached["bot"] == {**initial["bot"], "refresh_pending": True}
            release.clear()
            monkeypatch.setattr(update_api, "_UPDATE_WAIT_SEC", 0.05)
            partial = (await asyncio.wait_for(client.get(url, params={"mode": "fresh"}), 1)).json()["data"]
            assert partial["webui"]["latest_tag"] == "v1.0.3"
            assert partial["bot"]["using_cached_result"]
            assert partial["refresh_pending"]
            release.set()
            settled = (await client.get(url)).json()["data"]
            assert not settled["refresh_pending"]
            assert settled["webui"] == partial["webui"]
            assert (await client.get("/pallas/api/update/check?fresh=true")).json()["data"]["latest_tag"] == "v1.0.4"
            console_read_cache.clear_extended_read_cache()
            restored = (await client.get(url, params={"mode": "cached"})).json()["data"]
            assert restored["webui"]["latest_tag"] == "v1.0.4"
            assert restored["webui"]["refresh_pending"]
            assert restored["webui"]["using_cached_result"]
            assert restored["bot"]["latest_tag"] == "v4.0.0"
            assert not restored["bot"].get("error")
            now = initial["bot"]["checked_at"] + 86399
            stale = (await client.get(url, params={"mode": "fresh"})).json()["data"]
            assert stale["bot"]["using_cached_result"]
            now += 2
            expired = (await client.get(url, params={"mode": "cached"})).json()["data"]
            assert not expired["bot"].get("latest_tag")
        finally:
            release.set()
            console_read_cache.clear_extended_read_cache()


@pytest.mark.asyncio
async def test_bot_git_status_and_history_share_origin_fetch(webui_modules, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from pallas.console.webui import update_manager

    entered = asyncio.Event()
    release = asyncio.Event()

    async def fetch():
        entered.set()
        await release.wait()

    runner = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(update_manager, "_fetch_bot_origin_refs", runner)
    monkeypatch.setattr(update_manager, "_bot_origin_fetched_at", None)
    status = asyncio.create_task(update_manager.fetch_bot_origin_refs())
    await asyncio.wait_for(entered.wait(), timeout=2)
    history = asyncio.create_task(update_manager.fetch_bot_origin_refs())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(status, history)
    await update_manager.fetch_bot_origin_refs()
    runner.assert_awaited_once()

    await update_manager.fetch_bot_origin_refs(force=True)
    assert runner.await_count == 2


def test_update_proxy_modes_and_persistence(tmp_path, monkeypatch):
    from pallas.core.shared.utils import update_network

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    path = tmp_path / "webui.json"
    path.write_text('{"git_mirror":{"preferred_id":"github"},"env":{"EXAMPLE":"1"}}')
    monkeypatch.setattr(update_network, "repo_webui_settings_path", lambda: path)
    assert update_network.update_httpx_options() == {}
    update_network.save_update_network("custom", "socks5h://127.0.0.1:7890")
    assert update_network.update_httpx_options() == {"trust_env": False, "proxy": "socks5h://127.0.0.1:7890"}
    assert json.loads(path.read_text())["git_mirror"]["preferred_id"] == "github"
    args, env = update_network.update_git_options({"NO_PROXY": "*", "HTTPS_PROXY": "bogus", "PATH": "/bin"})
    assert env == {"PATH": "/bin"}
    assert "remote.origin.proxy=socks5h://127.0.0.1:7890" in args
    update_network.save_update_network("direct")
    assert update_network.update_httpx_options() == {"trust_env": False}


@pytest.mark.parametrize("url", ["http://user:secret@localhost:7890", "http://localhost:7890/path"])
def test_update_proxy_rejects_credentials_or_path(url):
    from pallas.core.shared.utils.update_network import normalize_update_network

    with pytest.raises(ValueError, match="请输入含端口"):
        normalize_update_network("custom", url)


@pytest.mark.asyncio
async def test_probe_routes_through_explicit_proxy_despite_environment(monkeypatch):
    import asyncio

    from pallas.core.shared.utils.update_network import probe_update_network

    seen = []

    async def handler(reader, writer):
        seen.append(await reader.readline())
        writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    async with server:
        result = await probe_update_network({"mode": "custom", "proxy_url": f"http://127.0.0.1:{port}"})
    assert not result["ok"]
    assert result["failure_kind"] == "network_error"
    assert seen == [b"CONNECT api.github.com:443 HTTP/1.1\r\n"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        (200, {"x-ratelimit-limit": "5000", "x-ratelimit-remaining": "4217"}, None),
        (403, {}, "http_error"),
        (403, {"x-ratelimit-remaining": "0"}, "rate_limited"),
        (429, {}, "rate_limited"),
        (503, {}, "http_error"),
    ],
)
async def test_update_probe_distinguishes_http_rejection_and_rate_limit(monkeypatch, status, headers, expected):
    import httpx

    from pallas.core.shared.utils import update_network

    client_cls = httpx.AsyncClient

    def respond(req):
        assert req.url.host == "api.github.com"
        assert req.headers["Authorization"] == "Bearer test-token"
        return httpx.Response(status, headers=headers)

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(update_network.httpx, "AsyncClient", lambda **kwargs: client_cls(transport=transport, **kwargs))
    result = await update_network.probe_update_network({"mode": "direct", "proxy_url": ""}, token="test-token")
    assert result["ok"] == (status == 200)
    assert result.get("failure_kind") == expected
    assert "test-token" not in str(result)
    if status == 200:
        assert result["auth_mode"] == "token"
        assert result["rate_limit"] == 5000
        assert result["remaining"] == 4217
    if expected:
        assert result["http_status"] == status


def test_bot_pin_cannot_downgrade_previous_bundle(monkeypatch):
    from tools import release

    responses = {
        "git/ref/tags/v4.8.2": {"object": {"type": "tag", "sha": "a" * 40}},
        f"git/tags/{'a' * 40}": {"message": "WebUI: v1.10.0\n\nnotes"},
    }
    monkeypatch.setattr(release, "api", lambda repo, path: responses[path])
    with pytest.raises(ValueError, match="降级"):
        release.check_webui_pin("v1.9.9", "v4.8.2")
    release.check_webui_pin("v1.10.0", "v4.8.2")
    responses["git/ref/tags/v4.8.1"] = {"object": {"type": "commit"}}
    responses["releases?per_page=100"] = [{"tag_name": "v4.8.1", "body": "本版搭载 [WebUI v1.9.0](url)"}]
    with pytest.raises(ValueError, match="降级"):
        release.check_webui_pin("v1.8.9", "v4.8.1")


def test_docker_partial_cleanup_restores_complete_backup(tmp_path, monkeypatch):
    import errno

    from packages.pb_webui import bot_release_bundle as bundle

    live, stage = tmp_path / "live", tmp_path / "stage"
    for root in (live, stage):
        (root / "packages").mkdir(parents=True)
        (root / "packages/a").write_text(root.name)
        (root / "packages/b").write_text(root.name)
    rename, remove = bundle.shutil.os.rename, bundle.shutil.rmtree
    original = live / "packages"
    failed = False

    def overlay(src, dst):
        if src == original:
            raise OSError(errno.EXDEV, "overlay")
        rename(src, dst)

    def partial(path, **kwargs):
        nonlocal failed
        if path == original and not failed:
            failed = True
            (original / "a").unlink()
            raise OSError("partial cleanup")
        remove(path, **kwargs)

    monkeypatch.setattr(bundle.shutil.os, "rename", overlay)
    monkeypatch.setattr(bundle.shutil, "rmtree", partial)
    transaction = bundle.release_transaction(bundle.ReleaseBundle("v1", stage), live)
    with pytest.raises(OSError, match="partial cleanup"), transaction:
        pytest.fail("cleanup should have failed")
    assert (original / "a").read_text() == (original / "b").read_text() == "live"
