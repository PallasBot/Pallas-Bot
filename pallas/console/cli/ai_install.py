"""Pallas-Bot-AI 源码安装：状态探测、受控 clone、bootstrap。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

from pallas.console.cli.ai_ops import (
    ai_runtime_process_env,
    default_bot_callback_host,
    default_bot_callback_port,
    has_ai_bootstrap_entry,
    managed_ai_root,
    resolve_ai_repo_root,
    selected_ai_root,
    sibling_ai_root,
    supports_managed_bootstrap_config,
    supports_python_bootstrap,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pallas.console.cli.media_redis_runtime import MediaRedisConnection

_AI_BOOTSTRAP = "scripts/ai_bootstrap.sh"
AI_REPO_GIT_URL = "https://github.com/PallasBot/Pallas-Bot-AI.git"
AI_REPO_DIR_NAME = "Pallas-Bot-AI"


def default_ai_clone_target() -> Path:
    """默认克隆目标：PALLAS_AI_ROOT 或 data/runtimes/pallas-bot-ai。"""
    return selected_ai_root() or managed_ai_root()


def docker_compose_hint() -> str:
    return (
        "当前 Bot 在 Docker 内，无法在此页安装或启停媒体服务。\n"
        "请在宿主机用 compose 管理 AI，控制台只填连接地址并测通。\n"
        "全栈示例见文档站 Docker 部署「全栈」：\n"
        "  https://PallasBot.github.io/Pallas-Bot-Docs/deploy/docker\n"
        "或在 Pallas-Bot-AI 仓使用其 LLM compose。\n"
        "全栈编排通常已注入 AI_SERVER_HOST=pallasbot-ai。"
    )


def forbid_ai_clone(*, runtime: dict[str, Any] | None = None, read_only: bool = False) -> bool:
    """Docker / 非本机 AI_SERVER 时禁止在 Bot 进程内 clone。"""
    from pallas.console.cli.ai_supervisor import is_loopback_host, resolve_configured_ai_endpoint, running_in_docker

    if running_in_docker():
        return True
    host, _port = resolve_configured_ai_endpoint(read_only=True) if read_only else resolve_configured_ai_endpoint()
    if not is_loopback_host(host):
        return True
    if runtime and runtime.get("layout") in {"docker", "remote"} and runtime.get("running"):
        return True
    return False


def ai_install_status() -> dict[str, Any]:
    from pallas.console.cli.ai_management import management_options
    from pallas.console.cli.ai_supervisor import (
        ai_root_layout,
        ai_runtime_status,
        is_managed_ai_root,
        resolve_configured_ai_endpoint,
        running_in_docker,
    )

    target = default_ai_clone_target()
    resolved = resolve_ai_repo_root()
    git_ok = shutil.which("git") is not None
    bootstrap = (
        resolved / "app/bootstrap.py"
        if resolved and supports_python_bootstrap(resolved)
        else (resolved / _AI_BOOTSTRAP if resolved else target / _AI_BOOTSTRAP)
    )
    runtime = ai_runtime_status(ai_root=resolved)
    layout = str(runtime.get("layout") or (ai_root_layout(resolved) if resolved else "missing"))
    if resolved is None and layout == "missing":
        # remote probe may have set docker/remote already
        layout = str(runtime.get("layout") or "missing")
    host, port = resolve_configured_ai_endpoint()
    forbid_clone = forbid_ai_clone(runtime=runtime)
    can_clone = git_ok and resolved is None and not target.exists() and not forbid_clone
    can_bootstrap = resolved is not None and has_ai_bootstrap_entry(resolved)
    can_update = (
        git_ok
        and resolved is not None
        and is_managed_ai_root(resolved)
        and (resolved / ".git").exists()
        and has_ai_bootstrap_entry(resolved)
        and not forbid_clone
    )
    has_update: bool | None = None
    installed_ref: str | None = None
    latest_ref: str | None = None
    update_check_error: str | None = None
    if resolved and git_ok and (resolved / ".git").exists() and not forbid_clone:
        probe = probe_ai_repo_update(resolved) if can_update else read_ai_refs(resolved)
        has_update = probe.get("has_update")
        installed_ref = probe.get("installed_ref")
        latest_ref = probe.get("latest_ref")
        err = probe.get("error")
        update_check_error = str(err).strip() if err else None
    detected = (
        resolved is not None
        or bool(runtime.get("running"))
        or (runtime.get("layout") in {"docker", "remote"} and bool((runtime.get("health") or {}).get("ok")))
    )
    return {
        "detected": detected,
        "ai_root": str(resolved) if resolved else None,
        "clone_target": str(target),
        "management_options": [] if forbid_clone else management_options(),
        "can_select_root": not forbid_clone and not os.environ.get("PALLAS_AI_ROOT", "").strip(),
        "managed_root": str(managed_ai_root()),
        "sibling_root": str(sibling_ai_root()),
        "layout": layout,
        "deployment": "source" if resolved is not None else ("docker" if running_in_docker() else layout),
        "is_managed": is_managed_ai_root(resolved),
        "bootstrap_script": str(bootstrap),
        "bootstrap_ready": has_ai_bootstrap_entry(resolved or target),
        "git_available": git_ok,
        "can_clone": can_clone,
        "can_bootstrap": can_bootstrap,
        "can_update": can_update,
        "has_update": has_update,
        "installed_ref": installed_ref,
        "latest_ref": latest_ref,
        "update_check_error": update_check_error,
        "in_docker": running_in_docker(),
        "endpoint": {"host": host, "port": port},
        "docker_hint": docker_compose_hint(),
        "git_url": AI_REPO_GIT_URL,
        "runtime": runtime,
    }


def clone_ai_repo(*, target: Path | None = None, git_url: str = AI_REPO_GIT_URL) -> Path:
    """Clone 到受控默认路径；已存在则报错。"""
    from pallas.console.cli.ai_supervisor import mark_ai_root_managed

    dest = (target or default_ai_clone_target()).resolve()
    allowed = default_ai_clone_target().resolve()
    if dest != allowed:
        raise ValueError(f"仅允许克隆到受控路径: {allowed}")
    if dest.exists():
        raise FileExistsError(f"目标已存在: {dest}")
    if not shutil.which("git"):
        raise RuntimeError("未找到 git，无法克隆")
    parent = dest.parent
    parent.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(
        ["git", "clone", "--depth", "1", git_url, str(dest)],
        cwd=parent,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode != 0:
        err = (completed.stderr or completed.stdout or "").strip() or f"exit {completed.returncode}"
        raise RuntimeError(f"git clone 失败: {err}")
    if not has_ai_bootstrap_entry(dest):
        raise RuntimeError(f"克隆完成但缺少 {_AI_BOOTSTRAP}")
    mark_ai_root_managed(dest)
    return dest


def _git_run(
    ai_root: Path,
    *args: str,
    timeout_sec: float | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=ai_root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
    )


_UPDATE_FETCH_TIMEOUT_SEC = 15.0


def read_ai_refs(root: Path) -> dict[str, Any]:
    """独立仓库只读查询跟踪分支，不改变本地引用。"""
    result: dict[str, Any] = {}
    try:
        head = _git_run(root, "rev-parse", "HEAD", timeout_sec=5)
        if head.returncode:
            return {"error": "无法读取当前提交"}
        sha = head.stdout.strip()
        result["installed_ref"] = sha[:12]
        branch = _git_run(root, "branch", "--show-current", timeout_sec=5).stdout.strip()
        if not branch:
            return {**result, "error": "当前未检出分支"}
        upstream = _git_run(
            root,
            "for-each-ref",
            "--format=%(upstream:remotename) %(upstream:remoteref)",
            f"refs/heads/{branch}",
            timeout_sec=5,
        ).stdout.split()
        if len(upstream) != 2:
            return {**result, "error": "当前分支未设置上游"}
        remote = _git_run(root, "ls-remote", "--exit-code", "--", *upstream, timeout_sec=_UPDATE_FETCH_TIMEOUT_SEC)
        if remote.returncode or not remote.stdout.strip():
            return {**result, "error": "无法读取上游提交"}
        latest = remote.stdout.split()[0]
        result.update(latest_ref=latest[:12], has_update=None)
        if sha == latest:
            return {**result, "has_update": False}
        for ancestor, descendant, update in ((latest, sha, False), (sha, latest, True)):
            check = _git_run(
                root, "--no-lazy-fetch", "merge-base", "--is-ancestor", ancestor, descendant, timeout_sec=5
            )
            if check.returncode == 0:
                return {**result, "has_update": update}
            if check.returncode != 1:
                return {**result, "error": "本地无法确认上游提交的祖先关系"}
        return {**result, "error": "本地与上游分支已分叉"}
    except subprocess.TimeoutExpired:
        return {**result, "error": "读取版本超时"}


def probe_ai_repo_update(
    ai_root: Path,
    *,
    fetch_timeout_sec: float = _UPDATE_FETCH_TIMEOUT_SEC,
) -> dict[str, Any]:
    """``git fetch`` 后对比 HEAD 与上游；失败时 ``has_update`` 为 ``None``。"""
    result: dict[str, Any] = {
        "has_update": None,
        "installed_ref": None,
        "latest_ref": None,
        "upstream": None,
        "error": None,
    }
    if not (ai_root / ".git").exists():
        result["error"] = "不是 git 仓库"
        return result
    if not shutil.which("git"):
        result["error"] = "未找到 git"
        return result

    try:
        head = _git_run(ai_root, "rev-parse", "HEAD")
    except subprocess.TimeoutExpired:
        result["error"] = "读取 HEAD 超时"
        return result
    if head.returncode != 0:
        result["error"] = (head.stderr or head.stdout or "").strip() or "无法读取 HEAD"
        return result
    local_sha = (head.stdout or "").strip()
    if not local_sha:
        result["error"] = "HEAD 为空"
        return result
    result["installed_ref"] = local_sha[:12]

    try:
        fetch = _git_run(ai_root, "fetch", "--prune", "origin", timeout_sec=fetch_timeout_sec)
    except subprocess.TimeoutExpired:
        result["error"] = f"git fetch 超时（>{fetch_timeout_sec:.0f}s）"
        return result
    if fetch.returncode != 0:
        result["error"] = (fetch.stderr or fetch.stdout or "").strip() or f"git fetch exit {fetch.returncode}"
        return result

    upstream_ref: str | None = None
    try:
        upstream = _git_run(ai_root, "rev-parse", "--abbrev-ref", "@{u}")
    except subprocess.TimeoutExpired:
        result["error"] = "解析上游超时"
        return result
    if upstream.returncode == 0 and (upstream.stdout or "").strip():
        upstream_ref = (upstream.stdout or "").strip()
    else:
        for candidate in ("origin/main", "origin/master"):
            try:
                check = _git_run(ai_root, "rev-parse", "--verify", candidate)
            except subprocess.TimeoutExpired:
                result["error"] = "解析远端分支超时"
                return result
            if check.returncode == 0 and (check.stdout or "").strip():
                upstream_ref = candidate
                break
    if not upstream_ref:
        result["error"] = "无可用上游（@{u} / origin/main / origin/master）"
        return result
    result["upstream"] = upstream_ref

    try:
        remote = _git_run(ai_root, "rev-parse", upstream_ref)
    except subprocess.TimeoutExpired:
        result["error"] = "读取远端提交超时"
        return result
    if remote.returncode != 0:
        result["error"] = (remote.stderr or remote.stdout or "").strip() or f"无法读取 {upstream_ref}"
        return result
    remote_sha = (remote.stdout or "").strip()
    if not remote_sha:
        result["error"] = f"{upstream_ref} 为空"
        return result
    result["latest_ref"] = remote_sha[:12]
    result["has_update"] = local_sha != remote_sha
    return result


def _parse_submodule_urls(gitmodules: Path) -> dict[str, str]:
    """从 .gitmodules 文件解析 submodule 名 → url（用户可能改成镜像源）。"""
    urls: dict[str, str] = {}
    cp = subprocess.run(
        ["git", "config", "-f", str(gitmodules), "--get-regexp", r"^submodule\..*\.url$"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if cp.returncode != 0:
        return urls
    for line in (cp.stdout or "").splitlines():
        key, _, value = line.partition(" ")
        parts = key.split(".")
        if len(parts) == 3 and parts[0] == "submodule" and parts[2] == "url" and value:
            urls[parts[1]] = value.strip()
    return urls


def _restore_submodule_urls(ai_root: Path, urls: dict[str, str]) -> list[str]:
    """把用户自定义的子模块 URL（镜像源）写回 .git/config，保持 .gitmodules 干净。

    返回无法还原的 submodule 名（上游已移除或写入失败）。
    """
    missing: list[str] = []
    for name, url in urls.items():
        current = _git_run(ai_root, "config", "-f", ".gitmodules", f"submodule.{name}.url")
        if current.returncode != 0:
            missing.append(name)
            continue
        if (current.stdout or "").strip() == url:
            continue
        set_cp = _git_run(ai_root, "config", f"submodule.{name}.url", url)
        if set_cp.returncode != 0:
            missing.append(name)
    return missing


def update_ai_repo(*, ai_root: Path | None = None, expected_ref: str | None = None) -> dict[str, Any]:
    """托管目录 ``git pull --ff-only``（含 submodule）；非托管 / Docker 远端禁止。"""
    from pallas.console.cli.ai_supervisor import is_managed_ai_root, mark_ai_root_managed

    root = ai_root or resolve_ai_repo_root()
    if root is None:
        raise FileNotFoundError("未找到 AI Runtime 目录")
    root = root.resolve()
    if forbid_ai_clone():
        raise RuntimeError("当前环境禁止在进程内更新 AI Runtime（Docker / 远端请在宿主机更新）")
    if not is_managed_ai_root(root):
        raise PermissionError("仅允许更新托管的 AI Runtime，请先在媒体服务页面确认托管")
    if not (root / ".git").exists():
        raise RuntimeError(f"不是 git 仓库，无法更新: {root}")
    if not has_ai_bootstrap_entry(root):
        raise RuntimeError(f"缺少 {_AI_BOOTSTRAP}")
    if not shutil.which("git"):
        raise RuntimeError("未找到 git，无法更新")

    pinned_fetch = None
    if expected_ref is not None:
        if not re.fullmatch(r"[a-f0-9]{40}", expected_ref):
            raise ValueError("确认的目标版本无效")
        pinned_fetch = _git_run(root, "fetch", "--prune", "origin")
        if pinned_fetch.returncode != 0:
            raise RuntimeError("无法获取已确认更新版本")
        upstream = _git_run(root, "rev-parse", "--abbrev-ref", "@{u}")
        if upstream.returncode != 0 or not (upstream.stdout or "").strip():
            raise RuntimeError("无法核对已确认更新分支")
        verified = _git_run(root, "rev-parse", (upstream.stdout or "").strip())
        if verified.returncode != 0 or (verified.stdout or "").strip() != expected_ref:
            raise RuntimeError("目标版本已变化，请重新预览")

    # 托管目录更新前先复位工作区 .gitmodules（常见是用户改成镜像 URL，或上次更新遗留的
    # 冲突标记），备份其 URL 覆盖，更新后定向写回 .git/config，避免 stash 在 .gitmodules 上冲突。
    gm_user_urls: dict[str, str] = {}
    gm_backup: Path | None = None
    gm_file = root / ".gitmodules"
    if gm_file.exists():
        dirty = _git_run(root, "status", "--porcelain", "--untracked-files=no", "--", ".gitmodules")
        if dirty.returncode == 0 and (dirty.stdout or "").strip():
            if gm_file.is_file():
                gm_backup = gm_file.with_name(f"{gm_file.name}.pallas.bak.{int(time.time())}")
                shutil.copy2(gm_file, gm_backup)
                gm_user_urls = _parse_submodule_urls(gm_backup)
            reset = _git_run(root, "checkout", "HEAD", "--", ".gitmodules")
            if reset.returncode != 0:
                raise RuntimeError(
                    f"无法复位 .gitmodules（备份于 {gm_backup.name if gm_backup else '无'}）: "
                    f"{(reset.stderr or reset.stdout or '').strip()}"
                )

    before = _git_run(root, "rev-parse", "HEAD")
    if before.returncode != 0:
        raise RuntimeError(f"无法读取当前提交: {(before.stderr or before.stdout or '').strip()}")
    before_sha = (before.stdout or "").strip()

    fetch = pinned_fetch if pinned_fetch is not None else _git_run(root, "fetch", "--prune", "origin")
    if fetch.returncode != 0:
        err = (fetch.stderr or fetch.stdout or "").strip() or f"exit {fetch.returncode}"
        raise RuntimeError(f"git fetch 失败: {err}")

    upstream = _git_run(root, "rev-parse", "--abbrev-ref", "@{u}")
    if expected_ref is not None:
        pull = _git_run(root, "merge", "--ff-only", "--autostash", expected_ref)
        pull_desc = expected_ref
    elif upstream.returncode == 0 and (upstream.stdout or "").strip():
        pull = _git_run(root, "pull", "--ff-only", "--autostash")
        pull_desc = (upstream.stdout or "").strip()
    else:
        pull = _git_run(root, "pull", "--ff-only", "--autostash", "origin", "main")
        pull_desc = "origin/main"
        if pull.returncode != 0:
            pull = _git_run(root, "pull", "--ff-only", "--autostash", "origin", "master")
            pull_desc = "origin/master"

    if pull.returncode != 0:
        err = (pull.stderr or pull.stdout or "").strip() or f"exit {pull.returncode}"
        raise RuntimeError(f"git pull --ff-only 失败（{pull_desc}）: {err}")

    after = _git_run(root, "rev-parse", "HEAD")
    after_sha = (after.stdout or "").strip() if after.returncode == 0 else ""

    sub = _git_run(root, "submodule", "update", "--init", "--recursive")
    mark_ai_root_managed(root)

    gm_notes: list[str] = []
    if gm_backup is not None and gm_user_urls:
        lost = _restore_submodule_urls(root, gm_user_urls)
        if lost:
            gm_notes.append(f"{len(lost)} 个子模块自定义 URL 未能还原（上游已移除）: {', '.join(sorted(lost))}")
        else:
            gm_notes.append("已保留用户自定义的子模块 URL（镜像源）到本地 git 配置")
    if gm_backup is not None and gm_backup.is_file():
        try:
            gm_backup.unlink()
        except OSError:
            pass

    chunks = [
        fetch.stdout or "",
        fetch.stderr or "",
        pull.stdout or "",
        pull.stderr or "",
        sub.stdout or "",
        sub.stderr or "",
    ]
    result: dict[str, Any] = {
        "ai_root": str(root),
        "before": before_sha,
        "after": after_sha,
        "changed": bool(before_sha and after_sha and before_sha != after_sha),
        "upstream": pull_desc,
        "output_tail": "".join(chunks)[-4000:],
        "submodule_ok": sub.returncode == 0,
    }
    if gm_notes:
        result["gitmodules_notes"] = gm_notes
    if sub.returncode != 0:
        result["submodule_error"] = (sub.stderr or sub.stdout or "").strip() or f"exit {sub.returncode}"
    return result


def run_ai_bootstrap_captured(
    *,
    ai_root: Path,
    check_only: bool = False,
    no_start: bool = False,
    with_media: bool = True,
    remote_only: bool = False,
    use_gpu: bool = False,
    bot_host: str | None = None,
    bot_port: int | None = None,
    on_output_line: Callable[[str], None] | None = None,
    on_process_started: Callable[[int], None] | None = None,
    managed_config_prepared: bool = False,
    redis_connection: MediaRedisConnection | None = None,
) -> tuple[int, str]:
    """运行 bootstrap，返回 (exit_code, combined_output)。默认媒体栈。

    ``on_output_line`` 按行回调 stdout/stderr 合并流（不含命令头）。
    """
    del with_media, remote_only
    from pallas.console.cli.ai_supervisor import is_managed_ai_root, mark_ai_root_managed
    from pallas.console.cli.process_util import bash_missing_message, bash_script_cmd

    script = ai_root / _AI_BOOTSTRAP
    python_bootstrap = supports_python_bootstrap(ai_root)
    if not python_bootstrap and not has_ai_bootstrap_entry(ai_root):
        return 1, f"未找到 {script}"

    if python_bootstrap:
        cmd = [sys.executable, "-m", "app.bootstrap"]
        source_for_safety = ai_root / "app/bootstrap_runtime.py"
    else:
        cmd = bash_script_cmd(script)
        if cmd is None:
            return 1, bash_missing_message(purpose="AI Runtime bootstrap")
        source_for_safety = script

    if not check_only:
        try:
            if "PALLAS_SKIP_REDIS" not in source_for_safety.read_text(encoding="utf-8"):
                return 1, "媒体源码不支持禁止宿主 Redis 自动启动；请更新源码或手工安装"
        except (OSError, UnicodeError):
            return 1, "无法核对媒体安装脚本"
    if managed_config_prepared:
        if not supports_managed_bootstrap_config(ai_root):
            return 1, "当前媒体源码不支持受控配置安装"
        from dotenv import dotenv_values

        try:
            prepared = dotenv_values(ai_root / ".env", interpolate=False)
            prepared_host = prepared.get("CALLBACK_HOST")
            prepared_port = int(prepared.get("CALLBACK_PORT") or 0)
        except (OSError, ValueError):
            return 1, "无法核验已准备的回调连接"
        if (
            not prepared_host
            or (bot_host is not None and bot_host != prepared_host)
            or prepared_port != (bot_port if bot_port is not None else default_bot_callback_port())
        ):
            return 1, "已准备的回调连接与安装计划不一致"
        bot_host = prepared_host
        cmd.append("--managed-config-prepared")
    if check_only:
        cmd.append("--check-only")
    if no_start:
        cmd.append("--no-start")
    cmd.extend(["--bot-host", bot_host or default_bot_callback_host()])
    cmd.extend(["--bot-port", str(bot_port if bot_port is not None else default_bot_callback_port())])

    from pallas.console.cli.media_redis_install import ai_redis_environment

    env = ai_redis_environment(ai_runtime_process_env(), redis_connection)
    if use_gpu:
        env["PALLAS_GPU"] = "1"

    # 中文 Windows 默认 GBK；bootstrap/uv 多为 UTF-8，勿用 locale 解码。
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")

    header = f"执行: {' '.join(cmd)}\nAI 仓: {ai_root}\n"
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=ai_root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as err:
        return 1, f"无法执行 bootstrap: {err}"

    try:
        if on_process_started is not None:
            on_process_started(proc.pid)
        assert proc.stdout is not None
        for _raw in proc.stdout:
            if on_output_line is not None:
                on_output_line("安装依赖与运行时")
        code = int(proc.wait())
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except OSError:
            pass
        return 1, header + "\nbootstrap 读取失败"

    if code == 0 and is_managed_ai_root(ai_root):
        mark_ai_root_managed(ai_root)
    return code, header + f"bootstrap 退出码 {code}"
