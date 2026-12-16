from nonebot import logger
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, PrivateMessageEvent
from nonebot.permission import SUPERUSER
from nonebot.typing import T_State

from pallas.api.logging import format_plugin_event

from .help_args import parse_help_args
from .markdown_generator import HelpMarkdownIssue
from .menu_rows import build_help_menu_rows
from .plugin_detail_data import (
    CommandHelpTarget,
    build_function_detail_data,
    build_plugin_detail_data,
    find_command_help_targets,
)
from .plugin_manager import (
    find_plugin,
    find_plugin_by_identifier,
    get_help_menu_plugins,
    is_plugin_disabled_for_help_display,
    plugin_display_name,
    toggle_plugin,
)
from .plugin_match import find_matching_plugins, plugin_match_is_exact
from .renderer import send_function_detail_image, send_plugin_detail_image, send_plugin_menu_image


def get_context_info(bot: Bot, event: GroupMessageEvent | PrivateMessageEvent):
    bot_id = int(bot.self_id)

    group_id = None
    if isinstance(event, GroupMessageEvent):
        group_id = event.group_id

    return bot_id, group_id


def resolved_plugin_display(internal_name: str) -> str:
    p = find_plugin(internal_name)
    return plugin_display_name(p) if p else internal_name


def help_target_command(target: CommandHelpTarget) -> str:
    if target.plugin_index > 0 and target.func_index > 0:
        return f"牛牛帮助 {target.plugin_index} {target.func_index}"
    return f"牛牛帮助 {target.plugin_display} {target.func_name}"


def function_candidates_message(query: str, targets: list[CommandHelpTarget], *, limit: int = 6) -> str:
    lines = [f"博士，「{query}」可能指这些功能："]
    for index, target in enumerate(targets[:limit], 1):
        lines.append(f"{index}. {target.plugin_display} · {target.func_name} → {help_target_command(target)}")
    if len(targets) > limit:
        lines.append(f"…另有 {len(targets) - limit} 项，发「牛牛帮助」可看完整总览。")
    else:
        lines.append("发「牛牛帮助」可看完整总览。")
    return "\n".join(lines)


def plugin_candidates_message(query: str, matches: list, menu_plugins: list, *, limit: int = 6) -> str:
    index_by_id = {id(plugin): index for index, plugin in enumerate(menu_plugins, 1)}
    lines = [f"博士，「{query}」可能指这些插件："]
    for index, plugin in enumerate(matches[:limit], 1):
        menu_index = index_by_id.get(id(plugin))
        command = f"牛牛帮助 {menu_index}" if menu_index else f"牛牛帮助 {plugin_display_name(plugin)}"
        lines.append(f"{index}. {plugin_display_name(plugin)} → {command}")
    if len(matches) > limit:
        lines.append(f"…另有 {len(matches) - limit} 个，发「牛牛帮助」可看完整总览。")
    else:
        lines.append("发「牛牛帮助」可看完整总览。")
    return "\n".join(lines)


def help_not_found_message(query: str) -> str:
    return (
        f"博士，没有找到与「{query}」对应的插件或功能。"
        "可以发「牛牛帮助」看功能总览，或换个更短的插件名 / 功能关键词再试。"
    )


async def handle_help_command(
    bot: Bot,
    event: GroupMessageEvent | PrivateMessageEvent,
    state: T_State,
    plugin_config,
    available_styles: dict,
    default_style_name: str,
    matcher,
):
    """统一处理帮助命令，支持群聊和私聊"""

    bot_id, group_id = get_context_info(bot, event)

    is_superuser = await SUPERUSER(bot, event)
    is_private = isinstance(event, PrivateMessageEvent)
    show_ignored = is_superuser and is_private

    menu_plugins = get_help_menu_plugins(
        show_ignored=show_ignored,
        ignored_plugins=plugin_config.ignored_plugins if plugin_config else [],
    )
    args = parse_help_args(event.get_plaintext() or "", plugin_count=len(menu_plugins))

    if len(args) == 0:
        all_rows = await build_help_menu_rows(
            bot_id=bot_id,
            group_id=group_id,
            show_ignored=show_ignored,
        )
        enabled_count = sum(1 for row in all_rows if row.enabled)
        logger.info(
            format_plugin_event(
                "show_menu",
                f"Bot [{bot_id}] showed [{enabled_count}] enabled plugins in group [{group_id or '-'}]",
            )
        )
        await send_plugin_menu_image(
            all_rows,
            show_ignored=show_ignored,
            matcher=matcher,
            group_id=group_id,
            total_plugin_count=len(all_rows),
            total_enabled_count=enabled_count,
        )
        return

    if len(args) > 2:
        logger.info(
            format_plugin_event(
                "show_help_too_long",
                f"Bot [{bot_id}] help query rejected with too many args in group [{group_id or '-'}]",
            )
        )
        await matcher.finish(
            "博士，一次最多说两项（插件 + 功能），例如「牛牛帮助 牛牛复读 不可以」；也可以只发「牛牛帮助 功能关键词」。"
        )
        return

    ignored_plugins = None if show_ignored else (plugin_config.ignored_plugins if plugin_config else [])
    lookup_ignored = plugin_config.ignored_plugins if plugin_config else []

    async def show_plugin_detail_page(plugin_name: str, *, silent_miss: bool = False) -> bool:
        is_disabled = await is_plugin_disabled_for_help_display(
            plugin_name,
            group_id,
            bot_id,
            bot=bot,
            event=event,
        )
        detail_data, issue = build_plugin_detail_data(
            plugin_name,
            plugin_enabled=not is_disabled,
            show_ignored=show_ignored,
        )
        if issue is HelpMarkdownIssue.PLUGIN_NOT_FOUND:
            if silent_miss:
                return False
            logger.info(
                format_plugin_event(
                    "show_plugin_miss",
                    f"Bot [{bot_id}] plugin [{plugin_name}] detail not found in group [{group_id or '-'}]",
                )
            )
            await matcher.finish(f"博士，你说的'{resolved_plugin_display(plugin_name)}'是什么呀？")
            return True
        assert detail_data is not None
        logger.info(
            format_plugin_event(
                "show_plugin",
                f"Bot [{bot_id}] showed plugin [{plugin_name}] details in group [{group_id or '-'}]",
            )
        )
        await send_plugin_detail_image(detail_data, matcher=matcher, group_id=group_id)
        return True

    async def show_function_detail_page(target: CommandHelpTarget) -> bool:
        detail_data, issue = build_function_detail_data(
            target.plugin_name,
            target.func_name,
            show_ignored=show_ignored,
        )
        if issue is not HelpMarkdownIssue.OK or detail_data is None:
            return False
        logger.info(
            format_plugin_event(
                "show_function",
                f"Bot [{bot_id}] showed [{target.plugin_name}.{target.func_name}] details in group [{group_id or '-'}]",
            )
        )
        await send_function_detail_image(detail_data, matcher=matcher, group_id=group_id)
        return True

    async def show_single_identifier(identifier: str, *, silent_miss: bool = False) -> bool:
        plugin_name, error_message = await find_plugin_by_identifier(identifier, ignored_plugins)
        if plugin_name and not error_message:
            plugin_obj = find_plugin(plugin_name)
            plugin_exact = plugin_obj is not None and plugin_match_is_exact(plugin_obj, identifier)
            if not plugin_exact:
                exact_targets = find_command_help_targets(
                    identifier,
                    show_ignored=show_ignored,
                    ignored_plugins=lookup_ignored,
                    exact_only=True,
                )
                if len(exact_targets) == 1:
                    if await show_function_detail_page(exact_targets[0]):
                        return True
                elif len(exact_targets) > 1:
                    logger.info(
                        format_plugin_event(
                            "show_function_ambiguous",
                            f"Bot [{bot_id}] query [{identifier}] matched [{len(exact_targets)}] functions "
                            f"in group [{group_id or '-'}]",
                        )
                    )
                    await matcher.finish(function_candidates_message(identifier, exact_targets))
                    return True
            if await show_plugin_detail_page(plugin_name, silent_miss=silent_miss):
                return True

        targets = find_command_help_targets(
            identifier,
            show_ignored=show_ignored,
            ignored_plugins=lookup_ignored,
        )
        if len(targets) == 1:
            if await show_function_detail_page(targets[0]):
                return True
        elif len(targets) > 1:
            logger.info(
                format_plugin_event(
                    "show_function_ambiguous",
                    f"Bot [{bot_id}] query [{identifier}] matched [{len(targets)}] functions "
                    f"in group [{group_id or '-'}]",
                )
            )
            await matcher.finish(function_candidates_message(identifier, targets))
            return True

        if silent_miss:
            return False

        matches = find_matching_plugins(identifier, menu_plugins)
        if len(matches) > 1:
            logger.info(
                format_plugin_event(
                    "show_plugin_rejected",
                    f"Bot [{bot_id}] query [{identifier}] matched [{len(matches)}] plugins "
                    f"in group [{group_id or '-'}]",
                )
            )
            await matcher.finish(plugin_candidates_message(identifier, matches, menu_plugins))
            return True

        logger.info(
            format_plugin_event(
                "show_function_miss",
                f"Bot [{bot_id}] query [{identifier}] matched no plugin or function in group [{group_id or '-'}]",
            )
        )
        await matcher.finish(help_not_found_message(identifier))
        return True

    if len(args) == 1:
        await show_single_identifier(args[0])
        return

    plugin_identifier, function_identifier = args
    plugin_name, error_message = await find_plugin_by_identifier(plugin_identifier, ignored_plugins)

    if error_message or not plugin_name:
        joined = " ".join(args)
        if await show_single_identifier(joined, silent_miss=True):
            return
        if error_message:
            logger.info(
                format_plugin_event(
                    "show_plugin_rejected",
                    f"Bot [{bot_id}] query [{plugin_identifier}] for [{plugin_name or '-'}] "
                    f"rejected in group [{group_id or '-'}]",
                )
            )
            matches = find_matching_plugins(plugin_identifier, menu_plugins)
            if len(matches) > 1:
                await matcher.finish(plugin_candidates_message(plugin_identifier, matches, menu_plugins))
            else:
                await matcher.finish(error_message)
            return
        logger.info(
            format_plugin_event(
                "show_plugin_miss",
                f"Bot [{bot_id}] query [{plugin_identifier}] matched no plugin in group [{group_id or '-'}]",
            )
        )
        await matcher.finish(help_not_found_message(joined))
        return

    detail_data, issue = build_function_detail_data(
        plugin_name,
        function_identifier,
        show_ignored=show_ignored,
    )
    if issue is HelpMarkdownIssue.OK and detail_data is not None:
        logger.info(
            format_plugin_event(
                "show_function",
                f"Bot [{bot_id}] showed [{plugin_name}.{function_identifier}] details in group [{group_id or '-'}]",
            )
        )
        await send_function_detail_image(detail_data, matcher=matcher, group_id=group_id)
        return

    joined = " ".join(args)
    if await show_single_identifier(joined, silent_miss=True):
        return

    display_name = resolved_plugin_display(plugin_name)
    if issue is HelpMarkdownIssue.PLUGIN_NOT_FOUND:
        logger.info(
            format_plugin_event(
                "show_plugin_miss",
                f"Bot [{bot_id}] plugin [{plugin_name}] detail not found in group [{group_id or '-'}]",
            )
        )
        await matcher.finish(f"博士，你说的'{display_name}'是什么呀？")
        return
    if issue is HelpMarkdownIssue.FUNCTION_NOT_FOUND:
        logger.info(
            format_plugin_event(
                "show_function_miss",
                f"Bot [{bot_id}] function [{function_identifier}] of plugin [{plugin_name}] "
                f"not found in group [{group_id or '-'}]",
            )
        )
        await matcher.finish(
            f"博士，我在'{display_name}'中没有找到「{function_identifier}」这个功能哦。"
            f"可以发「牛牛帮助 {display_name}」看功能列表，再按序号或名称选。"
        )
        return
    if issue is HelpMarkdownIssue.METADATA_MISSING:
        logger.info(
            format_plugin_event(
                "show_function_miss",
                f"Bot [{bot_id}] plugin [{plugin_name}] metadata missing in group [{group_id or '-'}]",
            )
        )
        await matcher.finish(f"博士，'{display_name}'只有这么多信息了")
        return
    await matcher.finish(help_not_found_message(joined))


async def handle_plugin_operation(
    bot: Bot, event: GroupMessageEvent | PrivateMessageEvent, state: T_State, action: str, matcher
):
    """处理插件操作命令，支持群聊和私聊"""
    args: list[str] = list(state.get("toggle_args") or [])
    bot_id, group_id = get_context_info(bot, event)

    is_superuser = await SUPERUSER(bot, event)
    is_private = isinstance(event, PrivateMessageEvent)
    show_ignored = is_superuser and is_private

    plugin_identifier = args[0] if args else ""

    if not plugin_identifier:
        action_name = "开启" if action == "enable" else "关闭"
        command = "牛牛开启" if action == "enable" else "牛牛关闭"
        await matcher.finish(f"博士，请说明要{action_name}哪个功能，例如「{command} 牛牛复读」。")
        return

    from .styles import load_config

    plugin_config = load_config()
    plugin_name, error_message = await find_plugin_by_identifier(
        plugin_identifier,
        None if show_ignored else (plugin_config.ignored_plugins if plugin_config else []),
    )
    if error_message or plugin_name is None:
        await matcher.finish(error_message or f"博士，你说的'{plugin_identifier}'是什么呀？")
        return

    if is_superuser and len(args) > 1:
        if args[1].lower() == "global":
            group_id = None
        elif args[1].isdigit():
            group_id = int(args[1])

    success, message = await toggle_plugin(
        plugin_name, group_id, bot_id, action, is_superuser=is_superuser, operator=event.user_id
    )
    if success:
        logger.info(
            format_plugin_event(
                "enable_plugin" if action == "enable" else "disable_plugin",
                f"Bot [{bot_id}] {action}d plugin [{plugin_name}] in group [{group_id or '-'}] by [{event.user_id}]",
            )
        )
    await matcher.finish(message)
