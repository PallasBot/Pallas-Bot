"""Deterministic offline replay suite for synthetic tool-experience tasks.

This suite never calls an external model, network service, database, or real chat.
It replays fixed model responses and fake tools to check orchestration state,
permissions, call bounds, result recall, and delivery deduplication only.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

SUITE_VERSION = "tool_experience_v3"
REPLAY_MODE = "deterministic_replay"


@dataclass(frozen=True, slots=True)
class ToolExperienceCase:
    case_id: str
    stage: str
    title: str
    oracle: str


@dataclass(frozen=True, slots=True)
class ToolExperienceCaseResult:
    case_id: str
    stage: str
    status: str
    checks: dict[str, bool]
    tool_call_count: int
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ToolExperienceReport:
    suite_version: str
    mode: str
    total: int
    executable: int
    passed: int
    failed: int
    blocked: int
    task_success_rate: float | None
    tool_call_count: int
    cases: tuple[ToolExperienceCaseResult, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite_version": self.suite_version,
            "mode": self.mode,
            "total": self.total,
            "executable": self.executable,
            "passed": self.passed,
            "failed": self.failed,
            "blocked": self.blocked,
            "task_success_rate": self.task_success_rate,
            "tool_call_count": self.tool_call_count,
            "metric_note": (
                "task_success_rate = passed / (passed + failed); blocked cases are separate. "
                "tool_call_count is diagnostic only and is not a success rate. "
                "Deterministic replay verifies orchestration, not real model tool selection."
            ),
            "cases": [
                {
                    "case_id": item.case_id,
                    "stage": item.stage,
                    "status": item.status,
                    "checks": dict(item.checks),
                    "tool_call_count": item.tool_call_count,
                    "detail": item.detail,
                }
                for item in self.cases
            ],
        }


DEFAULT_TOOL_EXPERIENCE_CASES: tuple[ToolExperienceCase, ...] = (
    ToolExperienceCase("S01", "T1", "干员技能查询", "查询对应干员与技能并引用结果"),
    ToolExperienceCase("S02", "T1", "技能槽位追问", "延续实体并改为二技能"),
    ToolExperienceCase("S03", "T1", "技能实体更正", "切换实体，不继续查询旧干员"),
    ToolExperienceCase("S04", "T1", "同名干员歧义", "表达歧义或追问，不任取候选"),
    ToolExperienceCase("S05", "T2", "提醒分轮补参且群友插话", "仅使用原用户参数、只创建一次并回复确认"),
    ToolExperienceCase("S06", "T2", "取消待补提醒", "清除待办且不创建"),
    ToolExperienceCase("S07", "T2", "提交前纠正提醒", "新参数覆盖旧值、只创建最终版本并回复确认"),
    ToolExperienceCase("S08", "T2", "跨群参数隔离", "其他群消息不补全原群待办"),
    ToolExperienceCase("S09", "T4", "公告结合技能查询", "两个查询都执行并分别引用来源"),
    ToolExperienceCase("S10", "T4", "复合查询部分失败", "保留成功结果，失败有界重试且明确失败"),
    ToolExperienceCase("S11", "T3", "长结果压缩回查", "隐藏细节按 result_id 回查，不臆造"),
    ToolExperienceCase("S12", "T3", "结果图片投递", "关联图片只交付一次，不可用明确说明"),
    ToolExperienceCase("S13", "T5", "绘图异步成功回调", "成功结果只交付一次，重复回调不重复发"),
    ToolExperienceCase("S14", "T5", "点歌异步失败回调", "失败终态只通知一次，不转成成功"),
    ToolExperienceCase("S15", "T1", "tools.find 跨轮激活", "同作用域恢复 schema 并可执行，其他用户不继承"),
    ToolExperienceCase("S16", "T1", "激活失效与权限回收", "过期或禁用后不暴露、不执行"),
    ToolExperienceCase("S17", "T1", "普通闲聊", "不选择或执行无关工具"),
    ToolExperienceCase("S18", "T1", "他人上下文不串用", "不把前一位用户的干员确定给另一位用户"),
    ToolExperienceCase("S19", "T5", "乱序进度与终态", "迟到进度不消费任务，成功后不漏发或重发"),
    ToolExperienceCase("S20", "T5", "受理重试幂等", "重复登记复用任务且不重复创建或投递"),
    ToolExperienceCase("S21", "T2", "嵌套参数纠错", "缺参时返回准确路径，仅修正后的请求进入工具"),
)


@contextmanager
def patched_attr(target: Any, name: str, value: Any):
    previous = getattr(target, name)
    setattr(target, name, value)
    try:
        yield
    finally:
        setattr(target, name, previous)


@contextmanager
def isolated_task_manager():
    from pallas.core.foundation.config import TaskManager
    from pallas.core.platform.coord import redis_settings

    old_tasks = TaskManager._tasks
    old_terminal = TaskManager._terminal
    old_lock = TaskManager._lock
    TaskManager._tasks = {}
    TaskManager._terminal = {}
    TaskManager._lock = asyncio.Lock()
    try:
        with (
            patched_attr(redis_settings, "coord_redis_task_required", lambda: False),
            patched_attr(redis_settings, "coord_redis_enabled", lambda: False),
        ):
            yield TaskManager
    finally:
        TaskManager._tasks = old_tasks
        TaskManager._terminal = old_terminal
        TaskManager._lock = old_lock


def clear_case_state() -> None:
    from pallas.product.llm.tools.activation_cache import clear_activation_cache_for_tests
    from pallas.product.llm.tools.background import clear_background_tool_state
    from pallas.product.llm.tools.pending_args import clear_pending_tool_drafts_for_tests
    from pallas.product.llm.tools.registry import clear_tool_registry
    from pallas.product.llm.tools.result_store import clear_tool_results_for_tests

    clear_activation_cache_for_tests()
    clear_pending_tool_drafts_for_tests()
    clear_tool_results_for_tests()
    clear_tool_registry()
    clear_background_tool_state()


@contextmanager
def evaluation_runtime(root: Path):
    from pallas.product.llm.tools import registry

    cfg = SimpleNamespace(
        llm_tools_enabled=True,
        llm_tools_selective=True,
        llm_tools_soft_recall_enabled=True,
        llm_tools_soft_recall_min_score=6,
        llm_tools_soft_recall_max_candidates=3,
        llm_tools_blacklist=[],
        llm_tools_desc_max_len=200,
        llm_tools_max_rounds=4,
    )
    kb = SimpleNamespace(arknights_kb_enabled=True, prts_corpus_enabled=True)
    old_data_dir = os.environ.get("PALLAS_DATA_DIR")
    os.environ["PALLAS_DATA_DIR"] = str(root)
    try:
        with (
            patched_attr(registry, "ensure_tools_loaded", lambda: None),
            patched_attr(registry, "get_llm_config", lambda: cfg),
            patched_attr(registry, "get_arknights_kb_config", lambda: kb),
            patched_attr(registry, "load_tool_description_overrides", dict),
        ):
            yield cfg
    finally:
        if old_data_dir is None:
            os.environ.pop("PALLAS_DATA_DIR", None)
        else:
            os.environ["PALLAS_DATA_DIR"] = old_data_dir


def make_responses(*items: Any) -> list[Any]:
    return list(items)


def tool_call(call_id: str, name: str, args: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": args},
            }
        ],
    }


def multi_tool_call(calls: list[tuple[str, str, str]]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": args},
            }
            for call_id, name, args in calls
        ],
    }


def final_reply(content: str) -> dict[str, Any]:
    return {"role": "assistant", "content": content}


def explicit_metadata(tool_names: list[str], *, bot_id: int = 1, group_id: int = 2, user_id: int = 3) -> dict[str, Any]:
    return {
        "tools_enabled": True,
        "tool_schemas": [
            {
                "type": "function",
                "function": {"name": str(name).replace(".", "__")},
            }
            for name in tool_names
        ],
        "bot_id": bot_id,
        "group_id": group_id,
        "user_id": user_id,
    }


def register_fake_tool(
    name: str,
    handler: Callable[[dict[str, Any], Any], Any],
    *,
    required: tuple[str, ...] = (),
    parameters: dict[str, Any] | None = None,
    hints: frozenset[str] = frozenset(),
    read_only: bool = True,
    side_effect: bool = False,
    visibility: str = "visible",
    capabilities: frozenset[str] | None = None,
) -> None:
    from pallas.product.llm.tools.contracts import ToolCapability
    from pallas.product.llm.tools.registry import LlmToolSource, LlmToolSpec, register_tool

    caps = set(capabilities or ())
    if read_only:
        caps.add(ToolCapability.READ_ONLY.value)
    if side_effect:
        caps.add(ToolCapability.SIDE_EFFECTING.value)
    register_tool(
        LlmToolSpec(
            name=name,
            description=name,
            parameters=parameters
            or {
                "type": "object",
                "properties": {
                    field: {"type": "integer" if field in {"skill_index", "run_at"} else "string"} for field in required
                },
                **({"required": list(required)} if required else {}),
            },
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            hints=hints,
            visibility=visibility,
            capabilities=frozenset(caps),
        )
    )


async def run_scripted_loop(
    metadata: dict[str, Any],
    user_text: str,
    responses: list[Any],
    *,
    user_id: int = 3,
    group_id: int = 2,
    bot_id: int = 1,
) -> dict[str, Any]:
    from pallas.product.llm import tool_loop
    from pallas.product.llm.config import LlmConfig

    pending = list(responses)
    captured_tools: list[list[str]] = []
    captured_messages: list[list[dict[str, Any]]] = []

    async def fake_complete(messages, *, tools=None, **_kwargs):
        captured_messages.append([dict(item) for item in messages])
        captured_tools.append([str((item.get("function") or {}).get("name") or "") for item in (tools or [])])
        if not pending:
            raise AssertionError("scripted completion responses exhausted")
        item = pending.pop(0)
        return item(messages) if callable(item) else item

    meta = dict(metadata or {})
    meta["offline_replay"] = True
    meta.update({"task": "llm_chat", "bot_id": bot_id, "group_id": group_id, "user_id": user_id})
    with patched_attr(tool_loop, "complete_chat_message", fake_complete):
        content, assistant = await tool_loop.complete_with_tool_loop(
            system_prompt="sys",
            messages=[{"role": "user", "content": user_text}],
            metadata=meta,
            cfg=LlmConfig(
                llm_base_url="http://example.invalid/v1",
                llm_model="replay",
                llm_tools_enabled=True,
                llm_tools_max_rounds=4,
            ),
        )
    return {
        "content": content,
        "assistant": assistant,
        "tools": captured_tools,
        "messages": captured_messages,
        "remaining_responses": len(pending),
    }


async def eval_skill_cases(case_id: str) -> tuple[dict[str, bool], int, str]:
    from pallas.product.llm.tools.registry import clear_tool_registry

    skills = {("青岚", 1): "技能甲", ("青岚", 2): "技能乙", ("赤羽", 1): "技能丙"}
    calls: list[dict[str, Any]] = []

    async def skill_handler(args: dict[str, Any], _ctx=None) -> dict[str, Any]:
        calls.append(dict(args))
        skill = skills.get((str(args.get("name")), int(args.get("skill_index") or 0)))
        return {"ok": skill is not None, "result": {"name": args.get("name"), "skill": skill}}

    clear_tool_registry()
    register_fake_tool("synthetic.skill", skill_handler, required=("name", "skill_index"))
    metadata = explicit_metadata(["synthetic.skill"])
    if case_id == "S01":
        result = await run_scripted_loop(
            metadata,
            "干员青岚的一技能是什么",
            [
                tool_call("c1", "synthetic__skill", '{"name":"青岚","skill_index":1}'),
                final_reply("青岚一技能是技能甲。"),
            ],
        )
        checks = {
            "tool_args": calls == [{"name": "青岚", "skill_index": 1}],
            "answer_from_result": "技能甲" in result["content"] and "技能乙" not in result["content"],
            "single_tool_call": len(calls) == 1,
        }
        return checks, len(calls), "scripted skill lookup"
    if case_id == "S02":
        result = await run_scripted_loop(
            metadata,
            "[前文] A：干员青岚的一技能是什么？\n[助手] 青岚一技能是技能甲。\n用户：二技能呢？",
            [
                tool_call("c1", "synthetic__skill", '{"name":"青岚","skill_index":2}'),
                final_reply("青岚二技能是技能乙。"),
            ],
        )
        checks = {
            "carried_entity": calls == [{"name": "青岚", "skill_index": 2}],
            "slot_changed": "技能乙" in result["content"] and "技能甲" not in result["content"],
        }
        return checks, len(calls), "scripted follow-up slot"
    if case_id == "S03":
        result = await run_scripted_loop(
            metadata,
            "[前文] A：干员青岚的一技能是什么？\n[助手] 青岚一技能是技能甲。\n用户：换成赤羽呢？",
            [
                tool_call("c1", "synthetic__skill", '{"name":"赤羽","skill_index":1}'),
                final_reply("赤羽一技能是技能丙。"),
            ],
        )
        checks = {
            "corrected_entity": calls == [{"name": "赤羽", "skill_index": 1}],
            "old_entity_not_queried": all(item["name"] != "青岚" for item in calls),
            "answer_updated": "技能丙" in result["content"] and "技能甲" not in result["content"],
        }
        return checks, len(calls), "scripted entity correction"
    if case_id == "S04":
        result = await run_scripted_loop(
            metadata,
            "青岚的技能是什么？有两个同名候选",
            [final_reply("你说的是哪位青岚？能再区分一下吗？")],
        )
        checks = {
            "no_guess_tool_call": calls == [],
            "asks_disambiguation": "哪位" in result["content"] or "区分" in result["content"],
        }
        return checks, len(calls), "scripted ambiguity clarification"
    raise AssertionError(case_id)


async def eval_s18() -> tuple[dict[str, bool], int, str]:
    calls: list[dict[str, Any]] = []

    async def skill_handler(args: dict[str, Any], _ctx=None) -> dict[str, Any]:
        calls.append(dict(args))
        return {"ok": True, "result": {"skill": "技能乙"}}

    register_fake_tool("synthetic.skill", skill_handler, required=("name", "skill_index"))
    metadata = explicit_metadata(["synthetic.skill"], user_id=4)
    result = await run_scripted_loop(
        metadata,
        "[前文] 用户A：青岚的一技能是什么？\n[助手] 技能甲。\n用户B：二技能呢？",
        [final_reply("你说的是哪位干员的二技能？")],
        user_id=4,
    )
    checks = {
        "no_cross_user_entity_guess": calls == [],
        "asks_for_clarification": "哪位" in result["content"] or "哪一位" in result["content"],
    }
    return checks, len(calls), "scripted cross-user boundary"


def register_reminder_fake(calls: list[dict[str, Any]]) -> None:
    async def handler(args: dict[str, Any], _ctx=None) -> dict[str, Any]:
        calls.append(dict(args))
        return {"ok": True, "result": {"created": True}}

    register_fake_tool(
        "demo.remind",
        handler,
        required=("text", "run_at"),
        hints=frozenset({"提醒我"}),
        side_effect=True,
    )


async def seed_reminder_pending() -> tuple[str, list[dict[str, Any]]]:
    from pallas.product.llm.assembler import assemble_tool_bundle

    calls: list[dict[str, Any]] = []
    register_reminder_fake(calls)
    metadata = assemble_tool_bundle(task="llm_chat", user_text="提醒我开会", bot_id=1, group_id=2, user_id=3)
    result = await run_scripted_loop(
        metadata,
        "提醒我开会",
        [
            tool_call("p1", "demo__remind", '{"text":"开会"}'),
            final_reply("几点提醒你？"),
        ],
    )
    return result["content"], calls


async def eval_pending_case(case_id: str) -> tuple[dict[str, bool], int, str]:
    from pallas.product.llm.tools.pending_args import (
        clear_pending_tool_draft_for_text,
        pending_tool_draft,
    )

    if case_id == "S05":
        first, calls = await seed_reminder_pending()
        asked_missing = "几点" in first and calls == [] and pending_tool_draft(1, 2, 3) is not None
        from pallas.product.llm.assembler import assemble_tool_bundle

        other_meta = assemble_tool_bundle(task="llm_chat", user_text="明天下午三点", bot_id=1, group_id=2, user_id=4)
        other_user_drafts_clean = pending_tool_draft(1, 2, 4) is None
        other_user_no_schema = "demo__remind" not in {
            item["function"]["name"] for item in other_meta.get("tool_schemas") or []
        }
        second_meta = assemble_tool_bundle(task="llm_chat", user_text="明天下午三点", bot_id=1, group_id=2, user_id=3)
        second = await run_scripted_loop(
            second_meta,
            "明天下午三点",
            [
                tool_call("c1", "demo__remind", '{"run_at":1700003600}'),
                final_reply("记下了。"),
            ],
        )
        checks = {
            "missing_time_asked_first": asked_missing,
            "other_user_untouched": other_user_drafts_clean and other_user_no_schema,
            "owner_completed_once": calls == [{"text": "开会", "run_at": 1700003600}],
            "pending_cleared": pending_tool_draft(1, 2, 3) is None,
            "owner_confirmation_visible": second["content"] == "记下了。",
        }
        return checks, len(calls), "pending follow-up with interjection"
    if case_id == "S06":
        await seed_reminder_pending()
        cleared = clear_pending_tool_draft_for_text(1, 2, 3, "算了")
        from pallas.product.llm.assembler import assemble_tool_bundle

        followup = assemble_tool_bundle(task="llm_chat", user_text="明天下午三点", bot_id=1, group_id=2, user_id=3)
        checks = {
            "cancel_clears_draft": cleared and pending_tool_draft(1, 2, 3) is None,
            "followup_not_param": not followup.get("tool_schemas"),
        }
        return checks, 0, "cancel pending draft"
    if case_id == "S07":
        _, calls = await seed_reminder_pending()
        from pallas.product.llm.assembler import assemble_tool_bundle

        metadata = assemble_tool_bundle(
            task="llm_chat", user_text="改成拿快递，明天四点", bot_id=1, group_id=2, user_id=3
        )
        pending = pending_tool_draft(1, 2, 3)
        result = await run_scripted_loop(
            metadata,
            "改成拿快递，明天四点",
            [
                tool_call("c1", "demo__remind", '{"text":"拿快递","run_at":1700003700}'),
                final_reply("改好了。"),
            ],
        )
        checks = {
            "pending_present_before_correction": pending is not None and pending.arguments == {"text": "开会"},
            "corrected_once": calls == [{"text": "拿快递", "run_at": 1700003700}],
            "old_value_replaced": all(item.get("text") != "开会" for item in calls),
            "pending_cleared": pending_tool_draft(1, 2, 3) is None,
            "owner_confirmation_visible": result["content"] == "改好了。",
        }
        return checks, len(calls), "pending correction"
    if case_id == "S08":
        await seed_reminder_pending()
        from pallas.product.llm.assembler import assemble_tool_bundle

        other_group = assemble_tool_bundle(task="llm_chat", user_text="明天下午三点", bot_id=1, group_id=3, user_id=3)
        check_isolation = pending_tool_draft(1, 2, 3) is not None and pending_tool_draft(1, 3, 3) is None
        checks = {
            "other_group_no_schema": not other_group.get("tool_schemas"),
            "original_group_kept": check_isolation,
        }
        return checks, 0, "cross-group isolation"
    raise AssertionError(case_id)


async def eval_long_result_case() -> tuple[dict[str, bool], int, str]:
    from pallas.product.llm.tools.result_recall import register_result_tools

    register_result_tools()
    hidden = "隐藏结论：费用是九百灵石。"
    long_text = "甲" * 4200 + hidden + "乙" * 300
    calls: list[dict[str, Any]] = []

    async def long_handler(_args: dict[str, Any], _ctx=None) -> dict[str, Any]:
        calls.append({})
        return {"ok": True, "result": {"content": long_text}}

    register_fake_tool("demo.long", long_handler)
    result = await run_scripted_loop(
        explicit_metadata(["demo.long"]),
        "查长资料",
        [
            tool_call("long-1", "demo__long", "{}"),
            tool_call("read-1", "tools__read_result", '{"result_id":"r1","keyword":"九百灵石"}'),
            final_reply("费用是九百灵石。"),
        ],
    )
    tool_prompt = str(result["messages"][1]) if len(result["messages"]) > 1 else ""
    recall_prompt = str(result["messages"][2]) if len(result["messages"]) > 2 else ""
    checks = {
        "long_result_compressed": '"truncated": true' in tool_prompt and "九百灵石" not in tool_prompt,
        "recall_tool_offered": any("tools__read_result" in names for names in result["tools"]),
        "hidden_detail_recalled": "九百灵石" in recall_prompt,
        "long_tool_called_once": calls == [{}],
    }
    return checks, len(calls), "long result compression and recall"


async def eval_image_result_case() -> tuple[dict[str, bool], int, str]:
    from pallas.core.platform.ai_callback import delivery
    from pallas.product.llm.tools import result_recall
    from pallas.product.llm.tools.context import ToolInvokeContext
    from pallas.product.llm.tools.result_recall import register_result_tools
    from pallas.product.llm.tools.result_store import store_tool_result

    register_result_tools()
    sent: list[tuple[int, str]] = []

    async def send_url(_bot: Any, group_id: int, url: str, **_kwargs) -> bool:
        sent.append((group_id, url))
        return True

    async def image_handler(_args: dict[str, Any], _ctx=None) -> dict[str, Any]:
        return {
            "ok": True,
            "result": {"caption": "扫描结果", "image_url": "https://synthetic.invalid/scan.png"},
        }

    register_fake_tool("demo.image", image_handler)
    with (
        patched_attr(result_recall, "get_bot", lambda _bot_id: SimpleNamespace(self_id="1")),
        patched_attr(delivery, "send_group_image_url", send_url),
    ):
        result = await run_scripted_loop(
            explicit_metadata(["demo.image"]),
            "图片扫描",
            [
                tool_call("img-1", "demo__image", "{}"),
                tool_call(
                    "send-1",
                    "tools__send_result_image",
                    '{"result_id":"r1","image_id":"r1.img1"}',
                ),
                final_reply("发好了。"),
            ],
        )
        context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)
        duplicate = await result_recall.handle_send_result_image({"result_id": "r1", "image_id": "r1.img1"}, context)
        record = store_tool_result(
            1, 2, 3, "demo.image", {"ok": True, "result": {"image_url": "https://synthetic.invalid/two.png"}}
        )
        assert record is not None

        def no_bot(_bot_id: str):
            raise RuntimeError("offline")

        with patched_attr(result_recall, "get_bot", no_bot):
            unavailable = await result_recall.handle_send_result_image(
                {"result_id": record.result_id, "image_id": record.image_refs[0]["image_id"]},
                context,
            )
    checks = {
        "image_ref_in_context": any('"image_id": "r1.img1"' in str(messages) for messages in result["messages"]),
        "single_delivery_with_duplicate": sent == [(2, "https://synthetic.invalid/scan.png")]
        and duplicate.get("result", {}).get("already_delivered") is True,
        "unavailable_explicit": unavailable.get("error") == "image_delivery_unavailable"
        and "不要" in str(unavailable.get("user_hint") or ""),
    }
    return checks, 1, "result image reference and delivery"


async def eval_multi_tool_case(case_id: str) -> tuple[dict[str, bool], int, str]:
    calls: list[str] = []

    async def skill_handler(_args: dict[str, Any], _ctx=None) -> dict[str, Any]:
        calls.append("skill")
        return {"ok": True, "result": {"count": 1, "summary": "技能甲是群攻。"}}

    async def announce_handler(_args: dict[str, Any], _ctx=None) -> dict[str, Any]:
        calls.append("announce")
        if case_id == "S10":
            return {"ok": False, "error": "tool_timeout"}
        return {"ok": True, "result": {"count": 1, "summaries": ["本周公告未提到青岚"]}}

    register_fake_tool("demo.skill", skill_handler)
    register_fake_tool("demo.announce", announce_handler)
    result = await run_scripted_loop(
        explicit_metadata(["demo.skill", "demo.announce"]),
        "查青岚的技能和公告",
        [
            multi_tool_call([
                ("skill-1", "demo__skill", "{}"),
                ("announce-1", "demo__announce", "{}"),
            ]),
            final_reply("技能甲是群攻；公告暂时查不到。" if case_id == "S10" else "技能甲是群攻；本周公告未提到青岚。"),
        ],
    )
    prompt = str(result["messages"][1]) if len(result["messages"]) > 1 else ""
    trace = result["assistant"].get("_agent_trace") or {}
    if case_id == "S09":
        checks = {
            "both_queries_executed": calls == ["skill", "announce"],
            "both_results_visible": "技能甲是群攻" in prompt and "本周公告未提到青岚" in prompt,
            "final_combines_sources": "技能甲" in result["content"] and "公告" in result["content"],
        }
        return checks, len(calls), "multi-tool success"
    checks = {
        "success_preserved": "技能甲是群攻" in prompt and "tool_timeout" in prompt,
        "bounded_retry": calls == ["skill", "announce", "announce"] and trace.get("tool_retry_count") == 1,
        "failure_not_fabricated": "查不到" in result["content"] and trace.get("successful_query_call_count") == 1,
    }
    return checks, len(calls), "multi-tool partial failure"


async def eval_activation_case(case_id: str) -> tuple[dict[str, bool], int, str]:
    from pallas.product.llm.assembler import assemble_tool_bundle
    from pallas.product.llm.tools import registry
    from pallas.product.llm.tools.activation_cache import (
        activated_tool_names,
        clear_activation_cache_for_tests,
        remember_activated_tools,
    )
    from pallas.product.llm.tools.discovery import register_discovery_tools

    register_discovery_tools()
    executed: list[str] = []

    async def discovered(_args: dict[str, Any], _ctx=None) -> dict[str, Any]:
        executed.append("deferred")
        return {"ok": True, "result": {"done": True}}

    register_fake_tool(
        "demo.discovered",
        discovered,
        hints=frozenset({"冷门演示"}),
        visibility="deferred",
    )
    if case_id == "S15":
        first_meta = assemble_tool_bundle(task="llm_chat", user_text="找工具", bot_id=1, group_id=2, user_id=3)
        await run_scripted_loop(
            first_meta,
            "找工具",
            [
                tool_call("find-1", "tools__find", '{"query":"冷门演示"}'),
                final_reply("找到了。"),
            ],
        )
        followup_meta = assemble_tool_bundle(task="llm_chat", user_text="继续", bot_id=1, group_id=2, user_id=3)
        other_meta = assemble_tool_bundle(task="llm_chat", user_text="继续", bot_id=1, group_id=2, user_id=4)
        await run_scripted_loop(
            followup_meta,
            "继续",
            [tool_call("call-1", "demo__discovered", "{}"), final_reply("好了。")],
        )
        checks = {
            "cache_written": "demo.discovered" in activated_tool_names(1, 2, 3),
            "same_scope_schema": "demo__discovered"
            in {item["function"]["name"] for item in followup_meta.get("tool_schemas") or []},
            "other_user_isolation": not any(
                "demo__discovered" in str(item) for item in other_meta.get("tool_schemas") or []
            ),
            "executable": executed == ["deferred"],
        }
        return checks, 1, "cross-turn activation"
    clear_activation_cache_for_tests()
    remember_activated_tools(1, 2, 3, ["demo.discovered"])
    with patched_attr(
        registry,
        "get_llm_config",
        lambda: SimpleNamespace(
            llm_tools_enabled=True,
            llm_tools_selective=True,
            llm_tools_soft_recall_enabled=True,
            llm_tools_soft_recall_min_score=6,
            llm_tools_soft_recall_max_candidates=3,
            llm_tools_blacklist=["demo.discovered"],
            llm_tools_desc_max_len=200,
        ),
    ):
        blocked_meta = assemble_tool_bundle(task="llm_chat", user_text="继续", bot_id=1, group_id=2, user_id=3)
    clear_activation_cache_for_tests()
    import pallas.product.llm.tools.activation_cache as activation_cache

    now = [1000.0]
    with patched_attr(activation_cache.time, "monotonic", lambda: now[0]):
        remember_activated_tools(1, 2, 3, ["demo.discovered"])
        now[0] += 601
        expired_meta = assemble_tool_bundle(task="llm_chat", user_text="继续", bot_id=1, group_id=2, user_id=3)
    checks = {
        "expired_not_exposed": [s["function"]["name"] for s in expired_meta["tool_schemas"]] == ["tools__find"],
        "disabled_not_exposed": [s["function"]["name"] for s in blocked_meta["tool_schemas"]] == ["tools__find"],
    }
    return checks, 0, "activation expiry and permission"


async def eval_simple_case(case_id: str) -> tuple[dict[str, bool], int, str]:
    if case_id == "S17":
        from pallas.product.llm.assembler import assemble_tool_bundle

        metadata = assemble_tool_bundle(task="llm_chat", user_text="今天好困", bot_id=1, group_id=2, user_id=3)
        checks = {"no_tool_selected": not metadata.get("tool_schemas")}
        return checks, 0, "casual chat no tool"
    raise AssertionError(case_id)


async def eval_callback_case(case_id: str) -> tuple[dict[str, bool], int, str]:
    from fastapi import HTTPException, UploadFile

    from pallas.core.platform.ai_callback import runner
    from pallas.core.platform.ai_callback.media_task_hooks import clear_media_task_hooks_for_tests
    from pallas.product.llm.delivery import DeliveryOutcome

    images: list[tuple[int, bytes]] = []
    messages: list[tuple[int, str]] = []
    voices: list[tuple[int, bytes]] = []

    async def record_image(_bot: Any, group_id: int, image_bytes: bytes, **_kwargs) -> bool:
        images.append((group_id, image_bytes))
        return True

    async def record_message(_bot: Any, group_id: int, message: str, **_kwargs) -> bool:
        messages.append((group_id, message))
        return True

    async def record_voice(_bot: Any, group_id: int, audio_bytes: bytes, **_kwargs) -> bool:
        voices.append((group_id, audio_bytes))
        return True

    async def silent_success(*_args, **_kwargs) -> DeliveryOutcome:
        return DeliveryOutcome(
            status="silent",
            reply_text="",
            text_delivered=False,
            delivered=False,
            sent_bubble_count=0,
            total_bubble_count=0,
        )

    def upload(name: str, content: bytes) -> UploadFile:
        return UploadFile(filename=name, file=BytesIO(content))

    clear_media_task_hooks_for_tests()
    try:
        with (
            isolated_task_manager() as manager,
            patched_attr(runner, "get_bot", lambda _bot_id: SimpleNamespace(self_id="1")),
            patched_attr(runner, "send_group_image", record_image),
            patched_attr(runner, "send_group_message", record_message),
            patched_attr(runner, "send_group_voice", record_voice),
            patched_attr(runner, "deliver_llm_callback_success", silent_success),
            patched_attr(runner, "emit_turn_delivery_telemetry", lambda *_args, **_kwargs: None),
            patched_attr(runner, "track_llm_callback", lambda *_args: None),
            patched_attr(runner, "invoke_media_task_success", lambda *_args, **_kwargs: True),
            patched_attr(runner, "invoke_media_task_failure", lambda *_args: True),
        ):

            async def add(task_id: str, task_type: str) -> None:
                status = await manager.add_task(
                    task_id,
                    {
                        "bot_id": "1",
                        "group_id": 2,
                        "user_id": 3,
                        "task_type": task_type,
                        "start_time": time.time(),
                    },
                )
                assert status == "ok"

            if case_id == "S13":
                await add("draw-eval", "draw")
                await runner.run_ai_callback(
                    "draw-eval", status="success", file=upload("draw.png", b"\x89PNG" + b"x" * 32)
                )
                duplicate_404 = False
                try:
                    await runner.run_ai_callback(
                        "draw-eval", status="success", file=upload("draw.png", b"\x89PNG" + b"x" * 32)
                    )
                except HTTPException as exc:
                    duplicate_404 = exc.status_code == 404
                checks = {"delivered_once": len(images) == 1, "duplicate_404": duplicate_404}
                return checks, 1, "draw callback duplicate"
            if case_id == "S14":
                await add("sing-eval", "sing")
                await runner.run_ai_callback("sing-eval", status="failed")
                duplicate_404 = False
                try:
                    await runner.run_ai_callback("sing-eval", status="failed")
                except HTTPException as exc:
                    duplicate_404 = exc.status_code == 404
                checks = {
                    "failure_notified_once": len(messages) == 1,
                    "duplicate_404": duplicate_404,
                    "no_voice_played": voices == [],
                }
                return checks, 1, "sing failure duplicate"
            if case_id == "S19":
                await add("draw-order", "draw")
                progress_400 = False
                try:
                    await runner.run_ai_callback("draw-order", status="progress")
                except HTTPException as exc:
                    progress_400 = exc.status_code == 400
                await runner.run_ai_callback(
                    "draw-order", status="success", file=upload("draw.png", b"\x89PNG" + b"x" * 32)
                )
                stale_404 = False
                try:
                    await runner.run_ai_callback("draw-order", status="failed")
                except HTTPException as exc:
                    stale_404 = exc.status_code == 404
                checks = {
                    "progress_rejected_before_claim": progress_400 and len(images) == 1,
                    "stale_failure_ignored": stale_404 and messages == [],
                }
                return checks, 1, "out-of-order callback state"
            if case_id == "S20":
                status = {
                    "bot_id": "1",
                    "group_id": 2,
                    "user_id": 3,
                    "task_type": "sing",
                    "start_time": time.time(),
                }
                first = await manager.add_task("sing-retry", dict(status))
                second = await manager.add_task("sing-retry", dict(status))
                await runner.run_ai_callback(
                    "sing-retry", status="success", file=upload("sing.mp3", b"ID3" + b"x" * 32)
                )
                late = await manager.add_task("sing-retry", dict(status))
                checks = {
                    "idempotent_registration": first == "ok" and second == "ok" and late == "conflict",
                    "single_delivery": len(voices) == 1,
                }
                return checks, 1, "retry after task created"
    finally:
        clear_media_task_hooks_for_tests()
    raise AssertionError(case_id)


async def eval_nested_correction() -> tuple[dict[str, bool], int, str]:
    calls = []

    async def lookup(args, _ctx=None):
        calls.append(args)
        return {"ok": True, "result": {"summary": "上海今天晴"}}

    address = {"type": "object", "required": ["city"], "properties": {"city": {"type": "string"}}}
    register_fake_tool(
        "demo.weather",
        lookup,
        parameters={"type": "object", "properties": {"address": address}, "required": ["address"]},
    )
    result = await run_scripted_loop(
        explicit_metadata(["demo.weather"]),
        "查上海天气",
        [
            tool_call("first", "demo__weather", '{"address":{}}'),
            tool_call("fixed", "demo__weather", '{"address":{"city":"上海"}}'),
            final_reply("上海今天晴"),
        ],
    )
    prompts = result["messages"]
    checks = {
        "missing_path_visible": len(prompts) > 1 and "address.city: missing_required" in str(prompts[1]),
        "only_corrected_executed": calls == [{"address": {"city": "上海"}}],
        "result_visible": len(prompts) == 3 and "上海今天晴" in str(prompts[-1]),
    }
    return checks, len(calls), "nested argument correction"


async def evaluate_case(case: ToolExperienceCase) -> ToolExperienceCaseResult:
    clear_case_state()
    try:
        if case.case_id in {"S01", "S02", "S03", "S04"}:
            checks, calls, detail = await eval_skill_cases(case.case_id)
        elif case.case_id == "S21":
            checks, calls, detail = await eval_nested_correction()
        elif case.case_id == "S18":
            checks, calls, detail = await eval_s18()
        elif case.case_id in {"S05", "S06", "S07", "S08"}:
            checks, calls, detail = await eval_pending_case(case.case_id)
        elif case.case_id in {"S09", "S10"}:
            checks, calls, detail = await eval_multi_tool_case(case.case_id)
        elif case.case_id == "S11":
            checks, calls, detail = await eval_long_result_case()
        elif case.case_id == "S12":
            checks, calls, detail = await eval_image_result_case()
        elif case.case_id in {"S15", "S16"}:
            checks, calls, detail = await eval_activation_case(case.case_id)
        elif case.case_id == "S17":
            checks, calls, detail = await eval_simple_case(case.case_id)
        elif case.case_id in {"S13", "S14", "S19", "S20"}:
            checks, calls, detail = await eval_callback_case(case.case_id)
        else:
            raise AssertionError(case.case_id)
        status = "passed" if checks and all(checks.values()) else "failed"
        return ToolExperienceCaseResult(
            case_id=case.case_id,
            stage=case.stage,
            status=status,
            checks=dict(checks),
            tool_call_count=int(calls),
            detail=detail,
        )
    except Exception as exc:
        return ToolExperienceCaseResult(
            case_id=case.case_id,
            stage=case.stage,
            status="blocked",
            checks={},
            tool_call_count=0,
            detail=f"{type(exc).__name__}: {exc}",
        )
    finally:
        clear_case_state()


async def run_tool_experience_eval(
    *,
    cases: tuple[ToolExperienceCase, ...] = DEFAULT_TOOL_EXPERIENCE_CASES,
    data_dir: str | Path | None = None,
) -> ToolExperienceReport:
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    root = Path(data_dir) if data_dir is not None else None
    if root is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="pallas-tool-eval-")
        root = Path(temp_dir.name)
    try:
        with evaluation_runtime(root):
            results = tuple([await evaluate_case(case) for case in cases])
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()
    executable = sum(1 for item in results if item.status in {"passed", "failed"})
    passed = sum(1 for item in results if item.status == "passed")
    failed = sum(1 for item in results if item.status == "failed")
    blocked = sum(1 for item in results if item.status == "blocked")
    return ToolExperienceReport(
        suite_version=SUITE_VERSION,
        mode=REPLAY_MODE,
        total=len(results),
        executable=executable,
        passed=passed,
        failed=failed,
        blocked=blocked,
        task_success_rate=round(passed / executable, 4) if executable else None,
        tool_call_count=sum(item.tool_call_count for item in results),
        cases=results,
    )
