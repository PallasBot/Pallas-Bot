from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.client import delete_llm_chat_session, resolve_chat_messages, submit_chat_task
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.models import ChatCompletionMessage, ChatSubmitRequest, ChatSubmitResult
from pallas.product.llm.provider_client.client import _provider_output_failure_class
from pallas.product.llm.session_models import LlmChatTurn
from pallas.product.llm.session_store import build_llm_chat_messages
from pallas.product.llm.task_routing import TaskRouteSpec


@pytest.mark.parametrize(
    ("method", "data"),
    [
        ("chat_completions", {"choices": [{"finish_reason": "length"}]}),
        ("responses", {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}),
        ("anthropic_messages", {"stop_reason": "max_tokens"}),
        ("ollama_chat", {"done_reason": "length"}),
    ],
)
def test_provider_output_failure_detects_non_empty_truncation(method: str, data: dict[str, object]) -> None:
    assert _provider_output_failure_class(method, data, {"content": "半截输出"}) == "incomplete_token_limit"


@pytest.fixture(autouse=True)
def stub_task_route(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.submit_gate import LlmSubmitGateResult

    async def allow_gate() -> LlmSubmitGateResult:
        return LlmSubmitGateResult(allowed=True)

    async def fake_resolve_chain(task: str, *, explicit_model: str | None = None) -> list[TaskRouteSpec]:
        task_name = str(task or "").strip().lower() or "llm_chat"
        return [
            TaskRouteSpec(
                task=task_name,
                resolved_model=str(explicit_model or "").strip() or None,
                provider_hint=None,
                source="explicit" if explicit_model else "config",
            )
        ]

    monkeypatch.setattr("pallas.product.llm.client.assess_llm_submit_gate", allow_gate)
    monkeypatch.setattr("pallas.product.llm.client.resolve_task_route_chain", fake_resolve_chain)


@pytest.mark.asyncio
async def test_submit_chat_task_legacy_settings_schedule_kernel(monkeypatch: pytest.MonkeyPatch) -> None:
    submit_kernel = AsyncMock(return_value=ChatSubmitResult(task_id="task-1", status="processing", ok=True))
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)

    cfg = LlmConfig(
        ai_server_host="127.0.0.1",
        ai_server_port=9099,
        llm_chat_enabled=True,
        llm_governance_enabled=False,
        legacy_chat_endpoint="/api/llm/chat",
        legacy_chat_allowed=True,
        use_unified_chat_api=False,
    )
    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-1",
            session_id="sess-1",
            user_text="你好",
            system_prompt="system",
            bot_id=10001,
            group_id=20002,
            user_id=30003,
        ),
        cfg=cfg,
    )
    assert result.ok is True
    assert result.task_id == "task-1"
    assert submit_kernel.await_count == 1
    assert submit_kernel.await_args.kwargs["system_prompt"] == "system"
    assert submit_kernel.await_args.kwargs["messages"][-1]["content"].startswith("【用户消息")


@pytest.mark.asyncio
async def test_submit_chat_task_unified_settings_schedule_kernel(monkeypatch: pytest.MonkeyPatch) -> None:
    submit_kernel = AsyncMock(return_value=ChatSubmitResult(task_id="task-u1", status="processing", ok=True))
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)

    cfg = LlmConfig(use_unified_chat_api=True, llm_chat_enabled=True, llm_governance_enabled=False)
    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-u1",
            session_id="sess-u1",
            user_text="你好",
            system_prompt="system",
            bot_id=10001,
            group_id=20002,
            user_id=30003,
            mode="drunk",
            token_count=50,
        ),
        cfg=cfg,
    )
    assert result.ok is True
    metadata = submit_kernel.await_args.kwargs["metadata"]
    assert metadata["mode"] == "drunk"
    assert metadata["task"] == "drunk"
    assert metadata["task_route"]["task"] == "drunk"
    assert metadata["task_route"]["source"] == "config"
    assert metadata["token_count"] == 240
    assert metadata["runtime_debug"]["request_snapshot_id"] is None
    assert metadata["runtime_debug"]["replay_enabled"] is False
    assert submit_kernel.await_args.kwargs["messages"][-1]["content"].startswith("【用户消息")


@pytest.mark.asyncio
async def test_submit_chat_task_propagates_group_timeline_images_to_kernel_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    submit_kernel = AsyncMock(
        return_value=ChatSubmitResult(task_id="task-history-image", status="processing", ok=True)
    )
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)

    request = ChatSubmitRequest(
        request_id="req-history-image",
        session_id="sess-history-image",
        user_text="[CQ:record,file=voice.amr]",
        system_prompt="system",
        bot_id=10001,
        group_id=20002,
        user_id=30003,
        group_timeline_images=[
            {
                "speaker": "兔兔",
                "text": "看这个",
                "url": "https://example.com/a.png",
            }
        ],
    )

    result = await submit_chat_task(request, cfg=LlmConfig(use_unified_chat_api=True, llm_chat_enabled=True))

    assert result.ok is True
    assert submit_kernel.await_args.kwargs["metadata"]["has_image"] is False
    assert submit_kernel.await_args.kwargs["metadata"]["group_timeline_images"] == request.group_timeline_images


@pytest.mark.asyncio
async def test_submit_chat_task_injects_referenced_image_urls_from_replied_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    submit_kernel = AsyncMock(
        return_value=ChatSubmitResult(task_id="task-referenced", status="processing", ok=True)
    )
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)

    referenced = SimpleNamespace(
        raw_message=(
            "[CQ:image,url=https://multimedia.nt.qq.com.cn/download?appid=1407&amp;fileid=abc123,file=A6D6A97E.png,sub_type=0]"
        ),
        plain_text="这是谁",
    )

    async def fake_find_by_message_ids(_group_id: int, _message_ids: list[int]) -> list[SimpleNamespace]:
        return [referenced]

    fake_repo = AsyncMock()
    fake_repo.find_by_message_ids = fake_find_by_message_ids
    monkeypatch.setattr(
        "pallas.core.foundation.db.make_message_repository", lambda: fake_repo
    )

    request = ChatSubmitRequest(
        request_id="req-referenced",
        session_id="sess-referenced",
        user_text="描述一下这张图",
        system_prompt="system",
        bot_id=10001,
        group_id=20002,
        user_id=30003,
        reply_to_message_id=8888,
    )

    result = await submit_chat_task(request, cfg=LlmConfig(use_unified_chat_api=True, llm_chat_enabled=True))

    assert result.ok is True
    metadata = submit_kernel.await_args.kwargs["metadata"]
    assert metadata["has_image"] is True
    assert metadata["vision_image_urls"] == [
        "https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=abc123"
    ]


@pytest.mark.asyncio
async def test_submit_chat_task_injects_referenced_image_urls_from_event_reply_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    submit_kernel = AsyncMock(
        return_value=ChatSubmitResult(task_id="task-reply-msg", status="processing", ok=True)
    )
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)

    # event.reply.message 预提取路径：即使消息库查不到（返回空），也优先用 referenced_message。
    fake_repo = AsyncMock()
    fake_repo.find_by_message_ids = AsyncMock(return_value=[])
    monkeypatch.setattr(
        "pallas.core.foundation.db.make_message_repository", lambda: fake_repo
    )

    request = ChatSubmitRequest(
        request_id="req-reply-msg",
        session_id="sess-reply-msg",
        user_text="这是谁",
        system_prompt="system",
        bot_id=10001,
        group_id=20002,
        user_id=30003,
        reply_to_message_id=1831340925,
        referenced_message={
            "image_urls": ["https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=reply3467"],
            "plain_text": "这是谁",
        },
    )

    result = await submit_chat_task(request, cfg=LlmConfig(use_unified_chat_api=True, llm_chat_enabled=True))

    assert result.ok is True
    metadata = submit_kernel.await_args.kwargs["metadata"]
    assert metadata["has_image"] is True
    assert metadata["vision_image_urls"] == [
        "https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=reply3467"
    ]
    assert metadata["vision_plain_text"] == "这是谁"


@pytest.mark.asyncio
@pytest.mark.parametrize("current_loaded", [False, True])
async def test_referenced_image_cannot_stand_in_for_a_missing_new_upload(monkeypatch, current_loaded) -> None:
    from pallas.product.llm.vision_messages import prepare_messages_for_provider_capabilities

    submit = AsyncMock(return_value=ChatSubmitResult(task_id="mixed", status="processing", ok=True))
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)
    repo = AsyncMock()
    repo.find_by_message_ids.return_value = []
    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: repo)
    request = ChatSubmitRequest(
        request_id="mixed",
        session_id="mixed",
        system_prompt="sys",
        user_text="这两张一样吗[CQ:image,url=https://example.com/new]",
        bot_id=1,
        group_id=2,
        user_id=3,
        reply_to_message_id=4,
        referenced_message={"image_urls": ["https://example.com/old"]},
    )
    await submit_chat_task(request, cfg=LlmConfig(llm_chat_enabled=True))
    images = {"https://example.com/old": "data:image/png;base64,b2xk"}
    if current_loaded:
        images["https://example.com/new"] = "data:image/png;base64,bmV3"
    monkeypatch.setattr("pallas.product.llm.vision_messages.fetch_image_data_uri", AsyncMock(side_effect=images.get))
    monkeypatch.setattr("pallas.product.llm.image_memory.build_image_memory_block", lambda *_: "")
    trace = {}
    prepared = await prepare_messages_for_provider_capabilities(
        submit.await_args.kwargs["messages"],
        metadata=submit.await_args.kwargs["metadata"],
        provider_row={"capabilities": ["text", "image"]},
        vision_trace=trace,
    )
    content = prepared[-1]["content"]
    if current_loaded:
        assert trace["vision_input"] == "native"
        assert [part["type"] for part in content] == ["text", "image_url", "text", "image_url"]
        assert "bmV3" in str(content[1]) and "b2xk" in str(content[3])
    else:
        assert trace["vision_input"] == "unavailable"
        assert isinstance(content, str) and "b2xk" not in content


@pytest.mark.asyncio
async def test_submit_chat_task_injects_referenced_image_urls_from_get_msg_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    submit_kernel = AsyncMock(
        return_value=ChatSubmitResult(task_id="task-msg-fallback", status="processing", ok=True)
    )
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)

    # 本地消息库未命中 → 返回空，触发 get_msg 兜底
    fake_repo = AsyncMock()
    fake_repo.find_by_message_ids = AsyncMock(return_value=[])
    monkeypatch.setattr(
        "pallas.core.foundation.db.make_message_repository", lambda: fake_repo
    )

    image_segment = SimpleNamespace(type="image", data={"url": "https://multimedia.nt.qq.com.cn/download?appid=1407&amp;fileid=fallback1"})
    bot = SimpleNamespace(
        self_id=10001,
        call_api=AsyncMock(return_value={"data": {"message": [image_segment]}}),
    )

    request = ChatSubmitRequest(
        request_id="req-msg-fallback",
        session_id="sess-msg-fallback",
        user_text="描述一下这张图",
        system_prompt="system",
        bot_id=10001,
        group_id=20002,
        user_id=30003,
        reply_to_message_id=9999,
    )

    result = await submit_chat_task(
        request,
        cfg=LlmConfig(use_unified_chat_api=True, llm_chat_enabled=True),
        bot=bot,
    )

    assert result.ok is True
    metadata = submit_kernel.await_args.kwargs["metadata"]
    assert metadata["has_image"] is True
    assert metadata["vision_image_urls"] == [
        "https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=fallback1"
    ]
    assert bot.call_api.await_args.kwargs == {"message_id": 9999}


@pytest.mark.asyncio
async def test_submit_chat_task_unified_llm_chat_payload_includes_agent_stage_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    submit_kernel = AsyncMock(return_value=ChatSubmitResult(task_id="task-u2", status="processing", ok=True))
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)
    monkeypatch.setattr(
        "pallas.product.llm.tools.registry.tool_metadata_for_chat",
        lambda **_kwargs: {
            "tools_enabled": True,
            "tool_schemas": [
                {"type": "function", "function": {"name": "arknights_operator_get"}},
                {"type": "function", "function": {"name": "command_roll"}},
            ],
        },
    )

    cfg = LlmConfig(use_unified_chat_api=True, llm_chat_enabled=True, llm_governance_enabled=False)
    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-u2",
            session_id="sess-u2",
            user_text="帮我查一下能天使技能",
            system_prompt="system",
            bot_id=10001,
            group_id=20002,
            user_id=30003,
            task="llm_chat",
            hybrid_retrieval_trace={"sources": ["memory"], "memory": {"hit_count": 1}},
            llm_rewrite_metadata={
                "variation_hint": "【本轮表达去重】\n- 最近解释偏满",
                "persona_affect_block": "【本轮牛格塑形】\n- 像顺口接话",
                "persona_shaping_active": True,
            },
        ),
        cfg=cfg,
    )
    assert result.ok is True
    metadata = submit_kernel.await_args.kwargs["metadata"]
    assert metadata["task"] == "llm_chat"
    assert metadata["task_route"]["task"] == "llm_chat"
    assert metadata["tools_enabled"] is True
    assert metadata["agent_stage_plan"] == ["plan", "tool_loop", "generate"]
    assert metadata["tool_schema_count"] == 2
    assert "最近解释偏满" in str(metadata.get("variation_hint") or "")
    assert "本轮牛格塑形" in str(metadata.get("persona_affect_block") or "")
    assert metadata.get("persona_shaping_active") is True
    assert metadata["hybrid_retrieval_trace"]["memory"]["hit_count"] == 1

    await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-disabled",
            session_id="sess-u2",
            user_text="提醒我开会",
            system_prompt="system",
            task="llm_chat",
            tool_metadata={},
            llm_rewrite_metadata={
                "bot_id": 10002,
                "task": "other",
                "tools_enabled": True,
                "tool_schemas": [{"function": {"name": "task__create"}}],
                "approval_consent": {"task.create": {}},
                "missing_required_params": {"task.create": ["run_at"]},
            },
        ),
        cfg=cfg,
    )
    disabled = submit_kernel.await_args.kwargs["metadata"]
    assert disabled["task"] == "llm_chat" and disabled["bot_id"] is None
    assert not disabled.get("tools_enabled") and not disabled.get("tool_schemas")
    assert not disabled.get("approval_consent") and not disabled.get("missing_required_params")
    assert disabled["agent_stage_plan"] == ["generate"] and disabled["tool_schema_count"] == 0


@pytest.mark.asyncio
async def test_serious_reply_budget_reaches_responses_provider_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.inference_params import chat_reply_token_budget
    from pallas.product.llm.provider_client import messages_to_responses_payload
    from pallas.product.llm.tool_loop import inference_options_from_metadata

    submit_kernel = AsyncMock(return_value=ChatSubmitResult(task_id="task-serious", status="processing", ok=True))
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)
    monkeypatch.setattr(
        "pallas.product.llm.assembler.assemble_tool_bundle",
        lambda **_kwargs: {"tools_enabled": False, "tool_schemas": []},
    )

    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-serious-budget",
            session_id="sess-serious-budget",
            user_text="我有点难过，想认真聊聊",
            system_prompt="system",
            task="llm_chat",
            token_count=chat_reply_token_budget("serious"),
        ),
        cfg=LlmConfig(use_unified_chat_api=True, llm_chat_enabled=True),
    )

    assert result.ok is True
    metadata = submit_kernel.await_args.kwargs["metadata"]
    options = inference_options_from_metadata(metadata)
    payload = messages_to_responses_payload(
        submit_kernel.await_args.kwargs["messages"],
        model="gpt-5",
        options=options,
        tools=None,
    )
    assert metadata["token_count"] == 256
    assert payload["max_output_tokens"] == 256


@pytest.mark.asyncio
async def test_tool_reply_budget_reaches_anthropic_provider_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.inference_params import chat_reply_token_budget
    from pallas.product.llm.provider_client import messages_to_anthropic_payload
    from pallas.product.llm.tool_loop import inference_options_from_metadata

    submit_kernel = AsyncMock(return_value=ChatSubmitResult(task_id="task-tool", status="processing", ok=True))
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)
    monkeypatch.setattr(
        "pallas.product.llm.assembler.assemble_tool_bundle",
        lambda **_kwargs: {
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "lookup", "parameters": {}}}],
        },
    )

    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-tool-budget",
            session_id="sess-tool-budget",
            user_text="帮我查一下",
            system_prompt="system",
            task="llm_chat",
            token_count=chat_reply_token_budget("tool"),
        ),
        cfg=LlmConfig(use_unified_chat_api=True, llm_chat_enabled=True),
    )

    assert result.ok is True
    metadata = submit_kernel.await_args.kwargs["metadata"]
    options = inference_options_from_metadata(metadata)
    payload = messages_to_anthropic_payload(
        submit_kernel.await_args.kwargs["messages"],
        model="claude-sonnet-4-5",
        options=options,
        tools=metadata["tool_schemas"],
    )
    assert metadata["token_count"] == 512
    assert payload["max_tokens"] == 512


@pytest.mark.asyncio
async def test_submit_chat_task_kernel_uses_pg_session_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.models import ChatCompletionMessage

    async def fake_build_messages(*args, **kwargs):
        return [
            ChatCompletionMessage(role="user", content="历史"),
            ChatCompletionMessage(role="assistant", content="嗯"),
            ChatCompletionMessage(role="user", content="【用户消息】你好"),
        ]

    submit_kernel = AsyncMock(return_value=ChatSubmitResult(task_id="task-pg", status="processing", ok=True))
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: True)
    monkeypatch.setattr("pallas.product.llm.client.build_llm_chat_messages", fake_build_messages)

    cfg = LlmConfig(use_unified_chat_api=True, llm_chat_enabled=True, llm_governance_enabled=False)
    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-pg",
            session_id="sess-stable",
            user_text="你好",
            system_prompt="system",
            bot_id=10001,
            group_id=20002,
            user_id=30003,
        ),
        cfg=cfg,
    )
    assert result.ok is True
    assert submit_kernel.await_args.kwargs["metadata"]["pg_session"] is True
    assert len(submit_kernel.await_args.kwargs["messages"]) == 3
    assert submit_kernel.await_args.kwargs["messages"][-1]["role"] == "user"


@pytest.mark.asyncio
async def test_submit_chat_task_does_not_rebudget_prepared_messages_after_config_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    submit_kernel = AsyncMock(return_value=ChatSubmitResult(task_id="task-prepared", status="processing", ok=True))
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)
    monkeypatch.setattr(
        "pallas.product.llm.client.get_llm_config",
        lambda: LlmConfig(llm_chat_enabled=True, llm_governance_enabled=False, llm_chat_char_budget=1),
    )
    prepared_messages = [
        ChatCompletionMessage(role="user", content="【群环境摘录】\n群友消息"),
        ChatCompletionMessage(role="user", content="【用户消息】当前提问"),
    ]
    task_snapshot = {"ambient_turns": [{"turn_id": "ambient:1"}]}

    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-prepared",
            session_id="sess-prepared",
            user_text="当前提问",
            system_prompt="系统提示",
            prepared_messages=prepared_messages,
        )
    )

    assert result.ok is True
    submitted = submit_kernel.await_args.kwargs["messages"]
    assert submitted == [item.model_dump() for item in prepared_messages]
    assert task_snapshot["ambient_turns"]


@pytest.mark.asyncio
async def test_resolve_chat_messages_passes_short_social_history_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.models import ChatCompletionMessage

    build_messages = AsyncMock(return_value=[ChatCompletionMessage(role="user", content="【用户消息】没绷住")])
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: True)
    monkeypatch.setattr("pallas.product.llm.client.build_llm_chat_messages", build_messages)

    await resolve_chat_messages(
        ChatSubmitRequest(
            request_id="req-social-history",
            session_id="sess-social-history",
            user_text="没绷住",
            system_prompt="system",
            bot_id=10001,
            group_id=20002,
            user_id=30003,
            include_session_history=False,
        ),
        cfg=LlmConfig(llm_chat_enabled=True),
    )

    assert build_messages.await_args.kwargs["include_history"] is False


@pytest.mark.asyncio
async def test_resolve_chat_messages_passes_bounded_recent_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.models import ChatCompletionMessage

    build_messages = AsyncMock(return_value=[ChatCompletionMessage(role="user", content="【用户消息】继续讲")])
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: True)
    monkeypatch.setattr("pallas.product.llm.client.build_llm_chat_messages", build_messages)

    await resolve_chat_messages(
        ChatSubmitRequest(
            request_id="req-recent-pair",
            session_id="sess-recent-pair",
            user_text="继续讲",
            system_prompt="system",
            bot_id=10001,
            group_id=20002,
            user_id=30003,
            include_session_history=True,
            session_history_limit=None,
            include_group_ambient_history=False,
        ),
        cfg=LlmConfig(llm_chat_enabled=True),
    )

    assert build_messages.await_args.kwargs["history_limit"] is None
    assert build_messages.await_args.kwargs["include_group_ambient"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current_text", "group_target", "expected_speakers"),
    [
        ("你觉得今天去哪里买路由器？", True, [11]),
        ("推荐一下路由器", True, [11]),
        ("怎么配置打印机？", True, []),
        ("他说的路由器是哪款？", True, [10, 11, 12]),
        ("后来路由器怎么说？", True, [10, 11, 12]),
        ("总结一下群聊", True, [10, 11, 12]),
        ("你觉得怎么样？", True, [10, 11, 12]),
        ("牛牛这是谁？", True, [10, 11, 12]),
        ("这么多单", True, [10, 11, 12]),
        ("牛牛什么意思？", True, [10, 11, 12]),
        ("你觉得今天去哪里买路由器？", False, [10, 11, 12]),
    ],
)
async def test_build_group_messages_filters_ambient_for_direct_topic(
    monkeypatch: pytest.MonkeyPatch, current_text: str, group_target: bool, expected_speakers: list[int]
) -> None:
    ambient_texts = {
        10: "今天签到成功",
        11: "路由器在数码城有售",
        12: "你觉得今天适合听音乐吗？我推荐这首歌",
        13: "被停用的路由器摘录",
        30003: "路由器是我昨天提到的",
    }
    ambient = [
        LlmChatTurn(role="user", content=content, user_id=speaker, created_at=1)
        for speaker, content in ambient_texts.items()
    ]
    monkeypatch.setattr("pallas.product.llm.session_store.list_group_ambient_messages", AsyncMock(return_value=ambient))
    monkeypatch.setattr("pallas.product.llm.injection_feedback._ambient_blacklist", lambda *_: ["被停用的路由器摘录"])
    history = [LlmChatTurn(role="assistant", content="这是选中的历史回复", user_id=30003, created_at=1)]
    snapshot: list[dict[str, object]] = []
    tokens: list[str] = []

    messages = await build_llm_chat_messages(
        10001,
        20002,
        30003,
        current_text,
        cfg=LlmConfig(llm_chat_enabled=True, llm_session_enabled=True, llm_session_group_ambient_enabled=True),
        selected_history=history,
        group_target=group_target,
        ambient_turns_out=snapshot,
        ambient_message_token_out=tokens,
    )

    assert [turn["user_id"] for turn in snapshot] == expected_speakers
    assert [turn["text_preview"] for turn in snapshot] == [ambient_texts[speaker] for speaker in expected_speakers]
    assert messages[-2].content.endswith(history[0].content)
    assert messages[-1].content.endswith(current_text)
    if expected_speakers:
        assert len(messages) == 3
        assert tokens == [messages[0].source_token]
        for speaker, content in ambient_texts.items():
            assert (content in messages[0].content) == (speaker in expected_speakers)
    else:
        assert len(messages) == 2
        assert tokens == []


@pytest.mark.asyncio
async def test_submit_chat_task_metadata_includes_runtime_state_summary_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    submit_kernel = AsyncMock(return_value=ChatSubmitResult(task_id="task-sum", status="processing", ok=True))
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)

    cfg = LlmConfig(
        use_unified_chat_api=True,
        llm_chat_enabled=True,
        llm_session_enabled=True,
        llm_session_summary_enabled=True,
        llm_session_summary_threshold=24,
        llm_session_summary_keep_messages=6,
    )
    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-sum",
            session_id="sess-sum",
            user_text="你好",
            system_prompt="system",
            bot_id=10001,
            group_id=20002,
            user_id=30003,
        ),
        cfg=cfg,
    )
    assert result.ok is True
    metadata = submit_kernel.await_args.kwargs["metadata"]
    assert metadata["runtime_state_summary_enabled"] is True
    assert metadata["session_summary"] == {
        "enabled": True,
        "threshold": 24,
        "keep_messages": 6,
    }


@pytest.mark.asyncio
async def test_submit_chat_task_metadata_disables_summary_when_session_off(monkeypatch: pytest.MonkeyPatch) -> None:
    submit_kernel = AsyncMock(return_value=ChatSubmitResult(task_id="task-sum-off", status="processing", ok=True))
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)

    cfg = LlmConfig(
        use_unified_chat_api=True,
        llm_chat_enabled=True,
        llm_session_enabled=False,
        llm_session_summary_enabled=True,
    )
    await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-sum-off",
            session_id="sess-sum-off",
            user_text="你好",
            system_prompt="system",
            bot_id=10001,
            group_id=20002,
            user_id=30003,
        ),
        cfg=cfg,
    )
    metadata = submit_kernel.await_args.kwargs["metadata"]
    assert metadata["runtime_state_summary_enabled"] is False
    assert "session_summary" not in metadata


@pytest.mark.asyncio
async def test_delete_llm_chat_session_unified(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class FakeResponse:
        status_code = 200

    async def fake_delete(url: str, **kwargs):
        captured["url"] = url
        return FakeResponse()

    monkeypatch.setattr("pallas.product.llm.client.HTTPXClient.delete", fake_delete)

    ok = await delete_llm_chat_session("bot_group", cfg=LlmConfig(use_unified_chat_api=True))
    assert ok is True
    assert captured["url"] == "http://127.0.0.1:9099/api/v1/chat/completions/session/bot_group"


@pytest.mark.asyncio
async def test_submit_chat_task_schedules_kernel_when_snapshot_persistence_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from pallas.core.foundation.config import repo_settings

    settings_path = tmp_path / "webui.json"
    settings_path.write_text(
        json.dumps({"env": {"LLM_RUNTIME_SNAPSHOT_ENABLED": "true"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(repo_settings, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(repo_settings, "repo_webui_settings_path", lambda: settings_path)
    monkeypatch.setattr(repo_settings, "repo_env_path", lambda: tmp_path / "missing.env")
    monkeypatch.setattr(repo_settings, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(repo_settings, "nonebot_repo_dotenv_environment", lambda: "prod")
    monkeypatch.delenv("LLM_RUNTIME_SNAPSHOT_ENABLED", raising=False)
    submit_kernel = AsyncMock(return_value=ChatSubmitResult(task_id="task-snap-fail", status="processing", ok=True))
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path / "runtime")

    def broken_snapshot_path(*_args, **_kwargs):
        raise OSError("snapshot path unavailable")

    monkeypatch.setattr("pallas.product.llm.runtime_debug.request_snapshot_write_path", broken_snapshot_path)

    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-snap-fail",
            session_id="sess-snap-fail",
            user_text="你好",
            system_prompt="system",
            bot_id=10001,
            group_id=20002,
            user_id=30003,
        ),
        cfg=LlmConfig(
            use_unified_chat_api=True,
            llm_chat_enabled=True,
            llm_governance_enabled=False,
            llm_runtime_snapshot_enabled=True,
        ),
    )

    assert result.ok is True
    assert submit_kernel.await_count == 1
    metadata = submit_kernel.await_args.kwargs["metadata"]
    assert metadata["runtime_debug"]["request_snapshot_id"] is None
    assert metadata["runtime_debug"]["replay_enabled"] is False


@pytest.mark.asyncio
async def test_submit_chat_task_writes_snapshot_only_when_opted_in(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from pallas.core.foundation.config import repo_settings

    settings_path = tmp_path / "webui.json"
    settings_path.write_text(
        json.dumps({"env": {"LLM_RUNTIME_SNAPSHOT_ENABLED": "true"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(repo_settings, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(repo_settings, "repo_webui_settings_path", lambda: settings_path)
    monkeypatch.setattr(repo_settings, "repo_env_path", lambda: tmp_path / "missing.env")
    monkeypatch.setattr(repo_settings, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(repo_settings, "nonebot_repo_dotenv_environment", lambda: "prod")
    monkeypatch.delenv("LLM_RUNTIME_SNAPSHOT_ENABLED", raising=False)
    submit_kernel = AsyncMock(return_value=ChatSubmitResult(task_id="task-snapshot", status="processing", ok=True))
    monkeypatch.setattr("pallas.product.llm.kernel_runner.submit_kernel_llm_chat_task", submit_kernel)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)

    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-snapshot",
            session_id="sess-snapshot",
            user_text="你好",
            system_prompt="system",
            bot_id=10001,
            group_id=20002,
            user_id=30003,
        ),
        cfg=LlmConfig(
            use_unified_chat_api=True,
            llm_chat_enabled=True,
            llm_governance_enabled=False,
            llm_runtime_snapshot_enabled=True,
        ),
    )

    metadata = submit_kernel.await_args.kwargs["metadata"]
    assert result.ok is True
    assert metadata["runtime_debug"]["request_snapshot_id"].startswith("reqsnap_")
    assert metadata["runtime_debug"]["replay_enabled"] is True
    assert len(list(tmp_path.glob("request_snapshots-*-v2-*.jsonl"))) == 1


@pytest.mark.asyncio
async def test_submit_chat_task_rejects_when_llm_chat_disabled() -> None:
    cfg = LlmConfig(llm_chat_enabled=False)
    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-off",
            session_id="sess-off",
            user_text="你好",
            system_prompt="system",
        ),
        cfg=cfg,
    )
    assert result.ok is False
    assert result.status == "llm_chat_disabled"


@pytest.mark.asyncio
async def test_submit_chat_task_rejects_empty_user_text() -> None:
    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-2",
            session_id="sess-2",
            user_text="   ",
            system_prompt="system",
        ),
        cfg=LlmConfig(llm_chat_enabled=True),
    )
    assert result.ok is False
    assert result.status == "empty_user_message"


def test_resolve_llm_chat_enabled_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.availability import is_drunk_chat_enabled
    from pallas.product.llm.config import (
        clear_llm_config_cache,
        resolve_legacy_rwkv_drunk_chat_enabled,
        resolve_llm_chat_enabled,
    )


    def set_env(values: dict[str, str | None]) -> None:
        def fake_raw(key: str) -> str | None:
            return values.get(key)

        monkeypatch.setattr("pallas.product.llm.config.repo_env_raw_value", fake_raw)
        clear_llm_config_cache()

    set_env({"LLM_CHAT_ENABLED": "false", "CHAT_ENABLE": "true"})
    assert resolve_llm_chat_enabled() is False
    assert resolve_legacy_rwkv_drunk_chat_enabled() is True
    assert is_drunk_chat_enabled() is True

    set_env({"CHAT_ENABLE": "true"})
    assert resolve_llm_chat_enabled() is False
    assert resolve_legacy_rwkv_drunk_chat_enabled() is True
    assert is_drunk_chat_enabled() is True

    set_env({"LLM_CHAT_ENABLE": "false", "CHAT_ENABLE": "true"})
    assert resolve_llm_chat_enabled() is False
    assert resolve_legacy_rwkv_drunk_chat_enabled() is True

    set_env({"LLM_CHAT_ENABLED": "true", "CHAT_ENABLE": "true"})
    assert resolve_llm_chat_enabled() is True
    assert resolve_legacy_rwkv_drunk_chat_enabled() is True
    assert is_drunk_chat_enabled() is True

    set_env({"LLM_CHAT_ENABLED": "true", "CHAT_ENABLE": "false"})
    assert resolve_llm_chat_enabled() is True
    assert resolve_legacy_rwkv_drunk_chat_enabled() is False

    set_env({})
    assert resolve_llm_chat_enabled() is False
    assert resolve_legacy_rwkv_drunk_chat_enabled() is False


@pytest.mark.asyncio
async def test_chat_history_redacts_current_secret_after_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_session_enabled=True)
    for secret in ("example-first-value", "example-rotated-value"):
        monkeypatch.setenv("PALLAS_TEST_CHAT_SECRET", secret)
        history = [LlmChatTurn(role="user", content=f"历史 {secret}", user_id=3, created_at=1)]
        messages = await build_llm_chat_messages(
            1, 2, 3, f"当前 {secret}", cfg=cfg, selected_history=history, include_group_ambient=False
        )
        assert len(messages) == 2
        assert all(secret not in message.content and "[已屏蔽]" in message.content for message in messages)


def test_feedback_ranking_and_ambient_follow_ledger_changes(tmp_path, monkeypatch):
    import json
    import time

    from pallas.product.llm import injection_feedback as feedback
    from pallas.product.llm.memory.inject import rank_memory_hits_by_feedback

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    path = feedback.outcomes_path()
    hits = [{"id": 1, "score": 5}, {"id": 2, "score": 4}]
    turns = [{"content": "禁用摘录"}]
    now = int(time.time())
    row = {
        "bot_id": 1,
        "group_id": 2,
        "created_at": now,
        "blacklist_phrases": ["禁用摘录"],
        "decisions": [{"kind": "memory", "source_id": "memory:1", "score": -2}],
    }
    line = json.dumps(row) + "\n"
    path.write_text(line)
    assert rank_memory_hits_by_feedback(hits, bot_id=1, group_id=2) == hits[::-1]
    assert feedback.filter_ambient_turns(1, 2, turns) == []
    assert feedback.filter_ambient_turns(1, 3, turns) == turns
    assert feedback.effective_source_score(1, 2, "memory", "memory:1", now=now + 30 * 86400) == -1
    with path.open("a") as handle:
        handle.write(line)
    assert rank_memory_hits_by_feedback(hits, bot_id=1, group_id=2) == hits[1:]
    replacement = tmp_path / "replacement"
    replacement.write_text(json.dumps(dict(row, undo=True)) + "\n")
    replacement.replace(path)
    assert feedback.filter_ambient_turns(1, 2, turns) == turns
    assert rank_memory_hits_by_feedback(hits, bot_id=1, group_id=2) == hits
    path.write_text(line)
    assert feedback.filter_ambient_turns(1, 2, turns) == []
    path.unlink()
    assert feedback.filter_ambient_turns(1, 2, turns) == turns
