#!/usr/bin/env python3
"""社区插件作者 CLI：生成命令声明、校验插件、准备收录索引。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pallas.console.webui.community_plugin_author import (  # noqa: E402
    append_index_entry,
    author_package,
    build_index_entry,
    build_index_entry_from_dir,
    format_index_entry_json,
    read_plugin_metadata_from_init,
    suggest_plugin_id_from_repo,
    today_index_updated_at,
    validate_community_plugin_dir,
    validate_community_plugin_dir_profile,
    validate_index_file,
)
from pallas.console.webui.community_plugin_install import (  # noqa: E402
    CommunityPluginInstallError,
    validate_git_repository,
)
from pallas.console.webui.community_plugin_scaffold import apply_metadata, generate_metadata  # noqa: E402


def cmd_metadata(args: argparse.Namespace) -> int:
    draft = generate_metadata(json.loads(args.commands.read_text(encoding="utf-8")))
    if args.apply:
        init = author_package(args.apply) / "__init__.py"
        pid = read_plugin_metadata_from_init(init).get("plugin_id") or init.parent.name
        if any(not row["id"].startswith(f"{pid}.") for row in draft["extra"]["command_permissions"]):
            raise ValueError(f"命令 ID 应以 {pid}. 开头，请核对目标插件或显式声明 PLUGIN_ID")
        apply_metadata(init, draft)
        print(f"已写入 {init}，请检查变更并运行 check。", file=sys.stderr)
    print(json.dumps(draft, ensure_ascii=False, indent=2))
    print("仅生成声明；请在实际 matcher 中按相同命令 ID 接入权限并限制触发场景。", file=sys.stderr)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    plugin_dir = Path(args.path).resolve()
    profile = (args.profile or "").upper()
    errors, warnings, profile_data = validate_community_plugin_dir_profile(plugin_dir, profile=profile)
    if errors:
        print("校验未通过：", file=sys.stderr)
        for item in errors:
            print(f"  ✗ {item}", file=sys.stderr)
        if {"command_permissions", "menu_data"}.intersection(profile_data["missing"]):
            print("可用 metadata commands.json 预览权限、帮助与入站声明；加 --apply 目录 可写入。", file=sys.stderr)
    else:
        tag = f"（{profile}）" if profile else ""
        print(f"✓ {plugin_dir} 符合社区插件基本结构{tag}")
        print(
            json.dumps(
                profile_data,
                ensure_ascii=False,
                indent=2,
            ),
        )
    if warnings:
        print("建议：")
        for item in warnings:
            print(f"  · {item}")
    return 1 if errors else 0


def prepare_entry(args: argparse.Namespace) -> dict:
    repository = validate_git_repository(args.repository)
    options = {
        "repository": repository,
        "ref": args.ref,
        "author": args.author or "",
        "tags": [t.strip() for t in (args.tags or "").split(",") if t.strip()],
        "version": args.version,
        "min_pallas_version": args.min_pallas_version,
    }
    if args.path:
        plugin_dir = Path(args.path).resolve()
        if args.add_to:
            errors, warnings, _ = validate_community_plugin_dir_profile(plugin_dir)
        else:
            errors, warnings = validate_community_plugin_dir(plugin_dir)
        for item in warnings:
            print(f"提示：{item}", file=sys.stderr)
        if args.add_to and errors:
            raise ValueError("L1 校验未通过，未修改索引：\n" + "\n".join(errors))
        if errors:
            print("目录校验未通过，仍生成条目草稿：", file=sys.stderr)
            for item in errors:
                print(f"  ✗ {item}", file=sys.stderr)
        return build_index_entry_from_dir(plugin_dir, **options)
    if args.add_to:
        raise ValueError("--add-to 需要本地插件目录，以便执行 L1 校验")
    plugin_id = (args.id or suggest_plugin_id_from_repo(repository) or "").strip()
    if not plugin_id:
        raise ValueError("无法推断插件 ID，请使用 --id")
    return build_index_entry(
        plugin_id=plugin_id,
        name=args.name or plugin_id,
        description=args.description or "",
        **options,
    )


def cmd_index_entry(args: argparse.Namespace) -> int:
    entry = prepare_entry(args)
    if args.add_to:
        append_index_entry(args.add_to, entry)
        print(f"已追加到 {args.add_to}，请核对差异并向索引仓提交 PR。", file=sys.stderr)
    else:
        print(f"将条目追加到 index.json 的 plugins 数组，更新 updated_at: {today_index_updated_at()}", file=sys.stderr)
    print(format_index_entry_json(entry).rstrip())
    return 0


def cmd_validate_index(args: argparse.Namespace) -> int:
    path = Path(args.path).resolve()
    if not path.is_file():
        print(f"文件不存在：{path}", file=sys.stderr)
        return 1
    try:
        meta, plugins, issues = validate_index_file(path)
    except json.JSONDecodeError as e:
        print(f"JSON 无效：{e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"校验失败：{e}", file=sys.stderr)
        return 1
    print(f"✓ {path.name}：{len(plugins)} 条插件")
    updated = meta.get("updated_at")
    if updated:
        print(f"  updated_at: {updated}")
    if issues:
        print("提示：")
        for item in issues:
            print(f"  · {item}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    metadata_p = sub.add_parser("metadata", help="从命令清单生成权限、帮助菜单和入站路由声明")
    metadata_p.add_argument(
        "commands", type=Path, help="JSON 数组，每项含 id、label、permission、scene、exact 或 prefix"
    )
    metadata_p.add_argument("--apply", type=Path, metavar="目录", help="写入插件入口；默认只预览，不覆盖已有声明")
    metadata_p.set_defaults(func=cmd_metadata)

    check_p = sub.add_parser("check", help="校验插件目录结构与 import 规则")
    check_p.add_argument("path", help="插件仓库根目录或包目录")
    check_p.add_argument(
        "--profile",
        choices=("L1", "L2"),
        default="L1",
        help="L1 校验 import、权限和帮助声明；L2 还检查命令冷却",
    )
    check_p.set_defaults(func=cmd_check)

    entry_p = sub.add_parser("index-entry", help="生成 index.json 单条插件条目")
    entry_p.add_argument("path", nargs="?", help="插件目录（可选，用于读取 PluginMetadata）")
    entry_p.add_argument("--repository", "-r", required=True, help="Git 仓库 HTTPS 地址")
    entry_p.add_argument("--ref", default="main", help="默认分支或 tag")
    entry_p.add_argument("--version", help="索引展示版本，默认读取插件声明；不改变安装 ref")
    entry_p.add_argument("--min-pallas-version", default="4.0.0", help="最低 Pallas-Bot 版本")
    entry_p.add_argument(
        "--add-to", type=Path, metavar="index.json", help="通过 L1 校验后追加到本地索引，不覆盖已有条目"
    )
    entry_p.add_argument("--id", help="无本地目录时指定插件 ID，默认从仓库名推断")
    entry_p.add_argument("--name", help="无本地目录时指定显示名称")
    entry_p.add_argument("--description", "-d", help="无本地目录时指定简介")
    entry_p.add_argument("--author", help="作者 GitHub 用户名")
    entry_p.add_argument("--tags", help="逗号分隔标签")
    entry_p.set_defaults(func=cmd_index_entry)

    validate_p = sub.add_parser("validate-index", help="校验 index.json 格式")
    validate_p.add_argument(
        "path",
        nargs="?",
        default=str(REPO_ROOT / "config" / "community_plugin_index.json"),
        help="index.json 路径",
    )
    validate_p.set_defaults(func=cmd_validate_index)

    args = parser.parse_args()
    try:
        return int(args.func(args))
    except (OSError, SyntaxError, ValueError, CommunityPluginInstallError) as exc:
        print(f"操作失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
