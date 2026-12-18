from datetime import datetime
from random import randint
from time import time

from nonebot.adapters.onebot.v11 import Bot

from pallas.core.foundation.config import BotConfig, user_is_bot_admin

from .runtime import (
    DATA_DIR,
    approve_friend_by_uid,
    approve_group_invite_by_gid,
    clear_quick_approve_state,
    notify_admins,
    pending_friend,
    pending_group,
    plugin_config,
    request_handler_plugin_disabled,
    set_last_notified,
)
from .storage import load_json_file, save_json_file
from .texts import APPROVAL_NOTICE_ACTION_HINT, REQUEST_HANDLER_HELP_HINT


def limit(state: dict, kind: str) -> int:
    if kind in state.get("limits", {}):
        return state["limits"][kind]
    cfg = plugin_config()
    return cfg.request_handler_friend_daily_limit if kind == "friend" else cfg.request_handler_group_daily_limit


def pending_flag(key: str, kind: str, target: str) -> str | None:
    if kind == "friend":
        return pending_friend.get(key, {}).get(target)
    return pending_group.get(key, {}).get(target, {}).get("flag")


def state_for(key: str) -> dict:
    path = DATA_DIR / f"auto_{key}.json"
    state = load_json_file(path)
    day = datetime.fromtimestamp(time()).date().isoformat()
    if state.get("day") != day:
        state.update(day=day, friend=0, group=0)
    state["queue"] = [row for row in state.get("queue", []) if row[2] and pending_flag(key, row[0], row[1]) == row[2]]
    return state


def queue_notice(key: str, row: list[str] | None) -> str:
    manual = f"等待手动处理\n{APPROVAL_NOTICE_ACTION_HINT}\n{REQUEST_HANDLER_HELP_HINT}"
    if not row:
        return manual
    state = state_for(key)
    kind = row[0]
    queue = [item for item in state["queue"] if item[0] == kind]
    if row not in queue:
        return manual
    used, maximum = state[kind], limit(state, kind)
    status = "今日自动审批已达上限" if used >= maximum else "自动审批排队中，今日已通过"
    resume = "，明日继续自动审批" if used >= maximum else ""
    return (
        f"{status}（{used}/{maximum}）\n排队：第 {queue.index(row) + 1} 位{resume}\n"
        "如需提前处理，请引用回复「同意」或「拒绝」。"
    )


def record(key: str, kind: str, ok: bool, detail: str) -> None:
    state = state_for(key)
    now = time()
    rows = state.setdefault("results", [])
    rows.append([now, kind, ok, detail])
    state["results"] = [row for row in rows if row[0] >= now - 2 * 86400]
    save_json_file(DATA_DIR / f"auto_{key}.json", state)


async def manual_notice(bot: Bot, kind: str, target: str, reason: str) -> None:
    if await request_handler_plugin_disabled(bot_id=int(bot.self_id)):
        return
    label = "好友申请" if kind == "friend" else "入群邀请"
    text = f"【{label}】{target}\n{reason}\n请查看{'好友' if kind == 'friend' else '入群'}申请并手动处理。"
    if await notify_admins(bot, text, kind=kind, target_id=target):
        set_last_notified(str(bot.self_id), kind, target)


async def set_limit(bot: Bot, kind: str, value: int | None) -> int:
    key = str(bot.self_id)
    state = state_for(key)
    limits = state.setdefault("limits", {})
    if value is None:
        limits.pop(kind, None)
    else:
        limits[kind] = value
    maximum = limit(state, kind)
    excess = [row for row in state["queue"] if row[0] == kind] if maximum == 0 else []
    state["queue"] = [row for row in state["queue"] if row not in excess]
    save_json_file(DATA_DIR / f"auto_{key}.json", state)
    for _, target, _ in excess:
        await manual_notice(bot, kind, target, "每日上限已设为 0，申请已转为手动处理。")
    return maximum


def enqueue(key: str, kind: str, target: str, flag: str) -> bool:
    state = state_for(key)
    queue = state["queue"]
    if not flag or flag != pending_flag(key, kind, target):
        return False
    if [kind, target, flag] in queue:
        return True
    if limit(state, kind) == 0:
        return False
    if not queue:
        state["due"] = time() + randint(120, 600)
    queue.append([kind, target, flag])
    save_json_file(DATA_DIR / f"auto_{key}.json", state)
    return True


async def owner_invite(key: str, kind: str, target: str) -> bool:
    if kind != "group":
        return False
    req = pending_group.get(key, {}).get(target) or {}
    uid = req.get("user_id")
    return uid is not None and await user_is_bot_admin(int(key), int(uid))


async def enabled(key: str, kind: str, target: str) -> bool:
    config = BotConfig(int(key))
    if kind == "friend":
        return await config.auto_accept_friend()
    return await config.auto_accept_group() or await owner_invite(key, kind, target)


async def process(bot: Bot) -> None:
    key = str(bot.self_id)
    path = DATA_DIR / f"auto_{key}.json"
    state = state_for(key)
    if not state["queue"] or state["due"] > time():
        return
    row = None
    for candidate in state["queue"]:
        if (
            limit(state, candidate[0]) == 0
            or state[candidate[0]] < limit(state, candidate[0])
            or await owner_invite(key, candidate[0], candidate[1])
        ):
            row = candidate
            break
    if row is None:
        return
    kind, target, flag = row[0], row[1], row[2]
    exempt = await owner_invite(key, kind, target)
    active = await enabled(key, kind, target)
    # 等待权限查询时可能收到新申请。
    state = state_for(key)
    if row not in state["queue"]:
        return
    if active and not exempt and limit(state, kind) > 0 and state[kind] >= limit(state, kind):
        return
    state["queue"].remove(row)
    if not active or (limit(state, kind) == 0 and not exempt):
        save_json_file(path, state)
        await manual_notice(bot, kind, target, "自动同意已关闭或今日名额已用完。")
        return
    if not exempt:
        state[kind] += 1
    state["due"] = time() + randint(120, 600)
    save_json_file(path, state)
    approve = approve_friend_by_uid if kind == "friend" else approve_group_invite_by_gid
    ok, message = await approve(bot, key, target)
    record(key, kind, ok, message if ok else f"{target}：{message}")
    if ok:
        clear_quick_approve_state(key, kind, target)
    else:
        latest = state_for(key)
        if not exempt and latest["day"] == state["day"]:
            latest[kind] -= 1
            save_json_file(path, latest)
        if pending_flag(key, kind, target) == flag:
            await manual_notice(bot, kind, target, "自动同意未成功。")
