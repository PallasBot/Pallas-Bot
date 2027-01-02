from __future__ import annotations

import json
import os
import stat
import sys
import tomllib
from pathlib import Path

from pallas.console.cli.process_util import env_for_nested_project
from pallas.core.foundation.config.repo_settings import repo_config_path
from pallas.core.foundation.paths import DATA_ROOT, PROJECT_ROOT

_AI_BOOTSTRAP = "scripts/ai_bootstrap.sh"
_MAX_ENTRY_SIZE = 1024 * 1024
AI_REPO_DIR_NAME = "Pallas-Bot-AI"
AI_RUNTIME_DIR_NAME = "pallas-bot-ai"


def ai_runtime_process_env() -> dict[str, str]:
    """Do not allow a blank inherited Bearer alias to mask the AI's .env."""
    env = env_for_nested_project()
    for key, value in list(env.items()):
        if key.upper() in {"PALLAS_AI_API_TOKEN", "API_BEARER_TOKEN"} and not value.strip():
            env.pop(key, None)
    return env


def management_path() -> Path:
    return DATA_ROOT / "runtimes" / "ai-management.json"


def management_settings() -> dict:
    try:
        settings = json.loads(management_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError("媒体管理配置读取失败，请检查 ai-management.json") from exc

    def valid_path(value: object) -> bool:
        return isinstance(value, str) and "\x00" not in value and Path(value).is_absolute()

    if not isinstance(settings, dict):
        raise ValueError("媒体管理配置必须是 JSON 对象")
    roots = settings.get("roots", [])
    if not isinstance(roots, list) or not all(valid_path(root) for root in roots):
        raise ValueError("媒体管理配置 roots 必须是绝对路径列表")
    if "selected" in settings and not valid_path(settings["selected"]):
        raise ValueError("媒体管理配置 selected 必须是绝对路径")
    if "managed" in settings and (not isinstance(settings["managed"], bool) or "selected" not in settings):
        raise ValueError("媒体管理配置 managed 必须是布尔值且需指定 selected")
    return settings


def selected_ai_root() -> Path | None:
    override = os.environ.get("PALLAS_AI_ROOT", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    selected = management_settings().get("selected")
    if not selected:
        return None
    root = Path(selected)
    if root.resolve() != root:
        raise ValueError("媒体目录已被链接替换，请在本机核对")
    return root


def default_ai_root() -> Path:
    return (DATA_ROOT / "runtimes" / AI_RUNTIME_DIR_NAME).resolve()


def managed_ai_root() -> Path:
    settings = management_settings()
    if settings.get("managed") and settings.get("selected"):
        root = selected_ai_root()
        if root and str(root) == settings["selected"]:
            return root
    return default_ai_root()


def sibling_ai_root() -> Path:
    return (PROJECT_ROOT.parent / AI_REPO_DIR_NAME).resolve()


def _safe_ai_entry(path: Path) -> bool:
    try:
        info = path.lstat()
        return (
            stat.S_ISREG(info.st_mode)
            and not path.is_symlink()
            and path.resolve() == path.absolute()
            and info.st_size <= _MAX_ENTRY_SIZE
        )
    except (OSError, RuntimeError):
        return False


def supports_python_bootstrap(ai_root: Path) -> bool:
    return all(_safe_ai_entry(ai_root / name) for name in ("app/bootstrap.py", "app/bootstrap_runtime.py"))


def supports_python_ctl(ai_root: Path) -> bool:
    return all(_safe_ai_entry(ai_root / name) for name in ("app/cli.py", "app/runtime_ctl.py"))


def has_ai_ctl_entry(ai_root: Path) -> bool:
    return supports_python_ctl(ai_root) or _safe_ai_entry(ai_root / "scripts/ctl.sh")


def has_ai_bootstrap_entry(ai_root: Path) -> bool:
    return supports_python_bootstrap(ai_root) or _safe_ai_entry(ai_root / _AI_BOOTSTRAP)


def resolve_ai_repo_root() -> Path | None:
    """解析已安装的 AI Runtime 根目录。

    优先级：PALLAS_AI_ROOT → 显式选择 → 默认目录 → 同级仓库。
    """
    root = selected_ai_root()
    if root:
        if has_ai_bootstrap_entry(root):
            return root
        return None
    managed = managed_ai_root()
    if has_ai_bootstrap_entry(managed):
        return managed
    sibling = sibling_ai_root()
    if has_ai_bootstrap_entry(sibling):
        return sibling
    return None


def supports_managed_bootstrap_config(ai_root: Path) -> bool:
    """Versioned local source contract: bootstrap will not rewrite its .env."""
    try:
        if supports_python_bootstrap(ai_root):
            bootstrap = (ai_root / "app/bootstrap.py").read_text(encoding="utf-8")
            runtime = (ai_root / "app/bootstrap_runtime.py").read_text(encoding="utf-8")
            return (
                "PALLAS_MANAGED_CONFIG_PREPARED_PROTOCOL = 1" in bootstrap
                or "PALLAS_MANAGED_CONFIG_PREPARED_PROTOCOL=1" in bootstrap
            ) and "PALLAS_SKIP_REDIS" in runtime
        script = ai_root / _AI_BOOTSTRAP
        if not _safe_ai_entry(script):
            return False
        return "PALLAS_MANAGED_CONFIG_PREPARED_PROTOCOL=1" in script.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False


def default_bot_callback_host() -> str:
    return "127.0.0.1"


def default_bot_callback_port() -> int:
    path = repo_config_path()
    if path.is_file():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        bootstrap = data.get("bootstrap")
        if isinstance(bootstrap, dict) and bootstrap.get("port") is not None:
            try:
                return int(bootstrap["port"])
            except (TypeError, ValueError):
                pass
    for key in ("PORT", "BOT_PORT"):
        raw = os.environ.get(key, "").strip()
        if raw.isdigit():
            return int(raw)
    return 8088


def run_ai_bootstrap(
    *,
    ai_root: Path,
    check_only: bool = False,
    no_start: bool = False,
    with_media: bool = True,
    remote_only: bool = False,
    use_gpu: bool = False,
    bot_host: str | None = None,
    bot_port: int | None = None,
    managed_redis: bool = False,
) -> int:
    """调用 AI 仓 bootstrap（默认媒体栈）。

    ``with_media`` / ``remote_only`` 保留兼容，不再传给脚本。
    """
    del with_media, remote_only
    from contextlib import ExitStack

    from pallas.console.cli.ai_install import run_ai_bootstrap_captured
    from pallas.console.cli.ai_release_archive import archive_candidate, managed_release
    from pallas.console.cli.media_redis_install import (
        configured_ai_redis,
        local_media_redis,
        media_redis_coordination,
        prepare_install_redis,
    )
    from pallas.console.cli.media_redis_runtime import MediaRedisError
    from pallas.console.webui.ai_install_progress import (
        InstallJournalError,
        create_ai_install_job,
        get_active_ai_install_job,
    )
    from pallas.console.webui.media_token_sync import (
        align_managed_media_token,
        finish_media_token_sync,
        media_token_recovery_status,
        recover_media_token_sync,
    )

    decision = local_media_redis(ai_root)
    if check_only:
        import shutil

        from pallas.console.cli.ai_supervisor import probe_ai_health_sync

        print(f"媒体 Redis: {decision.public.source} ({decision.public.reason_code})")
        print(f"ffmpeg: {'可用' if shutil.which('ffmpeg') else '未检测到'}")
        print(f"AI API: {'正常' if probe_ai_health_sync(ai_root=ai_root).get('ok') else '未就绪'}")
        return 0 if decision.public.reason_code in {"redis_external_configured", "redis_managed_verified"} else 1
    if not decision.ready or (decision.public.source == "will_create" and (not managed_redis or no_start)):
        print("请配置明确的 AI 外部 Redis，或在受支持本机环境确认 --managed-redis（需要启动）", file=sys.stderr)
        return 1
    if get_active_ai_install_job() is not None or media_token_recovery_status(recovery_id="")["pending"]:
        print("已有媒体安装或配置恢复任务，请先复检", file=sys.stderr)
        return 1
    archive = managed_release(ai_root)
    if archive_candidate(ai_root) and not archive:
        print("无法确认受管归档收据和入口，请核对安装目录", file=sys.stderr)
        return 1
    new = decision.public.source == "will_create"
    native = decision.public.source in {"managed", "will_create"}
    if native and (not supports_managed_bootstrap_config(ai_root)):
        print("AI 源码尚不支持受管配置；请先核对版本", file=sys.stderr)
        return 1
    if native and not new and (decision.connection is None or configured_ai_redis(ai_root) != decision.connection.url):
        print("专用 Redis 的 AI 配置尚未恢复，请先核对", file=sys.stderr)
        return 1
    job = None
    prepared = None
    pending = False
    redis_coordination = ExitStack()
    try:
        if native:
            from pallas.console.webui.media_install_preflight import verified_source

            version = verified_source(ai_root, archive=archive)
            if not version:
                raise MediaRedisError("redis_not_confirmed")
            from pallas.console.webui.media_install_recovery import install_input_digest

            options = {"no_start": no_start, "use_gpu": use_gpu, "prepare_media_token": new}
            job = create_ai_install_job(
                "bootstrap",
                target_version=version,
                requested_options=options,
                input_digest=install_input_digest(
                    ai_root, "bootstrap", options, release_tag=archive.tag if archive else None
                ),
            )
            job.redis_plan = decision.public.model_dump()
            job.push("running", "核对媒体 Redis 来源", step="redis", progress_percent=41)
        redis_coordination.enter_context(media_redis_coordination(ai_root, decision))
        prepared = prepare_install_redis(
            ai_root,
            expected=decision,
            confirmed_creation=managed_redis,
            allow_start=not no_start,
            coordinator_locked=True,
        )
        if job is not None:
            job.redis_plan = prepared.decision.model_dump()
            job.record_step_evidence(evidence={"redis_verified": True})
        if new:
            assert job is not None
            job.push("running", "准备媒体凭据", step="token", progress_percent=42)
            align_managed_media_token(
                ai_root=ai_root,
                recovery_id=job.job_id,
                prepare_bootstrap_config=True,
                redis_url=prepared.connection.url,
            )
            pending = True
        if job is not None:
            job.push("running", "安装运行时", step="bootstrap", progress_percent=45)
        if archive and managed_release(ai_root) != archive:
            raise MediaRedisError("redis_not_confirmed")
        code, _ = run_ai_bootstrap_captured(
            ai_root=ai_root,
            no_start=no_start,
            use_gpu=use_gpu,
            bot_host=bot_host,
            bot_port=bot_port,
            managed_config_prepared=native,
            redis_connection=prepared.connection,
            on_process_started=job.mark_child_process if job is not None else None,
        )
        if job is not None:
            job.clear_child_process()
            job.record_step_evidence(evidence={"script_completed": code == 0, "exit_code": code})
        if code != 0:
            raise MediaRedisError("bootstrap_failed")
        if job is not None:
            job.push("running", "核对运行与队列", step="verify", progress_percent=96)
            if not no_start:
                import asyncio
                import time

                from pallas.console.cli.ai_supervisor import ai_runtime_status
                from pallas.console.webui.media_capability_prepare import managed_endpoint_verified
                from pallas.console.webui.media_probe_client import fetch_probe
                from pallas.product.llm.media_assets import ai_media_assets_base

                state = ai_runtime_status(ai_root=ai_root)
                if not state.get("running") or not (state.get("health") or {}).get("ok"):
                    raise MediaRedisError("runtime_not_ready")
                if not managed_endpoint_verified(ai_root, ai_media_assets_base()):
                    raise MediaRedisError("runtime_not_ready")
                evidence = asyncio.run(fetch_probe(selected=["tts", "play"], explicit=True))
                rows = evidence.get("capabilities", {})
                if (
                    not isinstance(evidence.get("expires_at"), (int, float))
                    or evidence["expires_at"] <= time.time()
                    or not all(
                        (rows.get(cap) or {}).get(key) == "passed"
                        for cap in ("tts", "play")
                        for key in ("api_auth", "queue_consumer", "callback")
                    )
                ):
                    raise MediaRedisError("runtime_not_ready")
            if pending:
                finish_media_token_sync(ai_root=ai_root, recovery_id=job.job_id)
                pending = False
            job.push("done", "安装运行时已核对；请查看能力就绪", progress_percent=100)
        print("安装脚本已完成；请核对媒体能力就绪", file=sys.stdout)
        return 0
    except (MediaRedisError, InstallJournalError, OSError, RuntimeError):
        if job is not None:
            try:
                job.push("failed", error="媒体安装需要复检")
            except InstallJournalError:
                pass
        print("媒体安装需要复检；未自动切换 Redis", file=sys.stderr)
        return 1
    finally:
        try:
            if pending and job is not None:
                try:
                    recover_media_token_sync(ai_root=ai_root, recovery_id=job.job_id)
                except RuntimeError:
                    pass
            if job is not None and job.phase != "done" and prepared is not None and prepared.created:
                from pallas.console.cli.media_redis_supervisor import rollback_created_redis

                stopped = rollback_created_redis(ai_root, prepared.connection, coordinator_locked=True)
                try:
                    job.record_step_evidence(evidence={"redis_rollback_stopped": stopped})
                except InstallJournalError:
                    pass
        finally:
            redis_coordination.close()
