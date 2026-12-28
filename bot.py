# A supervised deployment must not be started by an old launcher or direct uv run.
from pathlib import Path

from pallas.console.cli.source_supervisor import active_session, state_dir

if (state_dir(Path.cwd()) / "state.json").exists() and not active_session(Path.cwd()):
    raise SystemExit("受管源码部署请使用独立 supervisor 启动。")

from pallas.core.foundation.loop import install_uvloop
from pallas.core.runtime import apply_repo_settings, boot

install_uvloop()
apply_repo_settings()

# ruff: noqa: E402
boot()

if __name__ == "__main__":
    from pallas.core.foundation.asgi_runner import run_asgi_server

    run_asgi_server()
