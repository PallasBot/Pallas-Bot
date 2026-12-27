from __future__ import annotations

from pallas.core.platform.ingress.plugin_command_plaintext import is_plugin_command_plaintext


def repeater_reply_skip_reason(plain_text: str) -> str | None:
    """明显不会接话的消息尽早跳过，并记录明确原因。"""
    plain = (plain_text or "").strip()
    if plain and is_plugin_command_plaintext(plain):
        return "plugin_command"
    if not plain:
        return "no_text"
    if len(plain) < 2:
        return "short_text"
    return None
