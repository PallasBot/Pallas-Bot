from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.tool_loop import complete_with_tool_loop
from pallas.product.llm.tools.activation_cache import (
    activated_tool_names,
    clear_activation_cache_for_tests,
)
from pallas.product.llm.tools.discovery import register_discovery_tools
from pallas.product.llm.tools.registry import (
    LlmToolSource,
    LlmToolSpec,
    clear_tool_registry,
    register_tool,
)


def make_event(text: str, *, group_id: int = 20002, user_id: int = 30003) -> SimpleNamespace:
    return SimpleNamespace(
        to_me=True,
        self_id="10001",
        group_id=group_id,
        user_id=user_id,
        message_id=40004,
        time=1_700_000_000,
        reply=None,
        raw_message=text,
        get_plaintext=lambda: text,
        get_message=lambda: text,
        get_session_id=lambda: f"group_{group_id}_{user_id}",
    )


def install_tool_runtime(monkeypatch: pytest.MonkeyPatch, executed: list[str]) -> None:
    from pallas.product.llm.tools import registry

    clear_activation_cache_for_tests()
    clear_tool_registry()
    monkeypatch.setattr(registry, "ensure_tools_loaded", lambda: None)
    monkeypatch.setattr(
        registry,
        "get_llm_config",
        lambda: SimpleNamespace(
            llm_tools_enabled=True,
            llm_tools_selective=True,
            llm_tools_soft_recall_enabled=True,
            llm_tools_soft_recall_min_score=6,
            llm_tools_soft_recall_max_candidates=3,
            llm_tools_blacklist=[],
            llm_tools_desc_max_len=200,
        ),
    )
    monkeypatch.setattr(
        registry,
        "get_arknights_kb_config",
        lambda: SimpleNamespace(arknights_kb_enabled=True, prts_corpus_enabled=True),
    )
    monkeypatch.setattr(registry, "load_tool_description_overrides", dict)
    register_discovery_tools()

    async def deferred_handler(_args: dict, _ctx=None) -> dict[str, object]:
        executed.append("deferred")
        return {"ok": True, "result": {"done": True}}

    register_tool(
        LlmToolSpec(
            name="demo.deferred_ping",
            description="冷门演示工具",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=deferred_handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({"read_only"}),
            hints=frozenset({"冷门演示"}),
            visibility="deferred",
        )
    )


def install_prepare_stubs(monkeypatch: pytest.MonkeyPatch, mod, requests: list[object], offered: list[list[str]]):
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.group_timeline import GroupTimelineContext

    llm_cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_speak_perception_enabled=False,
        llm_speak_followup_enabled=False,
        llm_memory_rag_enabled=False,
        llm_relationship_notes_enabled=False,
        llm_current_turn_decision_enabled=False,
        llm_chat_queue_merge=False,
        llm_tools_enabled=True,
        llm_tools_max_rounds=4,
    )
    monkeypatch.setattr(mod, "record_turn_event", lambda **_fields: None)
    monkeypatch.setattr(mod, "record_bot_llm_task", lambda *_args: None)
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(mod, "get_system_prompt", lambda: "sys")
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason="ok"),
    )
    monkeypatch.setattr(mod, "should_wait_for_more", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "load_recent_bot_plain_replies", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "list_reply_target_candidates", lambda **_kwargs: [])
    monkeypatch.setattr(mod, "lookup_bot_reply_context", lambda **_kwargs: None)
    monkeypatch.setattr(mod, "finish_chat_turn", lambda *_args: None)
    monkeypatch.setattr(mod, "schedule_pending_chat", lambda **_kwargs: None)
    monkeypatch.setattr(
        "pallas.product.llm.memory.relationship_store.retrieve_relationship_profile",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "packages.repeater.opportunity_trace.append_conversation_decision_trace",
        lambda _trace: None,
    )
    monkeypatch.setattr("pallas.product.llm.task_metrics.record_bot_llm_task", lambda *_args: None)
    monkeypatch.setattr(mod, "should_include_group_timeline", lambda **_kwargs: False)
    monkeypatch.setattr(mod, "classify_behavior_scene", lambda **_kwargs: "smalltalk")
    monkeypatch.setattr(mod, "behavior_scene_to_conversation_scene", lambda _scene: "smalltalk")
    monkeypatch.setattr(mod, "build_recent_group_timeline_context", AsyncMock(return_value=GroupTimelineContext()))
    monkeypatch.setattr(
        mod,
        "assemble_direct_chat_context",
        AsyncMock(
            return_value=SimpleNamespace(
                system_prompt="",
                knowledge_retrieval_trace={},
                hybrid_retrieval_trace={},
                relationship_trace={},
            )
        ),
    )
    monkeypatch.setattr(mod, "load_chat_prompt_overrides", lambda *_args: {})
    monkeypatch.setattr(
        "pallas.product.llm.repeater_semantic_style.resolve_cached_semantic_style",
        lambda *_args, **_kwargs: SimpleNamespace(
            matched_examples=[],
            matched_example_sources=[],
            prompt_block="",
            behavior_strategies=[],
            behavior_patterns=[],
            continuation_patterns=[],
            style_profile=None,
            source_example_id="",
            direct_candidate="",
        ),
    )
    monkeypatch.setattr("pallas.product.llm.semantic_style_experiment.semantic_style_bucket", lambda *_args: 0)
    monkeypatch.setattr(mod, "ensure_default_behavior_patterns", list)
    monkeypatch.setattr(mod, "select_behavior_patterns", lambda **_kwargs: [])
    monkeypatch.setattr(mod, "build_behavior_hint_text", lambda **_kwargs: "")
    monkeypatch.setattr(mod, "detect_attack_pressure", lambda **_kwargs: None)
    monkeypatch.setattr(mod, "build_retaliation_hint", lambda **_kwargs: "")
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    monkeypatch.setattr(mod, "resolve_login_nickname", AsyncMock(return_value=""))
    monkeypatch.setattr(mod, "resolve_cached_login_nickname", lambda *_args: "")
    monkeypatch.setattr(mod, "resolve_managed_display_name", lambda *_args: "")
    monkeypatch.setattr(mod, "current_time_text", lambda: "2026-12-15 12:00")
    monkeypatch.setattr(mod, "build_llm_chat_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "pallas.product.llm.tools.command_invoke.serialize_event_source_segments",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(mod.TaskManager, "add_task", AsyncMock())
    monkeypatch.setattr(mod, "refresh_llm_chat_cooldown", AsyncMock())
    monkeypatch.setattr(mod, "maybe_auto_save_episode", AsyncMock())
    monkeypatch.setattr(mod, "schedule_auto_save_ip_knowledge", lambda **_kwargs: None)
    monkeypatch.setattr(mod, "schedule_auto_save_person_facts", lambda **_kwargs: None)
    monkeypatch.setattr(mod, "schedule_session_summary", lambda **_kwargs: None)
    monkeypatch.setattr(mod.llm_chat_msg, "send", AsyncMock())

    async def fake_submit(request, *, cfg=None, bot=None):
        from pallas.product.llm.assembler import assemble_tool_bundle

        requests.append(request)
        metadata = dict(
            assemble_tool_bundle(
                task=request.task or "llm_chat",
                user_text=request.user_text,
                tool_metadata=request.tool_metadata,
                bot_id=request.bot_id,
                group_id=request.group_id,
                user_id=request.user_id,
            )
        )
        metadata.update({
            "task": request.task or "llm_chat",
            "bot_id": request.bot_id,
            "group_id": request.group_id,
            "user_id": request.user_id,
        })
        offered.append([
            str((item.get("function") or {}).get("name") or "") for item in (metadata.get("tool_schemas") or [])
        ])
        await complete_with_tool_loop(
            system_prompt=request.system_prompt,
            messages=[{"role": "user", "content": request.user_text}],
            metadata=metadata,
            cfg=cfg,
        )
        return SimpleNamespace(ok=True, task_id="offline-task", status="queued")

    monkeypatch.setattr(mod, "submit_chat_task", fake_submit)
    return llm_cfg


@pytest.mark.asyncio
async def test_direct_wake_request_reaches_store(monkeypatch, tmp_path):
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.orchestration import task_store
    from pallas.product.llm.tools.tasks import register_task_tools

    install_tool_runtime(monkeypatch, [])
    register_task_tools()
    monkeypatch.setattr(task_store, "_path", lambda: tmp_path / "tasks.json")
    requests, offered = [], []
    cfg = install_prepare_stubs(monkeypatch, mod, requests, offered)
    call = {"name": "task__wait", "arguments": '{"seconds":120,"text":"喝水"}'}
    responses = [
        {"role": "assistant", "tool_calls": [{"id": "wake", "type": "function", "function": call}]},
        {"role": "assistant", "content": "已安排"},
    ]
    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", AsyncMock(side_effect=responses))
    text = "2分钟后提醒我喝水"
    await mod.prepare_and_submit_llm_chat_turn(
        bot=SimpleNamespace(self_id="10001"),
        event=make_event(text),
        msg=text,
        plain=text,
        group_id=20002,
        user_id=30003,
        message_id=40004,
        is_to_me=True,
        speak_trigger="to_me",
        llm_cfg=cfg,
        chat_cfg=SimpleNamespace(llm_chat_system_prompt_path=""),
    )
    assert offered == [["task__wait"]]
    assert requests[0].tool_metadata["tool_choice_prefer"] == "required"
    (task,) = task_store.list_tasks()
    assert (task.bot_id, task.group_id, task.user_id) == (10001, 20002, 30003)
    clear_tool_registry()


@pytest.mark.asyncio
async def test_two_user_turns_keep_activated_tool_without_followup_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.llm_chat import chat_message as mod

    executed: list[str] = []
    install_tool_runtime(monkeypatch, executed)
    requests: list[object] = []
    offered: list[list[str]] = []
    llm_cfg = install_prepare_stubs(monkeypatch, mod, requests, offered)
    turns = {
        "找工具": [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "find-1",
                        "type": "function",
                        "function": {"name": "tools__find", "arguments": json.dumps({"query": "冷门演示"})},
                    }
                ],
            },
            {"role": "assistant", "content": "找到了"},
        ],
        "那就这样": [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "demo__deferred_ping", "arguments": "{}"},
                    }
                ],
            },
            {"role": "assistant", "content": "用好了"},
        ],
    }
    responses = {text: iter(items) for text, items in turns.items()}

    async def fake_complete(messages, *, model, options=None, tools=None, cfg=None, **_kwargs):
        del messages, model, options, tools, cfg
        return next(responses["找工具"] if len(requests) == 1 else responses["那就这样"])

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)

    for text in ("找工具", "那就这样"):
        await mod.prepare_and_submit_llm_chat_turn(
            bot=SimpleNamespace(self_id="10001"),
            event=make_event(text),
            msg=text,
            plain=text,
            group_id=20002,
            user_id=30003,
            message_id=40004,
            is_to_me=True,
            speak_trigger="to_me",
            llm_cfg=llm_cfg,
            chat_cfg=SimpleNamespace(llm_chat_system_prompt_path=""),
        )

    assert len(requests) == 2
    assert "tools__find" in offered[0]
    assert "demo__deferred_ping" in offered[1]
    assert activated_tool_names(10001, 20002, 30003) == ["demo.deferred_ping"]
    assert executed == ["deferred"]
    assert requests[1].tool_metadata.get("tool_choice_prefer") != "required"
    clear_activation_cache_for_tests()
    clear_tool_registry()


def register_pending_reminder_tool(executed: list[dict]) -> None:
    async def handler(args: dict, _ctx=None) -> dict[str, object]:
        executed.append(dict(args))
        return {"ok": True, "result": {"created": True}}

    register_tool(
        LlmToolSpec(
            name="demo.remind",
            description="创建一次性提醒。",
            parameters={
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "run_at": {"type": "integer"},
                },
                "required": ["text", "run_at"],
            },
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({"side_effect"}),
            hints=frozenset({"提醒"}),
        )
    )


@pytest.mark.asyncio
async def test_pending_arguments_ignore_other_user_and_complete_for_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.tools.pending_args import (
        clear_pending_tool_drafts_for_tests,
        pending_tool_draft,
    )

    clear_pending_tool_drafts_for_tests()
    install_tool_runtime(monkeypatch, [])
    executed: list[dict] = []
    register_pending_reminder_tool(executed)
    requests: list[object] = []
    offered: list[list[str]] = []
    llm_cfg = install_prepare_stubs(monkeypatch, mod, requests, offered)
    turns = {
        ("提醒我开会", 30003): [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "partial-1",
                        "type": "function",
                        "function": {"name": "demo__remind", "arguments": '{"text":"开会"}'},
                    }
                ],
            },
            {"role": "assistant", "content": "几点提醒你？"},
        ],
        ("算了", 30004): [{"role": "assistant", "content": "好"}],
        ("明天下午三点", 30003): [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "complete-1",
                        "type": "function",
                        "function": {"name": "demo__remind", "arguments": '{"run_at":1700000000}'},
                    }
                ],
            },
            {"role": "assistant", "content": "记下了"},
        ],
    }
    responses = {key: iter(items) for key, items in turns.items()}

    async def fake_complete(messages, *, model, options=None, tools=None, cfg=None, **_kwargs):
        del messages, model, options, tools, cfg
        request = requests[-1]
        return next(responses[(request.user_text, request.user_id)])

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)

    async def prepare_turn(text: str, user_id: int) -> None:
        await mod.prepare_and_submit_llm_chat_turn(
            bot=SimpleNamespace(self_id="10001"),
            event=make_event(text, user_id=user_id),
            msg=text,
            plain=text,
            group_id=20002,
            user_id=user_id,
            message_id=40004,
            is_to_me=True,
            speak_trigger="to_me",
            llm_cfg=llm_cfg,
            chat_cfg=SimpleNamespace(llm_chat_system_prompt_path=""),
        )

    await prepare_turn("提醒我开会", 30003)
    assert pending_tool_draft(10001, 20002, 30003) is not None

    await prepare_turn("算了", 30004)
    assert pending_tool_draft(10001, 20002, 30003) is not None
    assert pending_tool_draft(10001, 20002, 30004) is None
    assert "demo__remind" not in offered[1]

    await prepare_turn("明天下午三点", 30003)
    assert requests[2].tool_metadata["pending_tool_call"]["tool"] == "demo.remind"
    assert "demo__remind" in offered[2]
    assert executed == [{"text": "开会", "run_at": 1700000000}]
    assert pending_tool_draft(10001, 20002, 30003) is None


@pytest.mark.asyncio
async def test_owner_cancel_text_clears_pending_arguments_before_followup(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.tools.pending_args import (
        clear_pending_tool_drafts_for_tests,
        pending_tool_draft,
        remember_pending_tool_draft,
    )

    clear_pending_tool_drafts_for_tests()
    install_tool_runtime(monkeypatch, [])
    register_pending_reminder_tool([])
    requests: list[object] = []
    offered: list[list[str]] = []
    llm_cfg = install_prepare_stubs(monkeypatch, mod, requests, offered)
    remember_pending_tool_draft(
        SimpleNamespace(bot_id=10001, group_id=20002, user_id=30003),
        "demo.remind",
        {"text": "开会"},
        missing_required=("run_at",),
        source_text="提醒我开会",
    )

    async def fake_complete(messages, *, model, options=None, tools=None, cfg=None, **_kwargs):
        del messages, model, options, tools, cfg
        return {"role": "assistant", "content": "好"}

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)

    for text in ("算了", "明天下午三点"):
        await mod.prepare_and_submit_llm_chat_turn(
            bot=SimpleNamespace(self_id="10001"),
            event=make_event(text),
            msg=text,
            plain=text,
            group_id=20002,
            user_id=30003,
            message_id=40004,
            is_to_me=True,
            speak_trigger="to_me",
            llm_cfg=llm_cfg,
            chat_cfg=SimpleNamespace(llm_chat_system_prompt_path=""),
        )

    assert pending_tool_draft(10001, 20002, 30003) is None
    assert "demo__remind" not in offered[0]
    assert "demo__remind" not in offered[1]
