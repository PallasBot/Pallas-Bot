"""Bot / WebUI 在线更新。"""

from __future__ import annotations

import asyncio
import sysconfig
import tempfile
from collections.abc import Callable  # noqa: TC003
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from nonebot import logger

from pallas.console.webui.update_manager import (
    DEFAULT_WEBUI_DIST_ZIP_ASSET,
    DEFAULT_WEBUI_DIST_ZIP_REPO,
    BotGitUpdateError,
    exclusive_update,
    normalize_webui_dist_zip_repo,
)
from pallas.core.foundation.bot_version import pallas_bot_repo_root, write_runtime_overlay_version
from pallas.core.foundation.config.repo_settings import merged_repo_settings_upper
from pallas.core.foundation.fs_lock import atomic_write_text
from pallas.core.shared.utils.format_exception import format_exception_for_log
from pallas.core.shared.utils.github_release import format_github_source_error
from pallas.core.shared.utils.update_network import update_github_token
from pallas.core.shared.utils.update_preflight import check_runtime, require_space

if TYPE_CHECKING:
    from pallas.console.webui.update_manager import WebuiReleaseChannel

ProgressReporter = Callable[[int, str], None]


class WebuiUpdateError(Exception):
    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(detail)


def validate_docker_bot_update(
    deployment: dict[str, Any],
    *,
    mode: str,
    strategy: str = "safe",
) -> bool:
    if deployment.get("deployment_mode") != "docker":
        return False
    from pallas.console.webui.update_manager import BotGitUpdateError

    if mode != "release":
        raise BotGitUpdateError("Docker 部署仅支持正式 Release 更新；不支持 Commit 或分支更新")
    if strategy == "force":
        raise BotGitUpdateError("Docker Release 更新不支持 force/reset 语义")
    return True


async def sync_docker_release_dependencies(
    root: Path,
    *,
    on_progress: ProgressReporter | None = None,
) -> None:
    if on_progress is not None:
        on_progress(86, "同步 Docker Runtime 依赖…")
    requirements = root.parent / "requirements.txt"
    deps = root / ".pallas-deps"
    if deps.exists():
        raise BotGitUpdateError("部署包包含保留的依赖目录")
    await run_dependency_step(root, "export", "--frozen", "--no-dev", "--no-emit-project", "-o", str(requirements))
    await run_dependency_step(root, "pip", "install", "--target", str(deps), "-r", str(requirements), "--no-cache-dir")


async def run_dependency_step(root: Path, *args: str) -> None:
    process = await asyncio.create_subprocess_exec(
        "uv",
        *args,
        cwd=str(root),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await asyncio.wait_for(process.communicate(), timeout=900)
    except (TimeoutError, asyncio.CancelledError) as err:
        process.kill()
        await process.wait()
        if isinstance(err, asyncio.CancelledError):
            raise
        raise BotGitUpdateError("Docker Release 依赖同步超时", status_code=504) from err
    if process.returncode != 0:
        raise BotGitUpdateError(
            f"Docker Release 依赖准备失败（uv {args[0]}），原环境未改动，请检查包源或重建镜像", status_code=500
        )


def activate_docker_release(bundle, root: Path, site: Path) -> dict[str, Any]:
    from packages.pb_webui.bot_release_bundle import release_transaction

    hook = site / "pallas_runtime_overlay.pth"
    previous = hook.read_text(encoding="utf-8") if hook.exists() else None
    with release_transaction(bundle, root) as result:
        try:
            atomic_write_text(hook, f"import sys; sys.path.insert(0, {str(root / '.pallas-deps')!r})\n")
            check_runtime(root)
            write_runtime_overlay_version(bundle.tag)
        except BaseException:
            if previous is None:
                hook.unlink(missing_ok=True)
            else:
                atomic_write_text(hook, previous)
            raise
    return result


@exclusive_update(BotGitUpdateError)
async def apply_docker_bot_release(
    *,
    github_token: str,
    repo: str,
    target_tag: str = "",
    on_progress: ProgressReporter | None = None,
) -> dict[str, Any]:
    from packages.pb_webui.bot_release_bundle import ReleaseBundleError, prepare_docker_release_bundle
    from pallas.console.cli.ai_supervisor import running_in_docker
    from pallas.console.webui.update_manager import BotGitUpdateError, official_bot_release

    if not running_in_docker():
        raise BotGitUpdateError("无法确认当前为 Docker 容器，已拒绝覆盖程序和依赖，请检查部署方式")
    tag = (target_tag or "").strip()
    if not tag:
        release = await official_bot_release(repo, token=github_token)
        tag = str(release.get("tag_name") or "").strip()
    if not tag:
        raise BotGitUpdateError("GitHub 未返回可用的正式 Release", status_code=502)

    root = pallas_bot_repo_root()
    try:
        site = Path(sysconfig.get_path("purelib"))
        require_space(site)
        require_space(root)
        with tempfile.TemporaryDirectory(prefix="pallas-bot-release-", ignore_cleanup_errors=True) as tmp:
            bundle = await prepare_docker_release_bundle(
                temp_root=Path(tmp),
                repo=repo,
                tag=tag,
                github_token=github_token,
                on_progress=on_progress,
            )
            await sync_docker_release_dependencies(bundle.root, on_progress=on_progress)
            await asyncio.to_thread(check_runtime, bundle.root)
            if on_progress:
                on_progress(91, "切换程序和依赖并验证启动条件…")
            task = asyncio.create_task(asyncio.to_thread(activate_docker_release, bundle, root, site))
            try:
                result = await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise
    except (ReleaseBundleError, OSError, ValueError) as err:
        raise BotGitUpdateError(
            f"{err}。已停止更新，请检查磁盘和容器日志，必要时用原镜像重建", status_code=400
        ) from err
    return {
        **result,
        "deployment_mode": "docker",
        "container_overlay_update": True,
        "message": "当前容器已更新；重建容器会恢复为镜像内版本。",
    }


def webui_update_settings_from_repo() -> dict[str, str]:
    env = merged_repo_settings_upper()
    return {
        "repo": normalize_webui_dist_zip_repo(env.get("PALLAS_WEBUI_DIST_ZIP_REPO") or DEFAULT_WEBUI_DIST_ZIP_REPO),
        "asset": (env.get("PALLAS_WEBUI_DIST_ZIP_ASSET") or DEFAULT_WEBUI_DIST_ZIP_ASSET).strip(),
        "tag": (env.get("PALLAS_WEBUI_DIST_ZIP_TAG") or "").strip(),
        "github_token": update_github_token(env),
    }


@exclusive_update(WebuiUpdateError)
async def apply_webui_dist_update(
    *,
    repo: str | None = None,
    asset: str | None = None,
    tag: str | None = None,
    channel: WebuiReleaseChannel = "stable",
    github_token: str | None = None,
    refresh_runtime_meta: bool = False,
    on_progress: ProgressReporter | None = None,
) -> dict[str, str]:
    from pallas.console.webui.update_manager import (
        WebuiReleaseCompatibilityError,
        download_and_extract_dist_zip,
        get_webui_dist_version,
        map_webui_download_progress,
        normalize_webui_dist_zip_repo,
        resolve_compatible_webui_release,
        webui_public_path,
    )

    def report(pct: int, message: str) -> None:
        if on_progress is not None:
            on_progress(pct, message)

    defaults = webui_update_settings_from_repo()
    repo_name = normalize_webui_dist_zip_repo(repo if repo is not None else defaults["repo"])
    asset_name = (asset if asset is not None else defaults["asset"]).strip() or "dist.zip"
    tag_name = (tag if tag is not None else defaults["tag"] if channel == "stable" else "").strip()
    token = github_token if github_token is not None else defaults["github_token"]
    public = webui_public_path()

    logger.info(
        "WebUI online update started for repository [{}], asset [{}], and tag [{}]",
        repo_name,
        asset_name,
        tag_name or "(latest)",
    )
    report(3, "解析 GitHub Release 下载地址…")
    try:
        selected = await resolve_compatible_webui_release(
            repo_name,
            asset_name,
            tag_name,
            token=token,
            channel=channel,
        )
    except WebuiReleaseCompatibilityError as e:
        raise WebuiUpdateError(str(e)) from None
    except (httpx.HTTPError, TimeoutError) as e:
        err_msg = format_github_source_error(e)
        logger.warning("[CLI] WebUI 发布信息读取失败：{}", err_msg)
        raise WebuiUpdateError("WebUI 发布信息读取失败：" + err_msg) from None
    selected_url = str(selected.get("asset_url") or "").strip()
    selected_tag = str(selected.get("tag") or "").strip()
    selected_commit = str(selected.get("bot_commit") or "").strip() or None
    if not selected_url or not selected_tag:
        raise WebuiUpdateError("兼容的 WebUI Release 缺少固定下载地址")
    url_candidates = [selected_url]

    errors: list[str] = []
    download_progress = map_webui_download_progress(report, base=8, span=72)
    for i, candidate in enumerate(url_candidates, start=1):
        logger.info("[CLI] WebUI 更新尝试 {}/{}", i, len(url_candidates))
        report(6, f"尝试下载源 {i}/{len(url_candidates)}…")
        try:
            await download_and_extract_dist_zip(
                public,
                candidate,
                installed_tag=selected_tag,
                digest=str(selected.get("digest") or ""),
                on_download_progress=download_progress,
                on_stage=report,
                require_compatible_manifest=True,
                github_token=token,
                current_commit=selected_commit,
            )
            errors.clear()
            break
        except Exception as e:  # noqa: BLE001
            err_msg = (
                format_github_source_error(e)
                if isinstance(e, (httpx.HTTPError, TimeoutError))
                else format_exception_for_log(e)
            )
            errors.append(err_msg)
            logger.warning("[CLI] WebUI 下载/解压失败 {}", err_msg)
    if errors:
        raise WebuiUpdateError("下载失败: " + " | ".join(errors))

    report(94, "读取已安装版本…")
    new_tag = selected_tag

    try:
        dist_ver = get_webui_dist_version()
    except Exception:  # noqa: BLE001
        dist_ver = ""
    effective_version = (dist_ver or "").strip() or new_tag or "unknown"

    if refresh_runtime_meta:
        from packages.pb_webui.api import invalidate_health_snapshot
        from packages.pb_webui.console_meta_store import get_console_meta, set_console_meta

        set_console_meta({**get_console_meta(), "version": effective_version})
        invalidate_health_snapshot()

    logger.info("[CLI] WebUI 已更新至 {}（发布 tag: {}）", effective_version, new_tag)
    report(100, f"更新成功（{effective_version}）")
    return {
        "tag": new_tag,
        "version": effective_version,
        "message": "更新成功",
    }


@exclusive_update(BotGitUpdateError)
async def apply_bot_update(
    *,
    github_token: str | None = None,
    repo: str = "PallasBot/Pallas-Bot",
    restart: bool = False,
    require_clean: bool = False,
    track: str | None = None,
    preferred_branch: str | None = None,
    on_progress: ProgressReporter | None = None,
) -> dict[str, Any]:
    from packages.pb_webui.webui_auto_update import get_pallas_webui_config
    from pallas.console.cli.bot_process import bot_lifecycle_available, schedule_bot_restart
    from pallas.console.webui.update_manager import (
        BotGitUpdateError,
        apply_bot_repository_update,
        inspect_bot_deployment,
        normalize_bot_update_track,
    )

    defaults = webui_update_settings_from_repo()
    token = defaults["github_token"] if github_token is None else github_token
    cfg = get_pallas_webui_config()
    update_track = normalize_bot_update_track(
        track if track is not None else getattr(cfg, "pallas_bot_update_track", "release")
    )
    from packages.pb_webui.bot_git_manage import normalize_bot_git_track_branch

    branch = normalize_bot_git_track_branch(
        preferred_branch if preferred_branch is not None else str(getattr(cfg, "pallas_bot_update_branch", "") or "")
    )
    try:
        deployment = inspect_bot_deployment()
        if validate_docker_bot_update(deployment, mode=update_track):
            result = await apply_docker_bot_release(
                github_token=token,
                repo=repo,
                on_progress=on_progress,
            )
        else:
            result = await apply_bot_repository_update(
                github_token=token,
                repo=repo,
                track=update_track,
                require_clean=require_clean,
                preferred_branch=branch,
                on_progress=on_progress,
            )
    except BotGitUpdateError:
        raise
    scheduled = False
    if restart and bot_lifecycle_available():
        if on_progress is not None:
            on_progress(96, "安排进程重启…")
        scheduled = schedule_bot_restart(delay_s=3.0)
    out = dict(result)
    out["restart_scheduled"] = scheduled
    if restart:
        base = str(out.get("message") or "").rstrip()
        note = "已安排 Bot 重启。" if scheduled else "未能安排自动重启，请手动重启 Bot。"
        out["message"] = f"{base} {note}".strip() if base else note
    if on_progress is not None:
        on_progress(100, str(out.get("message") or "完成"))
    return out
