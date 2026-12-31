from __future__ import annotations

import argparse  # noqa: TC003
import sys
from importlib import import_module

from pallas.console.cli import CLI_VERSION

_LOGS_MODULE = "pallas.console.cli.commands.logs_cmd"
_COMMAND_MODULES = (
    "pallas.console.cli.commands.doctor",
    "pallas.console.cli.commands.sync_cmd",
    "pallas.console.cli.commands.ext_cmd",
    "pallas.console.cli.commands.plugin_cmd",
    "pallas.console.cli.commands.update_cmd",
    "pallas.console.cli.commands.lifecycle",
    _LOGS_MODULE,
    "pallas.console.cli.commands.maintenance_cmd",
    "pallas.console.cli.commands.deploy_cmd",
    "pallas.console.cli.commands.ai_cmd",
    "pallas.console.cli.commands.redis_cmd",
    "pallas.console.cli.commands.daemon_cmd",
    "pallas.console.cli.commands.console_token_cmd",
    "pallas.console.cli.commands.mcp_cmd",
)


def build_parser(modules: tuple[str, ...] = _COMMAND_MODULES) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pallas",
        description="Pallas Bot 统一运维：依赖同步、官方插件、启停与更新（无子命令时前台启动 unified；加 -d 转入后台）",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {CLI_VERSION}",
    )
    parser.add_argument(
        "-d",
        "--detach",
        action="store_true",
        help="无子命令时转入后台运行",
    )
    sub = parser.add_subparsers(dest="command", required=False)
    for module_name in modules:
        module = import_module(module_name)
        if hasattr(module, "register"):
            module.register(sub)
        if hasattr(module, "register_run"):
            module.register_run(sub)
        if hasattr(module, "register_lifecycle"):
            module.register_lifecycle(sub)

    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    modules = _COMMAND_MODULES
    if argv and argv[0] == "logs":
        modules = (_LOGS_MODULE,)
    elif argv in (["--version"], ["-V"]):
        modules = ()
    parser = build_parser(modules)
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is not None:
        return int(handler(args))
    if args.command is None:
        from pallas.console.cli.commands.lifecycle import run_unified

        return int(run_unified(argparse.Namespace(skip_port_sync=False, detach=args.detach)))
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
