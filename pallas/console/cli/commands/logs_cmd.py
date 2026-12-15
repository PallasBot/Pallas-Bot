"""`pallas logs`：默认查看 Bot 与 work/embed 辅进程。"""

from __future__ import annotations

import argparse  # noqa: TC003

from pallas.console.cli.log_color import colorize_line, colorize_source
from pallas.console.cli.log_paths import (
    list_default_log_targets,
    primary_follow_target,
    read_log_tail,
    resolve_follow_targets,
    stream_log_targets,
)
from pallas.console.cli.runtime_mode import runtime_instance_summary


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser(
        "logs",
        help="打印默认日志路径与尾部（Bot+aux）",
    )
    parser.add_argument(
        "-n",
        "--lines",
        type=int,
        default=40,
        metavar="N",
        help="每个目标打印末尾行数（0=仅路径）",
    )
    parser.add_argument(
        "-f",
        "--follow",
        action="store_true",
        help="实时跟随日志输出（默认只跟主日志；先补打末尾 N 行再持续输出；Ctrl+C 退出）",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="跟随全部目标（主日志 + work/embed 辅进程等）",
    )
    parser.add_argument(
        "--paths-only",
        action="store_true",
        help="只列路径，不读内容",
    )
    parser.set_defaults(handler=run_logs)


def run_logs(args: argparse.Namespace) -> int:
    lines = 0 if args.paths_only else max(0, int(args.lines))
    follow = getattr(args, "follow", False) and not args.paths_only
    summary = runtime_instance_summary()
    print(f"Pallas · 运行日志 · {summary['label']} · 实例 {summary['running_instances']}")
    for label, path in list_default_log_targets():
        if path.is_dir():
            print(f"  · {label}: {path}")
            continue
        exists = "有" if path.is_file() else "无"
        print(f"  · {label}: {path} [{exists}]")
        if lines <= 0 or follow:
            continue
        body = read_log_tail(path, lines=lines)
        if not body:
            print("    (空或不存在)")
            continue
        print("    ---")
        for line in body.splitlines():
            print(f"    {line}")
        print("    ---")
    if follow:
        targets = resolve_follow_targets() if args.all else [primary_follow_target()]
        print("  实时跟随中（Ctrl+C 退出）…")
        try:
            for label, line in stream_log_targets(targets, lines=lines):
                if args.all:
                    print(f"[{colorize_source(label)}] {colorize_line(line)}", flush=True)
                else:
                    print(colorize_line(line), flush=True)
        except KeyboardInterrupt:
            print("\n已停止实时日志。")
    return 0
