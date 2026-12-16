from types import SimpleNamespace

import pytest

from pallas.product.llm.tools.wake_consent import wake_request


def test_wake_consent_requires_current_sender_and_explicit_request():
    event = SimpleNamespace(user_id=3, group_id=2, get_plaintext=lambda: "2分钟后提醒我喝水")
    assert wake_request(event, 2, 3) == ("task.wait", {"seconds": 120, "text": "喝水"})
    assert wake_request(event, 2, 4) is None
    assert wake_request(event, 4, 3) is None
    for text in ("不要2分钟后提醒我喝水", "他说2分钟后提醒我喝水", "2分钟后提醒我", "帮我查时间"):
        event.get_plaintext = lambda value=text: value
        assert wake_request(event, 2, 3) is None
    event.get_plaintext = lambda: "定时提醒 1800000000 开会"
    assert wake_request(event, 2, 3) == ("task.schedule", {"run_at": 1800000000, "text": "开会"})


@pytest.mark.asyncio
async def test_wake_only_approves_exact_arguments_once(tmp_path, monkeypatch):
    from pallas.product.llm.orchestration import task_store
    from pallas.product.llm.tool_experience_eval import (
        evaluation_runtime,
        final_reply,
        multi_tool_call,
        run_scripted_loop,
    )
    from pallas.product.llm.tools import registry
    from pallas.product.llm.tools.tasks import register_task_tools

    monkeypatch.setattr(registry, "_REGISTRY", [])
    monkeypatch.setattr(registry, "_REGISTERED_NAMES", set())
    monkeypatch.setattr(task_store, "_path", lambda: tmp_path / "tasks.json")
    with evaluation_runtime(tmp_path):
        register_task_tools()
        meta = registry.tool_metadata_for_chat(
            task="llm_chat", user_text="2分钟后提醒我喝水", bot_id=1, group_id=2, user_id=3, wake_tool="task.wait"
        )
        assert "task__wait" in {item["function"]["name"] for item in meta["tool_schemas"]}
        meta["wake_consent"] = {"task.wait": {"seconds": 120, "text": "喝水"}}
        calls = multi_tool_call([
            ("wrong", "task__wait", '{"seconds":120,"text":"开会"}'),
            ("first", "task__wait", '{"seconds":"120","text":"喝水"}'),
            ("again", "task__wait", '{"seconds":120,"text":"喝水"}'),
        ])
        result = await run_scripted_loop(meta, "2分钟后提醒我喝水", [calls, final_reply("已安排")])
        assert result["assistant"]["_agent_trace"]["duplicate_tool_call_blocked"] == 1
        (task,) = task_store.list_tasks()
        assert task.name == "task.wait"
        assert task.payload == {"text": "喝水"}
