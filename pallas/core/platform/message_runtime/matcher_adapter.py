from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import nonebot.message as nb_message

from pallas.core.platform.ingress.route_index import matcher_module_key

if TYPE_CHECKING:
    from collections.abc import Callable

    from nonebot.adapters import Bot, Event


@dataclass(frozen=True, slots=True)
class MatcherDispatchResult:
    selected_matcher_modules: tuple[str, ...]
    acquired_matcher_modules: tuple[str, ...]
    total_selected: int
    total_considered: int
    matchers_run: int
    any_matcher_executed: bool


def accepts_event(matcher: type, event: Event) -> bool:
    hint = getattr(matcher, "__pallas_event_prefilter__", None)
    if hint is None or getattr(matcher, "expire_time", None):
        return True
    try:
        return hint(event) is not False
    except Exception:
        return True  # 非标准事件仍交给完整规则检查。


def accepts_notice(matcher: type, notice: str) -> bool:
    if getattr(matcher, "expire_time", None):
        return True
    kinds = getattr(matcher, "__pallas_notice_types__", None)
    if isinstance(kinds, tuple) and kinds:
        return notice in kinds
    if getattr(matcher, "type", None) != "":
        return True
    rule = plain_alconna_rule(matcher)
    extensions = getattr(getattr(rule, "executor", None), "extensions", None)
    # 自定义扩展可以把通知转换成命令消息，未知扩展也保留原检查。
    return not isinstance(extensions, list) or any(
        type(ext).__module__ != "nonebot_plugin_alconna.extension" or type(ext).__name__ != "DefaultExtension"
        for ext in extensions
    )


def plain_alconna_rule(matcher: type) -> Any | None:
    """仅识别无附加检查的常驻标准 Alconna 命令。"""
    if getattr(matcher, "expire_time", None) or getattr(getattr(matcher, "permission", None), "checkers", None):
        return None
    checks = getattr(getattr(matcher, "rule", None), "checkers", None)
    if not isinstance(checks, (set, frozenset)) or len(checks) != 1:
        return None
    call = getattr(next(iter(checks)), "call", None)
    cls = type(call)
    if (
        cls.__module__ == "nonebot_plugin_alconna.rule"
        and cls.__name__ == "AlconnaRule"
        and not getattr(getattr(call, "before_rules", None), "checkers", True)
    ):
        return call
    return None


class MatcherAdapter:
    """Runs the matcher loop with the ingress-owned execution state."""

    def __init__(self, *, batch_size: Callable[[], int], threshold: Callable[[], int]) -> None:
        self._batch_size = batch_size
        self._threshold = threshold

    async def execute(
        self,
        *,
        bot: Bot,
        event: Event,
        state: dict[Any, Any],
        stack: Any,
        dependency_cache: dict[Any, Any],
        command_traffic: bool,
        llm_command: dict[str, Any] | None,
        chat_degraded: bool,
        direct_matcher_exclude_modules: frozenset[str],
        matcher_pools: dict[int, list[type]],
        matcher_checker: Callable[..., Any],
        select_matchers: Callable[[list[type]], list[type]],
        signal_overload: Callable[[float], None] | None,
    ) -> MatcherDispatchResult:
        total_selected = 0
        total_considered = 0
        matchers_run = 0
        any_matcher_executed = False
        selected_matcher_modules: list[str] = []
        acquired_matcher_modules: list[str] = []
        break_flag = False
        batch_size = None
        threshold = None

        async def run_selected_matcher(matcher: type) -> None:
            nonlocal any_matcher_executed, matchers_run
            result = await matcher_checker(
                matcher,
                bot,
                event,
                state.copy(),
                stack,
                dependency_cache,
                command_traffic=command_traffic,
                synthetic_llm_command=llm_command is not None,
                hard_speak_trigger=bool(
                    matcher_module_key(matcher) == "llm_chat"
                    and (getattr(event, "to_me", False) or getattr(event, "_pallas_llm_alias_hard_trigger", False))
                ),
            )
            if result.acquired:
                matchers_run += 1
                any_matcher_executed = True
                acquired_matcher_modules.append(str(getattr(matcher, "plugin_name", "") or "<unknown>"))

        event_type = event.get_type() if hasattr(event, "get_type") else None
        notice = getattr(event, "notice_type", None) if event_type == "notice" else None
        for priority in sorted(matcher_pools.keys()):
            if break_flag:
                break
            if not (priority_matchers := matcher_pools[priority]):
                continue

            # 有过期时间的响应器仍由 NoneBot 检查并销毁。
            eligible = priority_matchers
            if event_type:
                eligible = [
                    item
                    for item in priority_matchers
                    if not (kind := getattr(item, "type", None))
                    or kind == event_type
                    or getattr(item, "expire_time", None)
                ]
            if isinstance(notice, str) and notice:
                eligible = [item for item in eligible if accepts_notice(item, notice)]
            elif event_type == "meta_event":
                eligible = [item for item in eligible if plain_alconna_rule(item) is None]
            selected = [item for item in select_matchers(eligible) if accepts_event(item, event)]
            if llm_command is not None:
                selected = [item for item in selected if matcher_module_key(item) in llm_command["route_modules"]]
            elif chat_degraded:
                selected = [
                    item for item in selected if matcher_module_key(item) in frozenset({"repeater", "llm_chat"})
                ]
            if direct_matcher_exclude_modules:
                selected = [item for item in selected if matcher_module_key(item) not in direct_matcher_exclude_modules]
            if not selected:
                continue

            selected_matcher_modules.extend(str(getattr(item, "plugin_name", "") or "<unknown>") for item in selected)
            total_considered += len(priority_matchers)
            total_selected += len(selected)
            # 通知即使带群号也会全量匹配，只有经过群消息路由筛选的事件才统计候选压力。
            if batch_size is None:
                batch_size = self._batch_size()
                if signal_overload is not None:
                    threshold = self._threshold()
            if signal_overload is not None and threshold is not None and total_selected > threshold:
                signal_overload(3.0)
                threshold = None

            try:
                for start in range(0, len(selected), batch_size):
                    async with nb_message.anyio.create_task_group() as task_group:
                        for matcher in selected[start : start + batch_size]:
                            task_group.start_soon(nb_message.run_coro_with_shield, run_selected_matcher(matcher))
            except* nb_message.StopPropagation:
                break_flag = True
                nb_message.logger.debug("Stop event propagation")
            except* Exception:
                nb_message.logger.exception("Matcher checks failed at priority [{}]", priority)

        return MatcherDispatchResult(
            selected_matcher_modules=tuple(selected_matcher_modules),
            acquired_matcher_modules=tuple(acquired_matcher_modules),
            total_selected=total_selected,
            total_considered=total_considered,
            matchers_run=matchers_run,
            any_matcher_executed=any_matcher_executed,
        )
