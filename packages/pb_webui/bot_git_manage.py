"""Bot git 管理：状态、历史与定向 checkout/reset。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import uuid
from collections.abc import Callable
from typing import Any

import httpx
from nonebot import logger

from packages.pb_webui.manager import (
    BotGitUpdateError,
    bot_branch_update_probe,
    exclusive_update,
    fetch_bot_origin_refs,
    fetch_latest_bot_release,
    get_bot_current_version,
    inspect_bot_deployment,
    is_bot_release_style_tag,
    normalize_bot_update_track,
    public_git_recovery_fields,
    resolve_bot_upstream_ref,
)
from pallas.core.foundation.bot_version import pallas_bot_repo_root
from pallas.core.shared.utils.format_exception import format_exception_for_log
from pallas.core.shared.utils.git_mirror import git_update_mirror_attempts
from pallas.core.shared.utils.github_release import fetch_github_releases, format_github_source_error
from pallas.core.shared.utils.update_network import update_git_options, update_httpx_options
from pallas.core.shared.utils.update_preflight import (
    check_git_target,
    check_runtime,
    require_space,
    source_dependency_notice,
)

ProgressReporter = Callable[[int, str], None]

_GIT_LOG_COMMIT_FORMAT = "%H|%ai|%s"
_GIT_TAG_LIST_FORMAT = "%(refname:short)|%(creatordate:iso)|%(subject)"
# 控制台分支轨道仅允许官方主干，避免误切到 feature / 本地克隆分支
BOT_GIT_TRACK_BRANCHES: tuple[str, ...] = ("dev", "main")


def bot_repo_root():
    return pallas_bot_repo_root()


def normalize_bot_git_track_branch(value: object, *, default: str = "dev") -> str:
    """将分支名规范为允许列表中的一项；空值保留自动选择，非法时回落 default。"""
    name = str(value or "").strip().removeprefix("origin/")
    if not name:
        return ""
    if name in BOT_GIT_TRACK_BRANCHES:
        return name
    fallback = str(default or "dev").strip()
    return fallback if fallback in BOT_GIT_TRACK_BRANCHES else "dev"


def require_bot_git_track_branch(value: object) -> str:
    """apply 路径：显式非法分支名直接拒绝（空串自动解析上游）。"""
    name = str(value or "").strip().removeprefix("origin/")
    if not name or name in BOT_GIT_TRACK_BRANCHES:
        return name
    allowed = " / ".join(BOT_GIT_TRACK_BRANCHES)
    raise BotGitUpdateError(
        f"分支轨道仅允许跟踪 {allowed}，收到：{name}",
        status_code=400,
    )


def list_bot_track_branches() -> list[str]:
    """控制台可选跟踪分支（固定 allowlist）。"""
    return list(BOT_GIT_TRACK_BRANCHES)


def git_rev_parse_text(*args: str, timeout_s: float = 8.0) -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", *args],
            cwd=bot_repo_root(),
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        ).strip()
    except Exception:  # noqa: BLE001
        return None


def normalize_git_history_mode(value: object) -> str:
    mode = str(value or "").strip().lower()
    return "release" if mode == "release" else "commit"


def normalize_git_apply_mode(value: object) -> str:
    return normalize_git_history_mode(value)


def normalize_git_apply_strategy(value: object) -> str:
    strategy = str(value or "").strip().lower()
    return "force" if strategy == "force" else "safe"


def list_bot_remote_branches() -> list[str]:
    try:
        out = subprocess.check_output(
            ["git", "for-each-ref", "--format=%(refname:short)", "refs/remotes/origin"],
            cwd=bot_repo_root(),
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8.0,
        )
    except Exception:  # noqa: BLE001
        return []
    names: list[str] = []
    for line in out.splitlines():
        short = line.strip().removeprefix("origin/")
        if not short or short == "HEAD":
            continue
        names.append(short)
    return sorted(set(names))


def get_bot_head_info() -> dict[str, str] | None:
    sha = git_rev_parse_text("HEAD")
    if not sha:
        return None
    short_sha = git_rev_parse_text("--short=7", "HEAD") or (sha[:7] if len(sha) >= 7 else sha)
    tag = ""
    try:
        tag = subprocess.check_output(
            ["git", "describe", "--tags", "--exact-match"],
            cwd=bot_repo_root(),
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8.0,
        ).strip()
    except Exception:  # noqa: BLE001
        tag = ""
    date = ""
    message = ""
    try:
        log_line = subprocess.check_output(
            ["git", "log", "-1", "--format=%ai|%s", "HEAD"],
            cwd=bot_repo_root(),
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8.0,
        ).strip()
        if "|" in log_line:
            date, message = log_line.split("|", 1)
    except Exception:  # noqa: BLE001
        pass
    return {
        "sha": sha,
        "short_sha": short_sha,
        "tag": tag,
        "date": date.strip(),
        "message": message.strip(),
    }


def parse_commit_history_line(line: str) -> dict[str, str] | None:
    raw = (line or "").strip()
    if not raw:
        return None
    parts = raw.split("|", 2)
    if len(parts) != 3:
        return None
    sha, date, message = (p.strip() for p in parts)
    if not sha:
        return None
    short_ref = sha[:7] if len(sha) >= 7 else sha
    return {
        "kind": "commit",
        "ref": sha,
        "short_ref": short_ref,
        "date": date,
        "message": message,
    }


def parse_release_history_line(line: str) -> dict[str, str] | None:
    raw = (line or "").strip()
    if not raw:
        return None
    parts = raw.split("|", 2)
    if len(parts) != 3:
        return None
    ref, date, message = (p.strip() for p in parts)
    if not ref or not is_bot_release_style_tag(ref):
        return None
    return {
        "kind": "release",
        "ref": ref,
        "short_ref": ref,
        "date": date,
        "message": message,
    }


def history_item_is_head(item: dict[str, str], *, head_sha: str, head_tag: str) -> bool:
    ref = str(item.get("ref") or "").strip()
    if not ref:
        return False
    if head_tag and ref == head_tag:
        return True
    if not head_sha:
        return False
    if ref == head_sha:
        return True
    if head_sha.startswith(ref) and len(ref) >= 4:
        return True
    if len(ref) >= 7 and head_sha.startswith(ref):
        return True
    if len(head_sha) >= 7 and ref.startswith(head_sha[:12]):
        return True
    return False


def mark_history_items(
    items: list[dict[str, str]],
    *,
    head_sha: str = "",
    head_tag: str = "",
) -> list[dict[str, Any]]:
    marked: list[dict[str, Any]] = []
    for i, item in enumerate(items):
        row = dict(item)
        row["is_head"] = history_item_is_head(item, head_sha=head_sha, head_tag=head_tag)
        row["is_latest"] = i == 0
        marked.append(row)
    return marked


def git_run_sync(*args: str, timeout_s: float = 8.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=bot_repo_root(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 1, "", "timeout"
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    return int(proc.returncode or 0), out, err


def load_commit_history(*, branch: str, limit: int = 30) -> list[dict[str, str]]:
    branch_name = (branch or "").strip().removeprefix("origin/")
    if not branch_name:
        upstream = resolve_bot_upstream_ref()
        branch_name = upstream.removeprefix("origin/") if upstream else ""
    if not branch_name:
        return []
    ref = f"origin/{branch_name}"
    rc, out, _ = git_run_sync(
        "log",
        ref,
        f"-{max(1, min(limit, 100))}",
        f"--format={_GIT_LOG_COMMIT_FORMAT}",
        timeout_s=15.0,
    )
    if rc != 0:
        return []
    items: list[dict[str, str]] = []
    for line in out.splitlines():
        parsed = parse_commit_history_line(line)
        if parsed is not None:
            items.append(parsed)
    return items


def mark_commit_relations(items: list[dict[str, Any]], *, head_sha: str) -> None:
    """Annotate exact ancestry relative to the sampled local HEAD, never log order."""
    if not head_sha or not items:
        return
    tip_sha = items[0]["ref"]
    # The history endpoint already bounds visible rows. Two graph walks avoid
    # one Git process per row, and use immutable SHAs instead of moving refs.
    ancestor_rc, ancestor_out, _ = git_run_sync("rev-list", head_sha, timeout_s=8.0)
    descendant_rc, descendant_out, _ = git_run_sync(
        "rev-list",
        "--ancestry-path",
        f"{head_sha}..{tip_sha}",
        timeout_s=8.0,
    )
    ancestors = set(ancestor_out.splitlines()) if ancestor_rc == 0 else set()
    descendants = set(descendant_out.splitlines()) if descendant_rc == 0 else set()
    for item in items:
        ref = item["ref"]
        if item["is_head"]:
            item["relation"] = "current"
        elif ref in ancestors:
            item["relation"] = "ancestor"
        elif ref in descendants:
            item["relation"] = "descendant"
        else:
            item["relation"] = "unknown"


def load_release_history(*, limit: int = 30) -> list[dict[str, str]]:
    rc, out, _ = git_run_sync(
        "for-each-ref",
        "--sort=-creatordate",
        f"--format={_GIT_TAG_LIST_FORMAT}",
        "refs/tags",
        timeout_s=15.0,
    )
    if rc != 0:
        return []
    items: list[dict[str, str]] = []
    for line in out.splitlines():
        parsed = parse_release_history_line(line)
        if parsed is not None:
            items.append(parsed)
        if len(items) >= max(1, min(limit, 100)):
            break
    return items


async def build_bot_git_status_payload(
    *,
    update_track: str,
    update_branch: str,
    fetch: bool = True,
    restart_available: bool = False,
) -> dict[str, Any]:
    track = normalize_bot_update_track(update_track)
    preferred_branch = normalize_bot_git_track_branch(update_branch)
    deploy = await asyncio.to_thread(inspect_bot_deployment)
    git_available = bool(deploy.get("git_available"))
    head = await asyncio.to_thread(get_bot_head_info) if git_available else None
    branches = list_bot_track_branches()

    upstream_ref = ""
    latest_commit = ""
    commits_behind = 0

    if git_available and track == "branch":
        if fetch:
            try:
                await fetch_bot_origin_refs()
            except BotGitUpdateError as e:
                logger.warning("[WebUI] Bot git status fetch failed: [{}]", e.detail)
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "[WebUI] Bot git status fetch raised an exception: [{}]",
                    format_exception_for_log(e),
                )
        probe = await asyncio.to_thread(bot_branch_update_probe, preferred_branch=preferred_branch)
        upstream_ref = str(probe.get("upstream_ref") or "")
        latest_commit = str(probe.get("latest_commit") or "")
        commits_behind = int(probe.get("commits_behind") or 0)

    return {
        "update_track": track,
        "update_branch": preferred_branch,
        "branches": branches,
        "head": head,
        "upstream_ref": upstream_ref,
        "latest_commit": latest_commit,
        "commits_behind": commits_behind,
        **deploy,
        "restart_available": restart_available,
        "git_available": git_available,
    }


async def load_bot_git_history_payload(
    *,
    mode: str,
    branch: str = "",
    limit: int = 30,
    fetch: bool = True,
    github_token: str = "",
    repo: str = "PallasBot/Pallas-Bot",
) -> dict[str, Any]:
    history_mode = normalize_git_history_mode(mode)
    preferred_branch = normalize_bot_git_track_branch(branch) if history_mode == "commit" else ""
    deploy = await asyncio.to_thread(inspect_bot_deployment)
    git_available = bool(deploy.get("git_available"))
    head = await asyncio.to_thread(get_bot_head_info) if git_available else None
    head_sha = str((head or {}).get("sha") or "")
    head_tag = str((head or {}).get("tag") or "")

    if git_available and fetch:
        try:
            await fetch_bot_origin_refs()
        except BotGitUpdateError as e:
            logger.warning("[WebUI] Bot git history fetch failed: [{}]", e.detail)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "[WebUI] Bot git history fetch raised an exception: [{}]",
                format_exception_for_log(e),
            )

    if not git_available and history_mode == "release" and deploy.get("deployment_mode") == "docker":
        async with httpx.AsyncClient(**update_httpx_options(), follow_redirects=True, timeout=20.0) as client:
            releases = await fetch_github_releases(
                repo,
                client=client,
                limit=max(1, min(limit, 100)),
                token=github_token,
            )
        runtime_tag = str(deploy.get("runtime_version") or deploy.get("image_version") or "")
        raw_items = [
            {
                "kind": "release",
                "ref": str(release.get("tag") or ""),
                "short_ref": str(release.get("tag") or ""),
                "date": str(release.get("published_at") or ""),
                "message": str(release.get("name") or release.get("tag") or ""),
            }
            for release in releases
            if is_bot_release_style_tag(str(release.get("tag") or ""))
        ]
        return {
            "mode": history_mode,
            "branch": "",
            "items": mark_history_items(raw_items, head_tag=runtime_tag),
            "head": {"tag": runtime_tag, "sha": "", "short_sha": ""} if runtime_tag else None,
        }

    if not git_available:
        return {
            "mode": history_mode,
            "branch": preferred_branch,
            "items": [],
            "head": None,
        }

    if history_mode == "release":
        raw_items = await asyncio.to_thread(load_release_history, limit=limit)
    else:
        raw_items = await asyncio.to_thread(load_commit_history, branch=preferred_branch, limit=limit)

    items = mark_history_items(raw_items, head_sha=head_sha, head_tag=head_tag)
    if history_mode == "commit":
        await asyncio.to_thread(mark_commit_relations, items, head_sha=head_sha)
    return {
        "mode": history_mode,
        "branch": preferred_branch,
        "items": items,
        "head": head,
    }


class DirtyWorktreeError(BotGitUpdateError):
    pass


@exclusive_update(BotGitUpdateError)
async def apply_bot_git_target(
    *,
    github_token: str = "",
    repo: str = "PallasBot/Pallas-Bot",
    mode: str = "release",
    preferred_branch: str = "",
    target_ref: str = "",
    strategy: str = "safe",
    require_clean: bool = False,
    on_progress: ProgressReporter | None = None,
) -> dict[str, Any]:
    """定向更新 Bot 仓库：release tag 或 commit/分支 tip。"""
    root = bot_repo_root()
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    apply_mode = normalize_git_apply_mode(mode)
    apply_strategy = normalize_git_apply_strategy(strategy)
    ref_input = (target_ref or "").strip()
    branch_name = require_bot_git_track_branch(preferred_branch) if apply_mode == "commit" else ""

    def report(pct: int, message: str) -> None:
        if on_progress is not None:
            on_progress(pct, message)

    async def git(
        *args: str,
        cmd_timeout_s: float = 180.0,
        mirror_args: list[str] | None = None,
    ) -> tuple[int, str, str]:
        prefix = mirror_args or []
        proxy_args, command_env = update_git_options(env) if mirror_args is not None else ([], env)
        proc = await asyncio.create_subprocess_exec(
            "git",
            *proxy_args,
            *prefix,
            *args,
            cwd=str(root),
            env=command_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=cmd_timeout_s)
        except (TimeoutError, asyncio.CancelledError) as exc:
            proc.kill()
            await proc.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            msg = "git 操作超时，请检查网络或稍后在命令行重试"
            raise BotGitUpdateError(msg, status_code=504) from None
        out = out_b.decode(errors="replace") if out_b else ""
        err = err_b.decode(errors="replace").strip() if err_b else ""
        return int(proc.returncode or 0), out if "-z" in args else out.strip(), err

    async def fetch_origin() -> None:
        _, remote, _ = await git("config", "--get", "remote.origin.url")
        attempts = git_update_mirror_attempts(remote)
        for i, (mirror_id, mirror_args) in enumerate(attempts, start=1):
            logger.info(
                "[WebUI] Bot git fetch attempt [{}/{}] through mirror [{}]",
                i,
                len(attempts),
                mirror_id,
            )
            try:
                code, _, _ = await git("fetch", "origin", "--tags", cmd_timeout_s=300.0, mirror_args=mirror_args)
            except BotGitUpdateError:
                logger.warning("[WebUI] Bot git through mirror [{}] timed out", mirror_id)
                continue
            if code == 0:
                return
            logger.warning("[WebUI] Bot git through mirror [{}] failed (exit {})", mirror_id, code)
        raise BotGitUpdateError("git fetch 失败，请检查网络与镜像设置。", status_code=502)

    async def resolve_commitish(ref: str) -> str:
        candidate = (ref or "").strip()
        if not candidate:
            raise BotGitUpdateError("未指定目标 ref", status_code=400)
        for probe in (candidate, f"{candidate}^{{commit}}", f"refs/tags/{candidate}"):
            rc, out, _ = await git("rev-parse", "-q", "--verify", probe)
            if rc == 0 and out:
                return out.strip()
        raise BotGitUpdateError(f"无法解析目标 ref：{candidate}", status_code=400)

    report(4, "检查 git 工作副本…")
    rc, out, _ = await git("rev-parse", "--is-inside-work-tree")
    if rc != 0 or out != "true":
        raise BotGitUpdateError(
            "当前运行目录不是 git 工作副本（例如 Docker 仅含镜像内文件）。请使用 docker compose pull "
            "或按文档手动部署更新。",
            status_code=400,
        )

    report(18, "git fetch origin…")
    try:
        require_space(root)
    except ValueError as exc:
        raise BotGitUpdateError(str(exc), status_code=507) from exc
    await fetch_origin()

    release_tag = ""
    if apply_mode == "release":
        if ref_input:
            if not is_bot_release_style_tag(ref_input):
                raise BotGitUpdateError(f"目标标签 {ref_input} 不是 release 风格（vX.Y.Z）", status_code=400)
            release_tag = ref_input
        else:
            report(24, "获取最新发布信息…")
            try:
                latest = await fetch_latest_bot_release(repo, token=github_token)
            except Exception as e:  # noqa: BLE001
                raise BotGitUpdateError(
                    f"无法从 GitHub 获取最新发布信息：{format_github_source_error(e)}",
                    status_code=502,
                ) from e
            release_tag = str(latest.get("tag", "") or "").strip()
            if not release_tag:
                raise BotGitUpdateError("GitHub 未返回可用的发布标签。", status_code=502)

    if apply_mode == "commit":
        upstream = resolve_bot_upstream_ref(preferred_branch=branch_name)
        if upstream:
            branch_name = upstream.removeprefix("origin/")
        if ref_input:
            target_sha = await resolve_commitish(ref_input)
        elif upstream:
            rc_up, remote_sha, _ = await git("rev-parse", upstream)
            if rc_up != 0 or not remote_sha:
                raise BotGitUpdateError(f"无法解析 {upstream}", status_code=400)
            target_sha = remote_sha.strip()
        else:
            raise BotGitUpdateError(
                "无法解析跟踪分支。请指定 branch 或配置 pallas_bot_update_branch。",
                status_code=400,
            )
    else:
        if not is_bot_release_style_tag(release_tag) or (await git("check-ref-format", f"refs/tags/{release_tag}"))[0]:
            raise BotGitUpdateError("无效的正式版标签")
        rc, target_sha, _ = await git("rev-parse", "-q", "--verify", f"refs/tags/{release_tag}^{{commit}}")
        if rc or not target_sha:
            raise BotGitUpdateError(f"fetch 后仍无法解析标签 {release_tag}")

    from pallas.console.cli.source_update import enrolled, prepare_update

    if enrolled(root):
        if apply_strategy != "safe":
            raise BotGitUpdateError("受管源码更新仅支持安全策略。", status_code=409)
        if apply_mode == "commit":
            upstream_ref = f"origin/{branch_name}"
            if (await git("merge-base", "--is-ancestor", target_sha, upstream_ref))[0]:
                raise BotGitUpdateError("无法确认目标提交属于跟踪分支", status_code=409)
        report(34, "隔离环境准备依赖并校验原有插件，当前 Bot 继续运行…")
        prepared = await prepare_update(root, target_sha)
        if release_tag:
            prepared["tag"] = release_tag
        report(94, "候选环境已验证，等待受管重启…")
        return prepared

    report(30, "检查目标版本依赖和磁盘空间…")
    try:
        preflight = await asyncio.to_thread(check_git_target, root, target_sha)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        raise BotGitUpdateError(f"更新预检失败：{exc}", status_code=409) from exc
    if preflight.dependency_changed:
        report(33, "依赖声明或锁文件有变化，已检查当前环境…")
    dependency_notice = source_dependency_notice(preflight.source_dependencies)
    rc, original_sha, _ = await git("rev-parse", "--verify", "HEAD")
    if rc or not original_sha:
        raise BotGitUpdateError("无法确认更新前的提交")
    recovery_ref = f"refs/pallas/updates/{uuid.uuid4().hex}"
    if original_sha != target_sha and (await git("update-ref", recovery_ref, original_sha))[0]:
        raise BotGitUpdateError("无法建立 Git 恢复点，已停止更新")
    recovery: dict[str, Any] = {
        "target_commit": target_sha,
        "previous_commit": original_sha,
        "source_dependencies": preflight.source_dependencies,
    }
    if original_sha != target_sha:
        recovery["recovery_ref"] = recovery_ref
        logger.info("Bot 更新前的提交 [{}] 已保留在 [{}]", original_sha, recovery_ref)

    async def verify_runtime() -> None:
        report(89, "验证启动入口和关键模块…")
        try:
            await asyncio.to_thread(check_runtime, root)
        except (ValueError, KeyError) as exc:
            ref = recovery.get("recovery_ref", original_sha)
            raise BotGitUpdateError(
                f"{exc}。已停止重启，请先保存本地改动，检查 git status，原版本可用 git switch --detach {ref} 恢复。",
                status_code=409,
            ) from exc

    if apply_strategy == "force":
        hard_ref = target_sha
        report(60, f"强制重置至 {hard_ref[:12]}…")
        rc_reset, _, err_reset = await git("reset", "--hard", hard_ref)
        if rc_reset != 0:
            raise BotGitUpdateError(
                f"git reset --hard 失败：{err_reset or '(无 stderr)'}",
                status_code=400,
            )
        if (await git("rev-parse", "HEAD"))[1] != hard_ref:
            raise BotGitUpdateError("强制重置后提交与目标不一致")
        await verify_runtime()
        logger.info("[WebUI] Bot 已 force reset 至 {}", hard_ref[:12])
        report(92, "整理版本信息…")
        after = await asyncio.to_thread(get_bot_current_version)
        display = str(release_tag or after.get("tag") or after.get("commit") or hard_ref[:12]).strip()
        report(98, f"仓库已更新至 {display}")
        return {
            **recovery,
            "tag": display,
            "message": f"仓库已强制重置至 {display}。请重启 Bot 进程后加载新代码。{dependency_notice}",
        }

    if apply_mode == "commit":
        if not branch_name:
            raise BotGitUpdateError("commit 模式需要可解析的分支名", status_code=400)
        upstream_ref = f"origin/{branch_name}"
        rc_verify, _, _ = await git("rev-parse", "-q", "--verify", upstream_ref)
        if rc_verify != 0:
            raise BotGitUpdateError(f"远端不存在分支 {upstream_ref}", status_code=400)

        if ref_input:
            rc_target, _, _ = await git("merge-base", "--is-ancestor", target_sha, upstream_ref)
            if rc_target != 0:
                raise BotGitUpdateError(f"无法确认目标提交属于 {upstream_ref}，请重新检查历史。", status_code=400)

    rc_dirty, porcelain, _ = await git("status", "--porcelain")
    if rc_dirty != 0:
        raise BotGitUpdateError("无法确认工作区状态，请重新检查后再操作。", status_code=400)
    dirty = bool(porcelain.strip())
    if dirty and require_clean:
        raise DirtyWorktreeError("本地有未提交修改，已取消更新。", status_code=409)
    if (await git("ls-files", "--unmerged"))[1]:
        raise BotGitUpdateError("工作区存在未解决的冲突，请先检查 git status，解决前请勿重启。", status_code=409)
    current = await asyncio.to_thread(get_bot_current_version)
    current_commit_full = original_sha
    if (ref_input or release_tag) and current_commit_full == target_sha:
        await verify_runtime()
        display = str(release_tag or current.get("tag") or current.get("commit") or target_sha[:12]).strip()
        report(100, f"已处于目标提交 {display}")
        return {
            **recovery,
            "tag": display,
            "message": f"已处于目标提交 {display}，无需更新代码。{dependency_notice}",
        }

    rc_br, cur_branch, _ = await git("rev-parse", "--abbrev-ref", "HEAD")
    if rc_br != 0 or not current_commit_full:
        raise BotGitUpdateError("无法确认当前提交，请重新检查后再操作。", status_code=400)
    if cur_branch == "HEAD" and current_commit_full != target_sha:
        rc_refs, refs, _ = await git(
            "for-each-ref",
            "--format=%(refname)",
            "--contains",
            current_commit_full,
            "refs/heads",
            "refs/remotes",
            "refs/tags",
        )
        if rc_refs != 0 or not refs:
            raise BotGitUpdateError("当前独立提交尚未归属任何分支，请先在命令行保留该提交后再切换。", status_code=409)
    stash_sha = ""
    if dirty:
        report(36, "暂存本地改动…")
        marker = f"pallas-webui: {recovery_ref}"
        try:
            rc, _, _ = await git("stash", "push", "-u", "-m", marker)
        except (BotGitUpdateError, OSError):
            rc = 1
        try:
            listed, entries, _ = await git("stash", "list", "--format=%H %gs")
        except (BotGitUpdateError, OSError):
            listed, entries = 1, ""
        matches = [line.split(" ", 1)[0] for line in entries.splitlines() if line.endswith(marker)]
        if not listed and len(matches) == 1:
            stash_sha = public_git_recovery_fields({"stash_sha": matches[0]}).get("stash_sha", "")
        if rc or not stash_sha:
            raise BotGitUpdateError(
                "自动暂存本地改动失败，请检查 git status 和 git stash list。",
                status_code=409,
                error_code="git_stash_push_failed",
                recovery_ref=recovery.get("recovery_ref", ""),
                stash_sha=stash_sha,
            )

    stash_retained = False

    async def restore_changes() -> None:
        nonlocal stash_retained
        if not stash_sha:
            return
        report(78, "恢复本地改动…")
        try:
            rc, _, _ = await git("stash", "apply", stash_sha)
        except (BotGitUpdateError, OSError):
            rc = 1
        try:
            check, conflicts, _ = await git("diff", "--name-only", "--diff-filter=U", "-z")
        except (BotGitUpdateError, OSError):
            check, conflicts = 1, ""
        if rc or check or conflicts:
            raise BotGitUpdateError(
                f"恢复本地改动存在冲突，已保留 stash {stash_sha}。请检查 git status，解决冲突前请勿重启。"
                if conflicts
                else f"恢复本地改动失败，已保留 stash {stash_sha}。请检查 git status，确认前请勿重启。",
                status_code=409,
                error_code="git_stash_conflict" if conflicts else "git_stash_restore_failed",
                recovery_ref=recovery.get("recovery_ref", ""),
                stash_sha=stash_sha,
                conflict_files=tuple(conflicts.rstrip("\0").split("\0")) if conflicts else (),
            )
        rc, top, _ = await git("stash", "list", "-1", "--format=%H %gs")
        if not rc and top.startswith(stash_sha + " ") and top.endswith(marker):
            rc, _, _ = await git("stash", "drop", "stash@{0}")
            if not rc:
                return
        stash_retained = True
        logger.warning("已恢复本地改动，无法安全清理暂存，保留 stash [{}]", stash_sha)

    async def switch_target() -> bool:
        if release_tag:
            report(55, f"切换到标签 {release_tag}…")
            rc, _, err = await git("checkout", "--detach", target_sha)
            if rc:
                raise BotGitUpdateError(f"切换到标签 {release_tag} 失败：{err}")
            return True
        # Never reset an existing branch just to inspect an older/diverged
        # commit. Exact selections use fast-forward or detached HEAD, and
        # returning to the selected branch restores it only when safe.
        rc_ancestor, _, _ = await git("merge-base", "--is-ancestor", current_commit_full, target_sha)
        can_fast_forward = rc_br == 0 and cur_branch == branch_name and rc_ancestor == 0
        using_detached = False
        if not ref_input and not can_fast_forward:
            rc_local, local_sha, _ = await git("rev-parse", "-q", "--verify", f"refs/heads/{branch_name}")
            if rc_local != 0:
                report(45, f"建立跟踪分支 {branch_name}…")
                rc_co, _, err_co = await git("checkout", "-b", branch_name, "--track", upstream_ref)
                if rc_co != 0:
                    raise BotGitUpdateError(f"建立分支 {branch_name} 失败：{err_co or '(无 stderr)'}")
                can_fast_forward = True
            else:
                rc_branch_ancestor, _, _ = await git("merge-base", "--is-ancestor", local_sha, target_sha)
                if rc_branch_ancestor == 0:
                    report(45, f"切换到分支 {branch_name}…")
                    rc_co, _, err_co = await git("checkout", branch_name)
                    if rc_co != 0:
                        raise BotGitUpdateError(f"切换到分支 {branch_name} 失败：{err_co or '(无 stderr)'}")
                    can_fast_forward = True

        if can_fast_forward:
            report(58, f"快进合并至 {target_sha[:12]}…")
            rc_m, _, err_m = await git("merge", "--ff-only", target_sha)
            if rc_m != 0:
                raise BotGitUpdateError(f"git merge --ff-only {target_sha[:12]} 失败：{err_m or '(无 stderr)'}")
        else:
            report(58, f"切换到独立提交 {target_sha[:12]}…")
            rc_co, _, err_co = await git("checkout", "--detach", target_sha)
            if rc_co != 0:
                raise BotGitUpdateError(f"切换到提交 {target_sha[:12]} 失败：{err_co or '(无 stderr)'}")
            using_detached = True

        return using_detached

    try:
        using_detached = await switch_target()
        rc_head, applied_sha, _ = await git("rev-parse", "HEAD")
        if rc_head != 0 or applied_sha != target_sha:
            raise BotGitUpdateError(f"当前提交与目标 {target_sha[:12]} 不一致，未完成定向更新。")
    except BotGitUpdateError as exc:
        _, head, _ = await git("rev-parse", "HEAD")
        _, branch, _ = await git("rev-parse", "--abbrev-ref", "HEAD")
        if (head, branch) != (current_commit_full, cur_branch):
            original = ["--detach", current_commit_full] if cur_branch == "HEAD" else [cur_branch]
            rc, _, _ = await git("checkout", *original)
            if rc or (await git("rev-parse", "HEAD"))[1] != current_commit_full:
                if stash_sha:
                    raise BotGitUpdateError(
                        f"切换目标失败且无法回到原提交，已保留 stash {stash_sha}。请检查 git status，确认前请勿重启。",
                        status_code=409,
                        error_code="git_stash_restore_failed",
                        recovery_ref=recovery.get("recovery_ref", ""),
                        stash_sha=stash_sha,
                    ) from exc
                raise BotGitUpdateError(
                    f"{exc.detail} 无法回到原提交 {current_commit_full}。", status_code=409
                ) from exc
        await restore_changes()
        raise

    await restore_changes()
    await verify_runtime()
    stash_note = " 已自动恢复先前暂存的本地改动。" if stash_sha else ""
    if stash_retained:
        stash_note += f" 已保留 stash {stash_sha}，请手动核对。"
    report(92, "整理版本信息…")
    after = await asyncio.to_thread(get_bot_current_version)
    display = str(release_tag or after.get("tag") or after.get("commit") or branch_name).strip()
    report(98, f"仓库已更新至 {display}")
    return {
        **recovery,
        "tag": display,
        "message": (
            f"仓库已切换至独立提交 {target_sha[:12]}（{display}），原有分支保持不变。"
            f"请重启 Bot 进程后加载新代码。{stash_note}"
            if using_detached
            else f"仓库已更新至 {upstream_ref}（{display}）。请重启 Bot 进程后加载新代码。{stash_note}"
        )
        + dependency_notice,
    }
