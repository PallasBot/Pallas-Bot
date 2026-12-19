"""群聊连续消息共用一次普通接话抽样。"""

from __future__ import annotations

import time
from dataclasses import dataclass

from pallas.core.foundation.config.repo_settings import repo_env_raw_value

_DEFAULT_IDLE_SEC = 1.5


@dataclass
class _GroupAmbientBuf:
    last_mono: float
    first_message_id: int
    retry_user_id: int | None = None


_BUFFERS: dict[tuple[int, int], _GroupAmbientBuf] = {}


def ambient_turn_window_enabled() -> bool:
    raw = repo_env_raw_value("PALLAS_LLM_AMBIENT_TURN_WINDOW")
    if raw is None:
        return True
    text = str(raw).strip().lower()
    if text in ("0", "false", "no", "off"):
        return False
    return True


def ambient_turn_idle_sec() -> float:
    raw = repo_env_raw_value("PALLAS_LLM_AMBIENT_TURN_IDLE_SEC")
    if raw is None:
        return _DEFAULT_IDLE_SEC
    try:
        return max(0.2, float(str(raw).strip()))
    except ValueError:
        return _DEFAULT_IDLE_SEC


def clear_ambient_turn_buffers_for_tests() -> None:
    _BUFFERS.clear()


def note_unscored_ambient(bot_id: int, group_id: int | None, user_id: int, message_id: int) -> None:
    """首句未达到抽样分数，允许同一人补全一次；迟到的结果不能重开新窗。"""
    buf = _BUFFERS.get((bot_id, group_id)) if group_id else None
    if buf and message_id and buf.first_message_id == message_id:
        buf.retry_user_id = user_id
        buf.first_message_id = 0


def note_ambient_turn_and_should_flush(
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    text: str,
    message_id: int = 0,
    force: bool = False,
) -> tuple[bool, str]:
    """ambient 是否应进入 speak 评估。

    ``force=True``（@ / mention / followup）立即放行。
    首句未抽样时，仅允许本人补充的开放提问或成果分享进入评估。
    """
    body = (text or "").strip()
    if force or group_id is None or not ambient_turn_window_enabled():
        return True, body

    key = (int(bot_id), int(group_id))
    now = time.monotonic()
    idle = ambient_turn_idle_sec()
    buf = _BUFFERS.get(key)
    if buf is None or (now - buf.last_mono) >= idle:
        _BUFFERS[key] = _GroupAmbientBuf(now, message_id)
        return True, body
    buf.last_mono = now
    if buf.retry_user_id == user_id:
        from pallas.product.llm.reply_necessity import looks_like_open_group_question, looks_like_shared_achievement

        if looks_like_open_group_question(body) or looks_like_shared_achievement(body):
            buf.retry_user_id = None
            return True, body
    return False, ""
