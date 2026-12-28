"""Exercise version readers with malformed/rate-limited mirrors and public credential boundaries."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from pallas.core.shared.utils import git_mirror, github_release


GITHUB = git_mirror.BUILTIN_MIRRORS[0]
MIRROR = git_mirror.BUILTIN_MIRRORS[1]
REPO = "PallasBot/Pallas-Bot-WebUI"
AUTH = "test-not-a-real-pat"


@pytest.mark.asyncio
async def test_webui_ranks_across_pages_but_limits_catalog(monkeypatch):
    from pallas.console.webui import update_manager

    seen = []
    client = httpx.AsyncClient

    def respond(request):
        page = int(request.url.params.get("page", 1))
        seen.append(page)
        tag = ("v1.0.2", "v2.0.0")[page - 1]
        assets = [
            {"name": name, "browser_download_url": f"https://github.com/{REPO}/releases/download/{tag}/{name}"}
            for name in ("dist.zip", "release-manifest.json")
        ]
        return httpx.Response(
            200,
            headers={"Link": f'<https://api.github.com/repos/{REPO}/releases?page={page + 1}>; rel="next"'} if page == 1 else {},
            json=[{"tag_name": tag, "assets": assets}],
        )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(github_release, "iter_mirrors_for_failover", lambda _: iter([GITHUB]))
    monkeypatch.setattr(update_manager, "get_bot_current_commit", lambda: "a" * 40)
    manifest = {"schema_version": 1, "requires": {"bot": {"min_commit": "a" * 40}}}
    monkeypatch.setattr(update_manager, "_fetch_webui_release_manifest", AsyncMock(return_value=manifest))
    monkeypatch.setattr(update_manager, "is_bot_commit_compatible", AsyncMock(return_value=True))
    selected = await update_manager.resolve_compatible_webui_release(REPO, include_release_history=True)
    assert selected["tag"] == "v2.0.0" and seen == [1, 2]
    assert not update_manager.webui_has_release_update(latest_tag="v1.0.2", current_tag="v2.0.0")
    assert update_manager.webui_has_release_update(latest_tag="v1.0.2", current_tag="v2.0.0", pinned=True)
    seen.clear()
    versions = await update_manager.list_webui_release_versions(REPO, limit=1)
    assert versions[0]["tag"] == "v1.0.2" and seen == [1]


@pytest.mark.asyncio
async def test_release_list_skips_html_success_and_keeps_pat_off_mirror(monkeypatch):
    monkeypatch.setattr(github_release, "iter_mirrors_for_failover", lambda _: iter([MIRROR, GITHUB]))
    seen = []

    def respond(request):
        seen.append((request.url.host, request.headers.get("Authorization")))
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=[{"tag_name": "v1.2.0", "assets": []}])
        return httpx.Response(200, text="<html>proxy captcha</html>")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), headers={"Authorization": "inherited"}
    ) as client:
        releases = await github_release.fetch_github_releases(
            REPO,
            client=client,
            token=AUTH,
            mirror_scope="webui",
            raise_on_error=True,
        )

    assert [release["tag"] for release in releases] == ["v1.2.0"]
    assert seen == [(MIRROR.api_prefix.split("/")[2], None), ("api.github.com", f"Bearer {AUTH}")]


@pytest.mark.asyncio
async def test_public_token_recovers_anonymously_and_never_follows_redirect_with_pat():
    seen = []

    def respond(request):
        seen.append((request.url.host, request.headers.get("Authorization")))
        if request.url.host == "api.github.com":
            if request.headers.get("Authorization"):
                return httpx.Response(401)
            return httpx.Response(302, headers={"Location": "https://cdn.example.com/metadata"})
        return httpx.Response(200, json={"tag_name": "v1.2.0"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        response = await github_release.github_public_get(
            client, f"https://api.github.com/repos/{REPO}/releases/latest", token=AUTH
        )
    assert response.json()["tag_name"] == "v1.2.0"
    assert seen == [("api.github.com", f"Bearer {AUTH}"), ("api.github.com", None), ("cdn.example.com", None)]

    seen.clear()

    def redirect(request):
        seen.append((request.url.host, request.headers.get("Authorization")))
        if request.url.host == "api.github.com":
            return httpx.Response(302, headers={"Location": "https://mirror.example.com/metadata"})
        return httpx.Response(200, json={"tag_name": "v1.2.0"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(redirect)) as client:
        await github_release.github_public_get(
            client, f"https://api.github.com/repos/{REPO}/releases/latest", token=AUTH
        )
    assert seen == [("api.github.com", f"Bearer {AUTH}"), ("mirror.example.com", None)]


@pytest.mark.asyncio
async def test_no_anonymous_downgrade_for_unknown_repository():
    seen = []

    def respond(request):
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(401, text="upstream response should not be published")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(httpx.HTTPStatusError) as error:
            await github_release.github_public_get(
                client, "https://api.github.com/repos/private/repo/releases/latest", token=AUTH
            )
    assert seen == [f"Bearer {AUTH}"]
    assert github_release.format_github_source_error(error.value) == "GitHub HTTP 401"


@pytest.mark.asyncio
async def test_failed_official_then_good_mirror_is_not_a_failed_check(monkeypatch):
    monkeypatch.setattr(github_release, "iter_mirrors_for_failover", lambda _: iter([GITHUB, MIRROR]))
    seen = []

    def respond(request):
        seen.append((request.url.host, request.headers.get("Authorization")))
        if request.url.host == "api.github.com":
            return httpx.Response(403)
        return httpx.Response(200, json={"tag_name": "v4.8.0", "assets": []})

    client_cls = httpx.AsyncClient
    monkeypatch.setattr(
        github_release.httpx,
        "AsyncClient",
        lambda **kwargs: client_cls(transport=httpx.MockTransport(respond), **kwargs),
    )
    used = []
    trace = git_mirror.update_sources.set(used)
    try:
        result = await github_release.fetch_latest_release("PallasBot/Pallas-Bot", token=AUTH, mirror_scope="bot")
    finally:
        git_mirror.update_sources.reset(trace)
    assert used == [MIRROR.id]
    assert result["tag"] == "v4.8.0"
    assert seen == [("api.github.com", f"Bearer {AUTH}"), (MIRROR.api_prefix.split("/")[2], None)]


@pytest.mark.asyncio
async def test_manifest_and_compare_validate_each_source(webui_modules, monkeypatch):
    from pallas.console.webui import update_manager

    monkeypatch.setattr(update_manager, "iter_mirrors_for_failover", lambda _: iter([MIRROR, GITHUB]))
    seen = []

    def respond(request):
        seen.append((request.url.host, request.headers.get("Authorization")))
        if request.url.host == "github.com":
            return httpx.Response(200, json={"schema_version": 1, "requires": {"bot": {"min_commit": "a" * 40}}})
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"status": "ahead"})
        return httpx.Response(200, json={"error": "invalid mirror result"})

    client_cls = httpx.AsyncClient
    monkeypatch.setattr(
        update_manager.httpx,
        "AsyncClient",
        lambda **kwargs: client_cls(transport=httpx.MockTransport(respond), **kwargs),
    )
    manifest = await update_manager._fetch_webui_release_manifest(
        f"https://github.com/{REPO}/releases/download/v1.2.0/release-manifest.json",
        token=AUTH,
    )
    compare = await update_manager._fetch_bot_commit_compare_status("a" * 40, "b" * 40, token=AUTH)
    assert manifest["requires"]["bot"]["min_commit"] == "a" * 40
    assert compare == "ahead"
    assert seen == [
        (MIRROR.api_prefix.split("/")[2], None),
        ("github.com", None),
        (MIRROR.api_prefix.split("/")[2], None),
        ("api.github.com", f"Bearer {AUTH}"),
    ]


def test_git_mirror_rewrites_only_known_public_origin_temporarily(monkeypatch):
    monkeypatch.setattr(git_mirror, "iter_mirrors_for_failover", lambda _: iter([MIRROR, GITHUB]))
    origin = MIRROR.clone_prefix + "/PallasBot/Pallas-Bot.git"
    attempts = git_mirror.git_update_mirror_attempts(origin)
    assert attempts == [
        (MIRROR.id, []),
        (GITHUB.id, ["-c", f"url.https://github.com/PallasBot/Pallas-Bot.git.insteadOf={origin}"]),
    ]
    assert git_mirror.git_update_mirror_attempts("https://github.com/another/private.git") == [("origin", [])]
    assert git_mirror.git_update_mirror_attempts("git@github.com:PallasBot/Pallas-Bot.git") == [("origin", [])]


@pytest.mark.asyncio
async def test_git_fetch_recovers_after_first_source_timeout(webui_modules, monkeypatch, tmp_path):
    from pallas.console.webui import update_manager

    origin = MIRROR.clone_prefix + "/PallasBot/Pallas-Bot.git"
    monkeypatch.setattr(git_mirror, "iter_mirrors_for_failover", lambda _: iter([MIRROR, GITHUB]))
    monkeypatch.setattr(update_manager, "_BOT_ROOT", Path(tmp_path))
    monkeypatch.setattr(update_manager, "update_git_options", lambda env: ([], env))
    seen = []

    async def start(*args, **kwargs):
        seen.append(args)
        process = AsyncMock(returncode=0)
        process.kill = MagicMock()
        if args[-2:] == ("rev-parse", "--is-inside-work-tree"):
            process.communicate.return_value = (b"true", b"")
        elif args[-3:] == ("config", "--get", "remote.origin.url"):
            process.communicate.return_value = (origin.encode(), b"")
        elif "insteadOf=" in " ".join(args):
            process.communicate.return_value = (b"", b"")
        else:
            process.communicate.side_effect = asyncio.TimeoutError()
        return process

    monkeypatch.setattr(update_manager.asyncio, "create_subprocess_exec", start)
    await update_manager._fetch_bot_origin_refs()
    fetches = [args for args in seen if "fetch" in args]
    assert len(fetches) == 2
    assert not any("insteadOf=" in arg for arg in fetches[0])
    assert any(f"insteadOf={origin}" in arg for arg in fetches[1])
    assert not any("set-url" in args for args in seen)


@pytest.mark.asyncio
async def test_unreachable_newer_webui_manifest_is_not_reported_as_incompatible(webui_modules, monkeypatch):
    from pallas.console.webui import update_manager

    versions = [
        {
            "tag": tag,
            "assets": [
                {"name": name, "url": f"https://github.com/{REPO}/releases/download/{tag}/{name}"}
                for name in ("dist.zip", "release-manifest.json")
            ],
        }
        for tag in ("v1.2.0", "v1.1.2")
    ]
    checked = []

    async def manifest(url, **_kwargs):
        checked.append(url)
        if "/v1.2.0/" in url:
            raise httpx.ReadTimeout("unavailable")
        return {"schema_version": 1, "requires": {"bot": {"min_commit": "a" * 40}}}

    async def pages(*args, **kwargs):
        yield versions

    monkeypatch.setattr(update_manager, "github_release_pages", pages)
    monkeypatch.setattr(update_manager, "_fetch_webui_release_manifest", manifest)
    monkeypatch.setattr(update_manager, "is_bot_commit_compatible", AsyncMock(return_value=True))
    with pytest.raises(update_manager.WebuiReleaseCompatibilityError, match="无法获取有效的 WebUI 发布清单"):
        await update_manager.resolve_compatible_webui_release(REPO, current_commit="b" * 40)
    assert len(checked) == 1 and "/v1.2.0/" in checked[0]


@pytest.mark.asyncio
async def test_docker_requires_official_digest_even_when_mirror_matches(webui_modules, monkeypatch, tmp_path):
    import hashlib

    from packages.pb_webui import bot_release_bundle as bundle
    from pallas.console.webui import update_manager

    asset = "pallas-bot-v1.tar.gz"
    client = httpx.AsyncClient
    official = False

    def respond(request):
        if request.url.host == "api.github.com" and not official:
            return httpx.Response(503)
        metadata = {
            "name": asset,
            "browser_download_url": f"https://github.com/{REPO}/releases/download/v1/{asset}",
            "digest": "sha256:" + hashlib.sha256(b"archive").hexdigest(),
        }
        return httpx.Response(200, json={"tag_name": "v1", "assets": [metadata]})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(update_manager, "iter_mirrors_for_failover", lambda _: iter([MIRROR, GITHUB]))
    downloads = []

    def download(url, path, **kwargs):
        downloads.append(url)
        path.write_bytes(b"archive" if url.startswith("https://github.com/") else b"tampered")

    monkeypatch.setattr(bundle, "sync_stream_download_to_file", download)
    extract = MagicMock()
    monkeypatch.setattr(bundle, "safe_extract_release_bundle", extract)
    with pytest.raises(bundle.ReleaseBundleError, match="SHA-256"):
        await bundle.prepare_docker_release_bundle(temp_root=tmp_path, repo=REPO, tag="v1")
    extract.assert_not_called()
    assert not downloads
    official = True
    await bundle.prepare_docker_release_bundle(temp_root=tmp_path, repo=REPO, tag="v1")
    extract.assert_called_once()
    assert len(downloads) == 2
