"""GitHub Release 工具函数。

提供：
- :func:`github_release_api_url` — 构造 GitHub Releases API URL
- :func:`github_auth_headers` — Bearer 鉴权头
- :func:`github_release_asset_url` / :func:`github_release_asset_url_candidates` — releases/download 直链
- :func:`release_tag_from_github_final_url` — 从 ``…/releases/tag/{tag}`` 解析 tag
- :func:`fetch_latest_release_tag_via_github_web` — API 不可用时经 github.com 跳转解析最新 tag
- :func:`fetch_github_releases` — 获取 release 列表
- :func:`fetch_latest_release` — 获取最新单条 release 摘要
- :func:`aggregate_release_notes` — 将 current→latest 区间说明拼成更新页用 markdown
"""

from __future__ import annotations

import contextlib
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urlparse

import httpx

from pallas.core.shared.utils.git_mirror import iter_mirrors_for_failover, request_with_mirrors
from pallas.core.shared.utils.update_network import update_httpx_options

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Generator

_RELEASE_TYPE_FOOTER_RE = re.compile(r"^>\s*\*\*类型\*\*[：:].*$", re.MULTILINE)
_DEFAULT_NOTES_MAX = 12000
_DEFAULT_MAX_RELEASES = 10
_DEFAULT_RELEASES_FETCH_LIMIT = 30


@contextlib.contextmanager
def github_request_ssl_env() -> Generator[None, None, None]:
    """若 ``SSL_CERT_FILE`` / ``REQUESTS_CA_BUNDLE`` / ``CURL_CA_BUNDLE`` 指向不存在的路径，

    OpenSSL 会在加载 CA 时抛 ``FileNotFoundError``，导致 GitHub 更新检查失败。临时移除无效项。
    """
    removed: dict[str, str] = {}
    for key in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        raw = (os.environ.get(key) or "").strip()
        if not raw:
            continue
        try:
            ok = Path(raw).is_file()
        except OSError:
            ok = False
        if not ok:
            val = os.environ.pop(key, None)
            if val is not None:
                removed[key] = val
    try:
        yield
    finally:
        for k, v in removed.items():
            os.environ[k] = v


def github_release_api_url(repo: str, tag: str = "") -> str:
    """返回 GitHub Releases API URL。

    - ``tag`` 为空 → ``/releases/latest``
    - ``tag`` 非空 → ``/releases/tags/{tag}``
    """
    owner, _, name = (repo or "").strip().partition("/")
    if not owner or not name:
        msg = f"无效的 GitHub 仓库名: {repo!r}，应为 Owner/Repo"
        raise ValueError(msg)
    if not (tag or "").strip():
        return f"https://api.github.com/repos/{owner}/{name}/releases/latest"
    return f"https://api.github.com/repos/{owner}/{name}/releases/tags/{tag.strip()}"


def github_auth_headers(token: str = "") -> dict[str, str]:
    """构造 GitHub API 鉴权头；token 为空时返回空字典。"""
    t = (token or "").strip()
    if not t:
        return {}
    return {"Authorization": f"Bearer {t}"}


_github_auth_headers = github_auth_headers


async def github_public_get(client: httpx.AsyncClient, url: str, *, token: str = "") -> httpx.Response:
    """Use a saved PAT only for the official HTTPS GitHub API, never a mirror.

    Build the request explicitly to remove any inherited Authorization. HTTPX
    strips it on cross-origin redirects; disabling client auth also prevents
    accidental replacement by configured credentials.
    """
    request = client.build_request("GET", url)
    request.headers.pop("Authorization", None)
    if request.url.scheme == "https" and request.url.host == "api.github.com" and request.url.port is None:
        request.headers.update(github_auth_headers(token))
    response = await client.send(request, auth=None, follow_redirects=True)
    if (
        response.status_code == 401
        and "Authorization" in request.headers
        and request.url.path.lower().startswith(("/repos/pallasbot/pallas-bot/", "/repos/pallasbot/pallas-bot-webui/"))
    ):
        # These known public repositories can be read anonymously if a saved
        # token expired or was revoked. Never repeat the rejected credential.
        anonymous = client.build_request("GET", url)
        anonymous.headers.pop("Authorization", None)
        try:
            fallback = await client.send(anonymous, auth=None, follow_redirects=True)
        except httpx.RequestError:
            pass
        else:
            if fallback.is_success:
                return fallback
    response.raise_for_status()
    return response


def parse_github_release(response: httpx.Response) -> dict[str, Any]:
    data = response.json()
    if not isinstance(data, dict) or not str(data.get("tag_name") or "").strip():
        raise ValueError("GitHub 发布信息格式异常")
    if "assets" in data and not isinstance(data["assets"], list):
        raise ValueError("GitHub 发布资产格式异常")
    return data


def format_github_source_error(exc: BaseException) -> str:
    """No upstream body or URL: mirror responses can reflect sensitive data."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        headers = exc.response.headers
        if status == 429 or (
            status == 403 and (headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers)
        ):
            return f"GitHub API 限流（HTTP {status}），请稍后重试或检查 GitHub 令牌"
        return f"GitHub HTTP {exc.response.status_code}"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "GitHub 请求超时"
    if isinstance(exc, httpx.RequestError):
        return f"GitHub 网络异常（{type(exc).__name__}）"
    if isinstance(exc, (ValueError, TypeError)):
        return "GitHub 响应格式异常"
    return f"GitHub 请求异常（{type(exc).__name__}）"


def github_release_asset_url(repo: str, asset_name: str, tag: str = "") -> str:
    """GitHub Releases 网页直链。"""
    owner_part, _, name_part = (repo or "").strip().partition("/")
    if not owner_part or not name_part:
        msg = f"无效的 GitHub 仓库名: {repo!r}，应为 Owner/Repo"
        raise ValueError(msg)
    encoded = quote((asset_name or "").strip(), safe=".")
    if not encoded:
        raise ValueError("发布资产名不能为空")
    if not (tag or "").strip():
        return f"https://github.com/{owner_part}/{name_part}/releases/latest/download/{encoded}"
    return f"https://github.com/{owner_part}/{name_part}/releases/download/{(tag or '').strip()}/{encoded}"


def github_release_asset_url_candidates(repo: str, asset_name: str, tag: str = "") -> list[str]:
    """返回可尝试的下载地址：优先固定 tag，其次 latest。"""
    out: list[str] = []
    tag_clean = (tag or "").strip()
    if tag_clean:
        out.append(github_release_asset_url(repo, asset_name, tag_clean))
    out.append(github_release_asset_url(repo, asset_name, ""))
    dedup: list[str] = []
    seen: set[str] = set()
    for u in out:
        if u in seen:
            continue
        seen.add(u)
        dedup.append(u)
    return dedup


def normalize_release_tag(tag: str) -> str:
    """用于比对：去空白、小写，并去掉常见 semver 前导 ``v``。"""
    t = (tag or "").strip().lower()
    if len(t) > 1 and t.startswith("v") and t[1].isdigit():
        return t[1:]
    return t


def release_tags_equivalent(a: str, b: str) -> bool:
    """两枚发行标签是否视为同一版本。"""
    return normalize_release_tag(a) == normalize_release_tag(b)


def clean_release_notes_body(body: str) -> str:
    """去掉历史 Release 脚注中的「类型」行，并压缩首尾空白。"""
    text = _RELEASE_TYPE_FOOTER_RE.sub("", body or "")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def aggregate_release_notes(
    releases: list[dict[str, Any]],
    *,
    current_tag: str,
    latest_tag: str,
    max_releases: int = _DEFAULT_MAX_RELEASES,
    notes_max: int = _DEFAULT_NOTES_MAX,
    changelog_url: str = "",
    releases_url: str = "",
) -> str:
    """将 GitHub releases（新→旧）拼成 current→latest 的累加说明。

    - 跳过预发布（除非该 tag 即 ``latest_tag``）
    - 遇到 ``current_tag`` 停止（不含当前已安装版）
    - 最多 ``max_releases`` 条；总长超过 ``notes_max`` 时截断并附链接
    - 若区间为空（已最新），回退为仅 latest 一条（有 body 时）
    """
    current = (current_tag or "").strip()
    latest = (latest_tag or "").strip()
    if not latest:
        return ""

    selected: list[dict[str, Any]] = []
    hit_current = False
    truncated_by_count = False
    latest_index = next(
        (
            index
            for index, rel in enumerate(releases)
            if isinstance(rel, dict)
            and release_tags_equivalent(
                str(rel.get("tag") or rel.get("tag_name") or ""),
                latest,
            )
        ),
        None,
    )
    release_range = releases[latest_index:] if latest_index is not None else releases
    for rel in release_range:
        if not isinstance(rel, dict):
            continue
        tag = str(rel.get("tag") or rel.get("tag_name") or "").strip()
        if not tag:
            continue
        if bool(rel.get("draft")):
            continue
        if bool(rel.get("prerelease")) and not release_tags_equivalent(tag, latest):
            continue
        if current and release_tags_equivalent(tag, current):
            hit_current = True
            break
        selected.append(rel)
        if len(selected) >= max(1, int(max_releases)):
            truncated_by_count = True
            break

    if not selected:
        for rel in releases:
            if not isinstance(rel, dict):
                continue
            tag = str(rel.get("tag") or rel.get("tag_name") or "").strip()
            if tag and not bool(rel.get("draft")) and release_tags_equivalent(tag, latest):
                selected = [rel]
                truncated_by_count = False
                hit_current = True
                break

    blocks: list[str] = []
    for rel in selected:
        tag = str(rel.get("tag") or rel.get("tag_name") or "").strip()
        body = clean_release_notes_body(str(rel.get("body") or ""))
        if body:
            blocks.append(f"## {tag}\n\n{body}")
        else:
            blocks.append(f"## {tag}\n\n（无发行说明正文）")

    text = "\n\n".join(blocks).strip()
    foot_parts: list[str] = []
    if truncated_by_count or not hit_current:
        if changelog_url:
            foot_parts.append(f"[CHANGELOG.md]({changelog_url})")
        if releases_url:
            foot_parts.append(f"[GitHub Releases]({releases_url})")
        if foot_parts:
            reason = "仅展示最近若干版本" if truncated_by_count else "未在列表中定位当前版本"
            text = f"{text}\n\n…（{reason}，完整历史见 {' · '.join(foot_parts)}）".strip()

    limit = max(512, int(notes_max))
    if len(text) <= limit:
        return text
    cut = text[:limit].rstrip()
    more: list[str] = []
    if changelog_url:
        more.append(f"[CHANGELOG.md]({changelog_url})")
    if releases_url:
        more.append(f"[GitHub Releases]({releases_url})")
    suffix = " · ".join(more) if more else "Release 页面"
    return f"{cut}\n\n…（已截断，完整内容见 {suffix}）"


async def fetch_release_notes_range(
    repo: str,
    *,
    current_tag: str,
    latest_tag: str,
    token: str = "",
    user_agent: str = "Pallas-Bot/1.0",
    limit: int | None = _DEFAULT_RELEASES_FETCH_LIMIT,
    max_releases: int = _DEFAULT_MAX_RELEASES,
    notes_max: int = _DEFAULT_NOTES_MAX,
    changelog_url: str = "",
    mirror_scope: str | None = "bot",
) -> str:
    """拉取仓库最近 releases 并拼成更新说明。失败时返回空串。"""
    owner, _, name = (repo or "").strip().partition("/")
    if not owner or not name:
        return ""
    releases_url = f"https://github.com/{owner}/{name}/releases"
    headers: dict[str, str] = {"User-Agent": user_agent}
    with github_request_ssl_env():
        async with httpx.AsyncClient(
            **(update_httpx_options() if mirror_scope in {"bot", "webui"} else {}),
            follow_redirects=True,
            timeout=httpx.Timeout(15.0, connect=8.0),
            headers=headers,
        ) as client:
            releases = await fetch_github_releases(
                repo,
                client=client,
                limit=limit,
                token=token,
                mirror_scope=mirror_scope,
            )
    return aggregate_release_notes(
        releases,
        current_tag=current_tag,
        latest_tag=latest_tag,
        max_releases=max_releases,
        notes_max=notes_max,
        changelog_url=changelog_url,
        releases_url=releases_url,
    )


def release_tag_from_github_final_url(url: str) -> str:
    """从跳转后的 GitHub releases 页 URL 解析 tag。"""
    segments = [s for s in urlparse(url).path.split("/") if s]
    for i, seg in enumerate(segments):
        if seg == "tag" and i + 1 < len(segments):
            return unquote(segments[i + 1])
    return ""


async def fetch_latest_release_tag_via_github_web(
    repo: str,
    *,
    token: str = "",
    user_agent: str = "Pallas-Bot/1.0",
    client_timeout: httpx.Timeout | None = None,
    mirror_scope: str | None = None,
) -> dict[str, str]:
    """GET ``github.com/{owner}/{repo}/releases/latest`` 并跟随跳转，解析当前最新 tag。"""
    owner_part, _, name_part = (repo or "").strip().partition("/")
    if not owner_part or not name_part:
        msg = f"无效的 GitHub 仓库名: {repo!r}，应为 Owner/Repo"
        raise ValueError(msg)
    page_url = f"https://github.com/{owner_part}/{name_part}/releases/latest"
    eff_timeout = client_timeout or httpx.Timeout(15.0, connect=8.0)
    headers: dict[str, str] = {"User-Agent": user_agent}
    mirrors = list(iter_mirrors_for_failover(mirror_scope))

    async def getter(url: str) -> dict[str, str]:
        resp = await github_public_get(client, url)
        final_url = str(resp.url)
        tag = release_tag_from_github_final_url(final_url)
        if not tag:
            msg = "无法从 GitHub 网页解析 release tag"
            raise ValueError(msg)
        return {"tag": tag, "html_url": final_url}

    with github_request_ssl_env():
        async with httpx.AsyncClient(
            **(update_httpx_options() if mirror_scope in {"bot", "webui"} else {}),
            follow_redirects=True,
            timeout=eff_timeout,
            headers=headers,
        ) as client:
            return await request_with_mirrors(page_url, mirrors, getter, fast_failover=mirror_scope in {"bot", "webui"})


async def fetch_github_releases(
    repo: str,
    *,
    client: httpx.AsyncClient,
    limit: int | None = 10,
    token: str = "",
    mirror_scope: str | None = "bot",
    raise_on_error: bool = False,
) -> list[dict[str, Any]]:
    """从 GitHub API 获取最近的 release 列表。

    返回 ``[{tag, body, html_url, assets: [{name, url}], ...}]``。
    """
    releases = []
    async for page in github_release_pages(
        repo,
        client=client,
        token=token,
        mirror_scope=mirror_scope,
        raise_on_error=raise_on_error,
        page_size=100 if limit is None else max(1, min(int(limit), 100)),
    ):
        releases.extend(page)
        if limit is not None:
            return releases[: int(limit)]
    return releases


async def github_release_pages(
    repo: str,
    *,
    client: httpx.AsyncClient,
    token: str,
    mirror_scope: str | None,
    raise_on_error: bool = True,
    page_size: int = 100,
) -> AsyncIterator[list[dict[str, Any]]]:
    owner, _, name = (repo or "").strip().partition("/")
    if not owner or not name:
        return
    api_url = f"https://api.github.com/repos/{owner}/{name}/releases?per_page={page_size}"
    mirrors = list(iter_mirrors_for_failover(mirror_scope))

    async def getter(url: str) -> tuple[list[dict[str, Any]], str]:
        resp = await github_public_get(client, url, token=token)
        data = resp.json()
        if not isinstance(data, list) or any(
            not isinstance(item, dict) or not str(item.get("tag_name") or "").strip() for item in data
        ):
            raise ValueError("GitHub 发布列表格式异常")
        next_link = resp.links.get("next")
        next_page = str(next_link.get("url") or "").strip() if next_link else ""
        # GitHub's Link may be rewritten by a mirror; recover its official API
        # URL so the next page can use the same failover order.
        if next_page:
            for mirror in mirrors:
                prefix = mirror.api_prefix.rstrip("/") + "/"
                if next_page.startswith(prefix):
                    next_page = "https://api.github.com/" + next_page[len(prefix) :]
                    break
            if not next_page.startswith("https://api.github.com/"):
                raise ValueError("GitHub 发布列表分页地址异常")
        return data, next_page

    next_url: str | None = api_url
    seen_urls: set[str] = set()
    while next_url and next_url not in seen_urls:
        seen_urls.add(next_url)
        try:
            data, next_page = await request_with_mirrors(
                next_url, mirrors, getter, fast_failover=mirror_scope in {"bot", "webui"}
            )
        except Exception:  # noqa: BLE001
            if raise_on_error:
                raise
            return
        yield normalize_release_page(data)
        next_url = next_page


def normalize_release_page(page: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rel in page:
        tag = str(rel.get("tag_name", "")).strip()
        if not tag:
            continue
        assets = [
            {
                "name": str(a.get("name", "")),
                "url": str(a.get("browser_download_url", "")),
                **({"digest": a["digest"]} if a.get("digest") else {}),
            }
            for a in (rel.get("assets") or [])
            if isinstance(a, dict) and a.get("name") and a.get("browser_download_url")
        ]
        out.append({
            "tag": tag,
            "tag_name": tag,
            "name": str(rel.get("name") or tag).strip(),
            "prerelease": bool(rel.get("prerelease", False)),
            "draft": bool(rel.get("draft", False)),
            "published_at": str(rel.get("published_at") or ""),
            "html_url": str(rel.get("html_url") or "").strip(),
            "body": str(rel.get("body") or "").strip(),
            "assets": assets,
        })
    return out


async def fetch_latest_release(
    repo: str,
    *,
    user_agent: str = "Pallas-Bot/1.0",
    token: str = "",
    preferred_asset_name: str | None = None,
    include_asset_url: bool = True,
    mirror_scope: str | None = None,
) -> dict[str, Any]:
    """获取指定仓库最新 release 的摘要信息。

    返回 ``{tag, html_url, asset_url, body}``。

    - ``body``：Release 说明，来自 API；可能为空串。
    - ``asset_url``：``include_asset_url=False`` 时恒为空字符串；否则优先匹配
      ``preferred_asset_name``，否则取第一个 ``.zip`` 资产。
    """
    api_url = github_release_api_url(repo)
    headers: dict[str, str] = {"User-Agent": user_agent}
    mirrors = list(iter_mirrors_for_failover(mirror_scope))

    async def getter(url: str) -> dict[str, Any]:
        return parse_github_release(await github_public_get(client, url, token=token))

    with github_request_ssl_env():
        async with httpx.AsyncClient(
            **(update_httpx_options() if mirror_scope in {"bot", "webui"} else {}),
            follow_redirects=True,
            timeout=httpx.Timeout(15.0, connect=8.0),
            headers=headers,
        ) as client:
            data = await request_with_mirrors(api_url, mirrors, getter, fast_failover=mirror_scope in {"bot", "webui"})
    tag = str(data.get("tag_name") or "").strip()
    html_url = str(data.get("html_url") or "").strip()
    body = str(data.get("body") or "").strip()
    asset_url = ""
    if include_asset_url:
        assets = data.get("assets") or []
        pref = (preferred_asset_name or "").strip().lower()
        if pref:
            for item in assets:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name", "")).strip()
                if name.lower() == pref:
                    asset_url = str(item.get("browser_download_url", "") or "").strip()
                    break
        if not asset_url:
            for item in assets:
                if isinstance(item, dict) and str(item.get("name", "")).lower().endswith(".zip"):
                    asset_url = str(item.get("browser_download_url", "") or "").strip()
                    break
    return {"tag": tag, "html_url": html_url, "asset_url": asset_url, "body": body}
