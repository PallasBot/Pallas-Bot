"""工具结果原文回查与关联图片投递。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nonebot import get_bot

from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.registry import LlmToolSpec, register_tool
from pallas.product.llm.tools.result_store import (
    DEFAULT_READ_RESULT_CHARS,
    MAX_READ_RESULT_CHARS,
    TOOLS_READ_RESULT_NAME,
    TOOLS_SEND_RESULT_IMAGE_NAME,
    chat_scope_for_context,
    claim_result_image_delivery,
    finish_result_image_delivery,
    read_stored_tool_result,
    stored_tool_result,
)

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext

_DELIVERY_UNAVAILABLE_HINT = "当前会话无法直接发送图片，请如实告诉用户，不要用占位符或文字假装图片已发送。"
_DELIVERY_UNCERTAIN_HINT = "图片是否送达尚不确定，请如实说明，不要自动重发。"
_DELIVERY_FAILED_HINT = "图片发送失败，请如实告诉用户，不要假装已发送。"


async def handle_read_result(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    if chat_scope_for_context(context) is None or context is None:
        return {"ok": False, "error": "context_required", "result": None}
    try:
        offset = int(arguments.get("offset") or 0)
        max_chars = int(arguments.get("max_chars") or DEFAULT_READ_RESULT_CHARS)
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid_arguments", "result": None}
    return read_stored_tool_result(
        context.bot_id,
        context.group_id,
        context.user_id,
        str(arguments.get("result_id") or ""),
        keyword=str(arguments.get("keyword") or ""),
        offset=offset,
        max_chars=max_chars,
    )


async def handle_send_result_image(
    arguments: dict[str, Any],
    context: ToolInvokeContext | None = None,
) -> dict[str, Any]:
    if chat_scope_for_context(context) is None or context is None:
        return {"ok": False, "error": "context_required", "result": None, "user_hint": _DELIVERY_UNAVAILABLE_HINT}
    result_id = str(arguments.get("result_id") or "").strip()
    requested_image_id = str(arguments.get("image_id") or "").strip()
    if not result_id:
        return {"ok": False, "error": "result_id_required", "result": None}
    status, ref = claim_result_image_delivery(
        context.bot_id,
        context.group_id,
        context.user_id,
        result_id,
        requested_image_id,
    )
    if status == "not_found":
        record = stored_tool_result(context.bot_id, context.group_id, context.user_id, result_id)
        error = "image_not_found" if record is not None else "result_not_found"
        return {"ok": False, "error": error, "result": None}
    assert ref is not None
    image_id = ref["image_id"]
    if status == "already":
        return {
            "ok": True,
            "error": "",
            "result": {
                "result_id": result_id,
                "image_id": image_id,
                "delivered": False,
                "already_delivered": True,
                "summary": "该图片此前已发送，不要重复发送。",
            },
        }
    if status == "in_progress":
        return {
            "ok": False,
            "error": "image_delivery_in_progress",
            "result": None,
            "user_hint": "图片正在发送，尚未确认送达，不要重复发送。",
        }
    if status == "uncertain":
        return {
            "ok": False,
            "error": "image_delivery_uncertain",
            "result": None,
            "user_hint": _DELIVERY_UNCERTAIN_HINT,
        }
    if context.group_id is None or context.group_id <= 0:
        finish_result_image_delivery(
            context.bot_id, context.group_id, context.user_id, result_id, image_id, success=False
        )
        return {
            "ok": False,
            "error": "image_delivery_unavailable",
            "result": None,
            "user_hint": _DELIVERY_UNAVAILABLE_HINT,
        }
    try:
        bot = get_bot(str(context.bot_id))
    except Exception:
        bot = None
    if bot is None:
        finish_result_image_delivery(
            context.bot_id, context.group_id, context.user_id, result_id, image_id, success=False
        )
        return {
            "ok": False,
            "error": "image_delivery_unavailable",
            "result": None,
            "user_hint": _DELIVERY_UNAVAILABLE_HINT,
        }
    from pallas.core.platform.ai_callback.delivery import send_group_image_url

    delivered: bool | None = None
    try:
        delivered = await send_group_image_url(bot, int(context.group_id), ref["url"], propagate_network_error=True)
    except Exception:  # noqa: BLE001 — once dispatch starts, unknown failures are not safe to retry.
        return {
            "ok": False,
            "error": "image_delivery_uncertain",
            "result": None,
            "user_hint": _DELIVERY_UNCERTAIN_HINT,
        }
    finally:
        finish_result_image_delivery(
            context.bot_id, context.group_id, context.user_id, result_id, image_id, success=delivered
        )
    if not delivered:
        return {
            "ok": False,
            "error": "image_delivery_failed",
            "result": None,
            "user_hint": _DELIVERY_FAILED_HINT,
        }
    return {
        "ok": True,
        "error": "",
        "result": {
            "result_id": result_id,
            "image_id": image_id,
            "delivered": True,
            "already_delivered": False,
        },
    }


def register_result_tools() -> None:
    register_tool(
        LlmToolSpec(
            name=TOOLS_READ_RESULT_NAME,
            description="读取之前被压缩保存的工具结果原文；可按关键词或 offset/max_chars 分段回查。",
            parameters={
                "type": "object",
                "properties": {
                    "result_id": {"type": "string", "minLength": 1, "maxLength": 64},
                    "keyword": {"type": "string", "maxLength": 200},
                    "offset": {"type": "integer", "minimum": 0},
                    "max_chars": {
                        "type": "integer",
                        "minimum": 100,
                        "maximum": MAX_READ_RESULT_CHARS,
                    },
                },
                "required": ["result_id"],
                "additionalProperties": False,
            },
            domains=frozenset({"tools", "meta"}),
            handler=handle_read_result,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
            hints=frozenset({"查看原文", "回查原文", "原始结果", "read_result"}),
            visibility="deferred",
        )
    )
    register_tool(
        LlmToolSpec(
            name=TOOLS_SEND_RESULT_IMAGE_NAME,
            description="把之前工具结果关联的图片发送到当前群聊；每张结果图片只投递一次。",
            parameters={
                "type": "object",
                "properties": {
                    "result_id": {"type": "string", "minLength": 1, "maxLength": 64},
                    "image_id": {"type": "string", "maxLength": 80},
                },
                "required": ["result_id"],
                "additionalProperties": False,
            },
            domains=frozenset({"tools", "media", "meta"}),
            handler=handle_send_result_image,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value}),
            hints=frozenset({"发送图片", "查看原图", "把图发出来", "send_result_image"}),
            visibility="deferred",
        )
    )
