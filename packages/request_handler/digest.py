from datetime import datetime, timedelta

from nonebot import get_driver, logger
from nonebot.adapters.onebot.v11 import Bot

from pallas.core.foundation.config import get_bot_admins

from . import auto
from .config import Config
from .runtime import request_handler_plugin_disabled
from .storage import save_json_file


def superusers() -> set[int]:
    return {int(uid) for uid in get_driver().config.superusers if str(uid).isdigit()}


def summary(key: str, state: dict, rows: list, title: str) -> str:
    lines = [f"【{title}】账号 {key}"]
    for kind, label in (("friend", "好友申请"), ("group", "入群邀请")):
        items = [row for row in rows if row[1] == kind]
        lines.append(f"{label}：通过 {sum(row[2] for row in items)} 条，每日上限 {auto.limit(state, kind)}")
        for stamp, _, ok, detail in items[:20]:
            lines.append(f"{datetime.fromtimestamp(stamp):%m-%d %H:%M} {'✓' if ok else '失败'} {detail[:100]}")
        if len(items) > 20:
            lines.append(f"另有 {len(items) - 20} 条未展开")
    pending = len(auto.pending_friend.get(key, {})) + len(auto.pending_group.get(key, {})) - len(state["queue"])
    lines.append(f"审批失败：{sum(not row[2] for row in rows)} 条｜等待手动处理：{pending} 条")
    if pending:
        lines.append("发送「查看好友申请」或「查看入群申请」处理待办。")
    return "\n".join(lines)


def today(key: str) -> str:
    state = auto.state_for(key)
    rows = [r for r in state.get("results", []) if datetime.fromtimestamp(r[0]).date().isoformat() == state["day"]]
    return summary(key, state, rows, "今日自动审批") if rows else "今天还没有自动审批记录。"


async def deliver(bot: Bot, cfg: Config, now: datetime) -> None:
    if not cfg.request_handler_digest_enabled:
        return
    key = str(bot.self_id)
    state = auto.state_for(key)
    if not state.get("results"):
        return
    cutoff = datetime.strptime(f"{now.date()} {cfg.request_handler_digest_time}", "%Y-%m-%d %H:%M")
    if now < cutoff:
        cutoff -= timedelta(days=1)
    day = cutoff.date().isoformat()
    if state.get("digest_day", "") >= day or state.get("retry_at", 0) > now.timestamp():
        return
    start = (cutoff - timedelta(days=1)).timestamp()
    rows = [r for r in state["results"] if start <= r[0] < cutoff.timestamp()]
    if not rows or await request_handler_plugin_disabled(bot_id=int(key)):
        return
    recipients = set(await get_bot_admins(int(key))) or superusers()
    path = auto.DATA_DIR / f"auto_{key}.json"
    text = summary(key, state, rows, f"自动审批日报 {cutoff:%m-%d %H:%M}")
    for uid in sorted(recipients):
        if state.get("sent", {}).get(str(uid), "") >= day:
            continue
        try:
            await bot.send_private_msg(user_id=uid, message=text)
        except Exception:
            logger.warning("Bot [{}] failed to deliver the approval digest to [{}]", key, uid)
            continue
        state = auto.state_for(key)
        state.setdefault("sent", {})[str(uid)] = day
        save_json_file(path, state)
    state = auto.state_for(key)
    if recipients and all(state.get("sent", {}).get(str(uid)) == day for uid in recipients):
        state["digest_day"] = day
        state.pop("retry_at", None)
    else:
        state["retry_at"] = now.timestamp() + 900
    save_json_file(path, state)
