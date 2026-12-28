"""Stage dependencies for an explicitly enrolled managed source deployment."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import tomllib
import uuid
from functools import wraps
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path
from contextlib import contextmanager
from contextvars import ContextVar

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from pallas.console.cli import source_supervisor as supervisor
from pallas.core.foundation.paths import PROJECT_ROOT
from pallas.core.shared.utils.update_preflight import require_space, source_dependency_status

_mutation_owner: ContextVar[bool] = ContextVar("source_mutation_owner", default=False)


def enrolled(root: Path) -> bool:
    return (supervisor.state_dir(root) / "state.json").exists()


def require_managed_session(root: Path) -> None:
    if not supervisor.active_session(root):
        raise ValueError("受管源码部署请通过独立 supervisor 运行或执行 CLI；未验证受管会话。")


@contextmanager
def database_operation():
    """Coordinate online backup, restore and migration jobs with managed cutover."""
    root = PROJECT_ROOT
    if not enrolled(root):
        yield
        return
    require_managed_session(root)
    with supervisor.file_lock(root, "transaction.lock") as locked:
        if not locked or supervisor.read_state(root)["phase"] != "idle":
            raise RuntimeError("受管源码更新进行中，暂不能执行数据库备份、恢复或迁移。")
        yield


def has_schema_risk(changed: str) -> bool:
    for path in changed.split("\0"):
        if path.startswith((
            "pallas/core/foundation/db/",
            "pallas/core/storage/",
            "pallas/core/perm/",
            "tools/migrate_",
        )):
            return True
        lower = path.lower()
        if lower.endswith(".sql") or any(
            part in lower for part in ("migration", "migrate", "schema", "/model.py", "/models.py", "_models.py")
        ):
            return True
    return False


def plugin_mutation(error_type):
    """Prevent simultaneous staging, lifecycle transitions and plugin mutation."""

    def decorate(fn):
        @wraps(fn)
        async def wrapped(*args, **kwargs):
            root = PROJECT_ROOT
            if not enrolled(root) or _mutation_owner.get():
                return await fn(*args, **kwargs)
            try:
                require_managed_session(root)
                with supervisor.file_lock(root, "transaction.lock") as locked:
                    if not locked or supervisor.read_state(root)["phase"] != "idle":
                        raise ValueError("受管版本更新尚未完成或已准备候选环境，请先完成更新或取消。")
                    token = _mutation_owner.set(True)
                    try:
                        return await fn(*args, **kwargs)
                    finally:
                        _mutation_owner.reset(token)
            except ValueError as exc:
                raise error_type(str(exc), status_code=409) from exc

        return wrapped

    return decorate


def inventory(root: Path, environment: Path) -> dict[str, dict]:
    output = {}
    for row in supervisor.package_snapshot(root, environment):
        name = canonicalize_name(row["name"], validate=True)
        if name in output:
            raise ValueError("当前环境存在重复发行包，无法安全复制。")
        output[name] = row
    return output


def prepare(root: Path, target: str) -> dict:
    require_managed_session(root)
    with supervisor.file_lock(root, "transaction.lock") as locked:
        if not locked:
            raise ValueError("有插件或受管更新操作进行中。")
        state = supervisor.read_state(root)
        if state["phase"] != "idle":
            raise ValueError("已有待切换的受管更新，请先完成或取消。")
        supervisor.require_clean(root)
        current = supervisor.git(root, "rev-parse", "HEAD")
        if current != state["active_commit"]:
            raise ValueError("当前代码与运行的受管版本不一致，请先核对 Git 状态。")
        branch = supervisor.git(root, "rev-parse", "--abbrev-ref", "HEAD")
        if not (len(target) == 40 and all(c in "0123456789abcdef" for c in target)):
            raise ValueError("目标提交无效")
        if not supervisor.git(root, "ls-tree", target, "--", "pallas/console/cli/source_supervisor.py"):
            raise ValueError("目标版本不支持受管更新协议，请按文档手动恢复。")
        if has_schema_risk(supervisor.git(root, "diff", "--name-only", "--no-renames", "-z", current, target)):
            raise ValueError("目标涉及数据库/存储/模型迁移，须备份后人工核对兼容性，拒绝自动切换。")
        environment = supervisor.managed_environment(root, state)
        installed = inventory(root, environment)
        if any(item["direct"] for name, item in installed.items() if name != "pallas-bot"):
            raise ValueError("存在直接链接或 editable 插件，无法安全自动重建，请手动迁移。")
        target_text = supervisor.git(root, "show", f"{target}:pyproject.toml")
        target_metadata = tomllib.loads(target_text)
        old_metadata = tomllib.loads(supervisor.git(root, "show", f"{current}:pyproject.toml"))
        old_uv = old_metadata.get("tool", {}).get("uv", {})
        target_uv = target_metadata.get("tool", {}).get("uv", {})
        if target_uv.get("index") != old_uv.get("index"):
            raise ValueError("目标软件源配置发生变化，需人工核验后更新。")
        target_update = target_metadata.get("tool", {}).get("pallas", {}).get("update", {})
        if target_update.get("source-supervisor-protocol") != supervisor.PROTOCOL:
            raise ValueError("目标受管协议不兼容，请手动迁移。")
        project = target_metadata["project"]
        dependencies = [Requirement(entry) for entry in project["dependencies"]]
        if any(req.url for req in dependencies) or target_metadata.get("tool", {}).get("uv", {}).get("sources"):
            raise ValueError("目标含直接依赖来源，需人工核验后手动同步。")
        direct = {canonicalize_name(req.name) for req in dependencies}
        recommendation = source_dependency_status(target_text, installed.get("nonebot2", {}).get("version"))
        # Only enable automatic recommendations when this exact target declares it.
        if recommendation["status"] not in {"ready", "manual_sync_needed"}:
            raise ValueError("目标 NoneBot 推荐版本无效，无法自动同步。")
        # Reserve space for old env plus candidate, never delete old env.
        size = sum(p.stat().st_size for p in environment.rglob("*") if p.is_file() and not p.is_symlink())
        require_space(root, size * 2)
        ident = uuid.uuid4().hex
        directory = supervisor.state_dir(root)
        staged = directory / "environments" / ident
        tree = directory / "worktrees" / ident
        staged.parent.mkdir(parents=True, exist_ok=True)
        tree.parent.mkdir(parents=True, exist_ok=True)
        requirements = directory / f"{ident}.txt"
        override = directory / f"{ident}.override.txt"
        keep = {name: item["version"] for name, item in installed.items() if name != "pallas-bot"}
        # Seed exact prior distributions, then solve target and recommended version.
        requirements.write_text("\n".join(f"{n}=={Version(v)}" for n, v in keep.items()) + "\n", encoding="utf-8")
        overrides = tomllib.loads(target_text).get("tool", {}).get("uv", {}).get("override-dependencies", [])
        override.write_text("\n".join(overrides), encoding="utf-8")
        env = supervisor.clean_env(staged)
        try:
            supervisor.git(root, "worktree", "add", "--detach", str(tree), target)
            supervisor.command(
                tree,
                "uv",
                "venv",
                "--python",
                str(supervisor.interpreter(environment)),
                str(staged),
                timeout=120,
                env=env,
            )
            if keep:
                supervisor.command(
                    tree,
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    str(supervisor.interpreter(staged)),
                    "-r",
                    str(requirements),
                    "--override",
                    str(override),
                    timeout=900,
                    env=env,
                )
            args = ["uv", "sync", "--inexact", "--no-dev", "--no-editable"]
            if recommendation["status"] == "manual_sync_needed":
                args += ["--upgrade-package", f"nonebot2=={recommendation['recommended_version']}"]
            supervisor.command(tree, *args, timeout=900, env=env)
            # Fail closed if an installed plugin/optional distribution was removed or changed.
            candidate = inventory(tree, staged)
            if any(
                name not in candidate or candidate[name]["version"] != version
                for name, version in keep.items()
                if name not in direct
            ):
                raise ValueError("候选依赖改变或移除了原有插件/附加包，已取消自动更新。")
            supervisor.command(tree, "uv", "pip", "check", "--python", str(supervisor.interpreter(staged)), env=env)
            supervisor.command(
                tree,
                str(supervisor.interpreter(staged)),
                "-c",
                "from pathlib import Path; "
                "from pallas.core.shared.utils.update_preflight import check_runtime; "
                "check_runtime(Path.cwd())",
                timeout=120,
                env=env,
            )
            synced = source_dependency_status(target_text, candidate.get("nonebot2", {}).get("version"))
            if synced["status"] != "ready":
                raise ValueError("候选 NoneBot 版本未达到推荐版本。")
            supervisor.require_clean(root)
            if supervisor.git(root, "rev-parse", "HEAD") != current or inventory(root, environment) != installed:
                raise ValueError("准备期间原 Git 或依赖环境发生变化，已取消更新。")
            recovery_ref = f"refs/pallas/updates/{ident}"
            supervisor.git(root, "update-ref", recovery_ref, current)
            supervisor.git(root, "update-ref", f"refs/pallas/candidates/{ident}", target)
            state.update(
                phase="prepared",
                previous_commit=current,
                previous_branch="" if branch == "HEAD" else branch,
                target_commit=target,
                previous_environment=str(environment),
                candidate_environment=str(staged),
                last_result="prepared",
                candidate_nonebot=synced["installed_version"],
                previous_packages=supervisor.package_snapshot(root, environment),
                candidate_packages=supervisor.package_snapshot(tree, staged),
            )
            supervisor.write_state(root, state)
            return {
                "previous_commit": current,
                "target_commit": target,
                "recovery_ref": recovery_ref,
                "tag": target[:12],
                "message": "已准备隔离候选依赖；当前 Bot 未修改，等待重启切换及健康确认。",
                "source_dependencies": {
                    "package": "nonebot2",
                    "installed_version": recommendation["installed_version"],
                    "recommended_version": recommendation["recommended_version"],
                    "status": "prepared",
                    "automatic_sync": True,
                    "candidate_version": synced["installed_version"],
                },
            }
        except BaseException:
            # If a durable prepared record exists, never delete the corresponding candidate.
            if supervisor.read_state(root).get("candidate_environment") != str(staged):
                shutil.rmtree(staged, ignore_errors=True)
            raise
        finally:
            if tree.exists():
                supervisor.git(root, "worktree", "remove", "--force", str(tree))
            requirements.unlink(missing_ok=True)
            override.unlink(missing_ok=True)


async def prepare_update(root: Path, target: str) -> dict:
    from pallas.console.webui.update_manager import BotGitUpdateError

    # A cancelled request must not release the transaction lock while preparation continues.
    task = asyncio.create_task(asyncio.to_thread(prepare, root, target))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError, KeyError) as exc:
        raise BotGitUpdateError(f"受管候选准备失败：{exc}。原运行环境未修改。", status_code=409) from exc
