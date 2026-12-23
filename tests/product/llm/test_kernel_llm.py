"""Bot 内核 LLM：provider_client / tool_loop / submit 分支。"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.config import LlmConfig, clear_llm_config_cache
from pallas.product.llm.models import ChatSubmitRequest
from pallas.product.llm.provider_client import chat_completions_url, complete_chat_message
from pallas.product.llm.submit_gate import assess_llm_kernel_submit_gate, user_message_for_submit_status
from pallas.product.llm.tool_loop import complete_with_tool_loop, parse_tool_arguments


def _allow_live_llm_gate(monkeypatch: pytest.MonkeyPatch, cfg: LlmConfig) -> None:
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))


@pytest.mark.asyncio
@pytest.mark.parametrize("system_prompt", [None, "基础人格"])
async def test_tool_loop_keeps_one_system_message_when_background_events_arrive(
    monkeypatch: pytest.MonkeyPatch,
    system_prompt: str | None,
) -> None:
    seen: list[list[dict[str, Any]]] = []

    async def fake_complete(messages, **_kwargs):
        seen.append(messages)
        return {"role": "assistant", "content": "收到"}

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    monkeypatch.setattr(
        "pallas.product.llm.tools.background.drain_background_tool_events",
        lambda _context: [{"tool": "demo.lookup", "result": "完成"}],
    )

    content, _assistant = await complete_with_tool_loop(
        system_prompt=system_prompt,
        messages=[{"role": "user", "content": "查一下"}],
        metadata={"bot_id": 1, "group_id": 2, "user_id": 3},
        cfg=LlmConfig(
            llm_base_url="http://example.test/v1",
            llm_model="demo",
            llm_tools_enabled=False,
        ),
    )

    assert content == "收到"
    systems = [message for message in seen[0] if message.get("role") == "system"]
    assert len(systems) == 1
    assert "【工具上下文】" in systems[0]["content"]
    assert "demo.lookup" in systems[0]["content"]
    from pallas.product.llm.assembler import ChatPromptAssembler, ToolPromptContext

    attach = ChatPromptAssembler.with_tool_context
    tools = ToolPromptContext(action_tools_enabled=True)
    assembled = attach("基础人格", tools)
    assert attach(assembled, tools) == assembled
    assert "demo.lookup" in attach(assembled, ToolPromptContext(background_events=["demo.lookup"]))
    if system_prompt:
        assert "基础人格" in systems[0]["content"]


@pytest.mark.asyncio
async def test_tool_loop_normalizes_nonleading_system_message_before_tool_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[dict[str, Any]]] = []

    async def fake_complete(messages, **_kwargs):
        seen.append(messages)
        return {"role": "assistant", "content": "收到"}

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    monkeypatch.setattr(
        "pallas.product.llm.tools.background.drain_background_tool_events",
        lambda _context: [{"tool": "demo.lookup", "result": "完成"}],
    )

    await complete_with_tool_loop(
        system_prompt=None,
        messages=[
            {"role": "user", "content": "查一下"},
            {"role": "system", "content": "已有规则"},
        ],
        metadata={"bot_id": 1, "group_id": 2, "user_id": 3},
        cfg=LlmConfig(
            llm_base_url="http://example.test/v1",
            llm_model="demo",
            llm_tools_enabled=False,
        ),
    )

    assert [message["role"] for message in seen[0]] == ["system", "user"]
    assert "已有规则" in seen[0][0]["content"]
    assert "【工具上下文】" in seen[0][0]["content"]


def test_model_discovery_keeps_declared_modalities_only():
    from pallas.product.llm.provider_client.models import parse_openai_models_payload

    models = parse_openai_models_payload({"data": [
        {"id": "multimodal", "architecture": {"input_modalities": ["text", "image", "unknown"]}},
        {"id": "plain"},
        {"id": "example", "capabilities": {"vision": True, "audio": False}},
    ]})
    assert models == ["multimodal", "plain", "example"]
    assert models.capabilities == {"multimodal": ["text", "image"], "example": ["image"]}


@pytest.mark.asyncio
async def test_list_openai_compatible_models(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.provider_client import list_openai_compatible_models, parse_openai_models_payload

    assert parse_openai_models_payload({"data": [{"id": "a"}, {"id": "b"}]}) == ["a", "b"]

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {"data": [{"id": "deepseek-chat"}]}

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def get(self, url: str, headers: dict | None = None, timeout=None):
            assert url.endswith("/models")
            assert headers is not None
            assert "Authorization" in headers
            return FakeResponse()

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    models = await list_openai_compatible_models("https://api.example.com/v1", "sk-test")
    assert models == ["deepseek-chat"]


@pytest.mark.asyncio
async def test_list_ollama_native_models_uses_tags_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.provider_client import list_openai_compatible_models

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {"models": [{"name": "glm-5.3-flash"}]}

    class FakeClient:
        async def get(self, url: str, headers: dict | None = None, **_kwargs):
            assert url == "https://ollama.example/api/tags"
            assert headers == {
                "Content-Type": "application/json",
                "Authorization": "Bearer ollama-key",
            }
            return FakeResponse()

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    models = await list_openai_compatible_models(
        "https://ollama.example",
        "ollama-key",
        request_method="ollama_chat",
    )
    assert models == ["glm-5.3-flash"]


@pytest.mark.asyncio
async def test_probe_provider_models_uses_ollama_tags_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.provider_client import probe_provider_models

    class FakeResponse:
        status_code = 200

    class FakeClient:
        async def get(self, url: str, headers: dict | None = None, **_kwargs):
            assert url == "https://ollama.example/api/tags"
            assert headers == {
                "Content-Type": "application/json",
                "Authorization": "Bearer ollama-key",
            }
            return FakeResponse()

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    monkeypatch.setattr(
        "pallas.product.llm.providers_store.resolve_endpoint_for_task",
        lambda _task: SimpleNamespace(
            base_url="https://ollama.example",
            api_key="ollama-key",
            request_method="ollama_chat",
        ),
    )

    result = await probe_provider_models(cfg=LlmConfig())
    assert result["ok"] is True
    assert result["url"] == "https://ollama.example/api/tags"


@pytest.mark.asyncio
async def test_fetch_provider_models_bot_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.model_admin import fetch_provider_models

    async def fake_list(
        base_url: str, api_key: str = "", *, timeout_sec: float = 15.0, request_method: str | None = None
    ):
        assert base_url.startswith("https://api.siliconflow.cn")
        assert api_key == "sk-x"
        assert request_method in (None, "", "chat_completions")
        return ["Qwen/Qwen2.5-7B-Instruct"]

    monkeypatch.setattr(
        "pallas.product.llm.provider_client.list_openai_compatible_models",
        fake_list,
    )
    result = await fetch_provider_models(
        "siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-x",
        kind="openai-compatible",
    )
    assert result["ok"] is True
    assert result["source"] == "openai"
    assert result["models"] == ["Qwen/Qwen2.5-7B-Instruct"]


@pytest.mark.asyncio
async def test_fetch_provider_models_ollama_native_source(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.model_admin import fetch_provider_models

    async def fake_list(
        base_url: str, api_key: str = "", *, timeout_sec: float = 15.0, request_method: str | None = None
    ):
        assert base_url == "https://ollama.example"
        assert api_key == "ollama-key"
        assert request_method == "ollama_chat"
        return ["glm-5.3-flash"]

    monkeypatch.setattr("pallas.product.llm.provider_client.list_openai_compatible_models", fake_list)
    result = await fetch_provider_models(
        "ollama",
        base_url="https://ollama.example",
        api_key="ollama-key",
        kind="remote",
        request_method="ollama_chat",
    )
    assert result["ok"] is True
    assert result["source"] == "ollama"
    assert result["models"] == ["glm-5.3-flash"]


@pytest.mark.asyncio
async def test_fetch_provider_models_requires_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.model_admin import fetch_provider_models

    result = await fetch_provider_models(
        "siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="",
        kind="openai-compatible",
        cfg=LlmConfig(llm_base_url="", llm_api_key=""),
    )
    assert result["ok"] is False
    assert "API Key" in result["error"]


def test_chat_completions_url_normalizes_v1() -> None:
    assert chat_completions_url("http://127.0.0.1:11434/v1") == "http://127.0.0.1:11434/v1/chat/completions"
    assert chat_completions_url("http://127.0.0.1:11434") == "http://127.0.0.1:11434/v1/chat/completions"


def test_chat_completions_url_openai_suffix() -> None:
    assert (
        chat_completions_url("https://generativelanguage.googleapis.com/v1beta/openai")
        == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )


def test_anthropic_payload_conversion() -> None:
    from pallas.product.llm.provider_client import (
        anthropic_messages_url,
        messages_to_anthropic_payload,
        parse_anthropic_message,
        resolve_request_method,
    )

    assert resolve_request_method("chat_completions", "https://api.anthropic.com") == "anthropic_messages"
    assert resolve_request_method("chat_completions", "https://openrouter.ai/api/v1") == "chat_completions"
    assert anthropic_messages_url("https://api.anthropic.com") == "https://api.anthropic.com/v1/messages"

    payload = messages_to_anthropic_payload(
        [
            {"role": "system", "content": "be helpful"},
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": '{"q":"amiya"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        ],
        model="claude-sonnet-4-5",
        options={},
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "lookup",
                    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
                },
            }
        ],
    )
    assert payload["model"] == "claude-sonnet-4-5"
    assert payload["max_tokens"] == 8192
    assert payload["system"] == "be helpful"
    assert payload["tools"][0]["name"] == "lookup"
    assert payload["tools"][0]["input_schema"]["properties"]["q"]["type"] == "string"
    assert payload["messages"][0] == {"role": "user", "content": "hi"}
    assert payload["messages"][1]["role"] == "assistant"
    assert payload["messages"][1]["content"][0]["type"] == "tool_use"
    assert payload["messages"][1]["content"][0]["input"] == {"q": "amiya"}
    assert payload["messages"][2]["role"] == "user"
    assert payload["messages"][2]["content"][0]["type"] == "tool_result"

    message = parse_anthropic_message({
        "content": [
            {"type": "text", "text": "done"},
            {"type": "tool_use", "id": "tu_1", "name": "lookup", "input": {"q": "x"}},
        ]
    })
    assert message["content"] == "done"
    assert message["tool_calls"][0]["function"]["name"] == "lookup"
    assert message["tool_calls"][0]["function"]["arguments"] == '{"q": "x"}'


def test_anthropic_payload_converts_openai_vision_blocks() -> None:
    from pallas.product.llm.provider_client import messages_to_anthropic_payload

    payload = messages_to_anthropic_payload(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看看"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,aGk="},
                    },
                ],
            }
        ],
        model="claude-sonnet-4-5",
        options={},
        tools=None,
    )

    assert payload["messages"][0]["content"] == [
        {"type": "text", "text": "看看"},
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": "aGk=",
            },
        },
    ]


def test_anthropic_payload_accepts_remote_and_case_insensitive_image_urls() -> None:
    from pallas.product.llm.provider_client import messages_to_anthropic_payload

    payload = messages_to_anthropic_payload(
        [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": "https://example.com/photo.png"}},
                    {"type": "image_url", "image_url": {"url": "data:IMAGE/PNG;BASE64,aGk="}},
                ],
            }
        ],
        model="claude-sonnet-4-5",
        options={},
        tools=None,
    )

    assert payload["messages"][0]["content"] == [
        {
            "type": "image",
            "source": {"type": "url", "url": "https://example.com/photo.png"},
        },
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": "aGk=",
            },
        },
    ]


def test_parse_tool_arguments_json() -> None:
    assert parse_tool_arguments('{"name":"amiya"}') == {"name": "amiya"}
    assert parse_tool_arguments({"x": 1}) == {"x": 1}
    assert parse_tool_arguments("not-json") == {}


def test_kernel_submit_gate_requires_provider(tmp_path, monkeypatch) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    from pallas.product.llm.providers_store import clear_providers_store_cache

    clear_providers_store_cache()
    clear_llm_config_cache()

    cfg = LlmConfig(llm_base_url="", llm_model="")
    result = assess_llm_kernel_submit_gate(cfg)
    assert result.allowed is False
    assert result.status == "provider_not_configured"
    assert user_message_for_submit_status("provider_not_configured")

    ok = assess_llm_kernel_submit_gate(LlmConfig(llm_base_url="http://127.0.0.1:11434/v1", llm_model="qwen2.5:7b"))
    assert ok.allowed is True


@pytest.mark.asyncio
async def test_complete_chat_message_parses_openai_response(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"role": "assistant", "content": "你好"}}]}

    class FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def post(
            self, url: str, json: dict[str, Any] | None = None, headers: dict | None = None, timeout=None
        ) -> FakeResponse:
            assert url.endswith("/chat/completions")
            assert json is not None
            assert json["model"] == "demo"
            assert "stream" not in json
            return FakeResponse()

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    cfg = LlmConfig(
        llm_base_url="http://example.test/v1",
        llm_api_key="sk-test",
        llm_model="demo",
        chat_timeout_sec=5.0,
        llm_chat_enabled=True,
    )
    message = await complete_chat_message(
        [{"role": "user", "content": "hi"}],
        model="demo",
        base_url="http://example.test/v1",
        api_key="sk-test",
        cfg=cfg,
    )
    assert message["content"] == "你好"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("inner_usage", "expected_usage"),
    [
        (None, {"prompt_tokens": 2, "completion_tokens": 1}),
        ({"prompt_tokens": 5, "completion_tokens": 3}, {"prompt_tokens": 5, "completion_tokens": 3}),
    ],
)
async def test_complete_chat_message_parses_cpa_envelope_usage(
    monkeypatch: pytest.MonkeyPatch,
    inner_usage: dict[str, int] | None,
    expected_usage: dict[str, int],
) -> None:
    outer_usage = {"prompt_tokens": 2, "completion_tokens": 1}
    wrapped_data: dict[str, Any] = {
        "choices": [{"message": {"role": "assistant", "content": "CPA 回复"}}]
    }
    if inner_usage is not None:
        wrapped_data["usage"] = inner_usage

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "application/json"}

        def json(self) -> dict[str, Any]:
            return {"success": True, "usage": outer_usage, "data": wrapped_data}

    class FakeClient:
        async def post(self, *args: Any, json: dict[str, Any] | None = None, **_kwargs) -> FakeResponse:
            assert json is not None and json["stream"] is True
            return FakeResponse()

    async def fake_client():
        return FakeClient()

    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    monkeypatch.setattr(
        "pallas.product.llm.provider_client._record_usage_from_payload",
        lambda data, **_kwargs: recorded.append(data),
    )
    cfg = LlmConfig(
        llm_base_url="http://example.test/v1",
        llm_api_key="sk-test",
        llm_model="demo",
        chat_timeout_sec=5.0,
        llm_chat_enabled=True,
    )
    message = await complete_chat_message(
        [{"role": "user", "content": "hi"}],
        model="demo",
        base_url="http://example.test/v1",
        api_key="sk-test",
        cfg=cfg,
        provider_id="cpa",
    )
    assert message["content"] == "CPA 回复"
    assert len(recorded) == 1
    assert recorded[0]["usage"] == expected_usage


@pytest.mark.asyncio
async def test_complete_chat_message_parses_cpa_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    body = (
        ': ping\n\n'
        'data: {"model":"vendor/model-c:real","choices":[{"index":0,"delta":{"content":"hello ",\n'
        'data: "reasoning_content":"draft "}}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_a",'
        '"type":"function","function":{"name":"search_","arguments":"{\\"q\\":"}}]}}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}],'
        '"usage":{"prompt_tokens":2}}\n\n'
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":1,"id":"call_b",'
        '"type":"function","function":{"name":"noop","arguments":"{}"}}]},'
        '"finish_reason":null}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{"content":"world","tool_calls":[{"index":0,'
        '"function":{"name":"docs","arguments":"\\"x\\"}"}}]}}]}\n\n'
        'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3}}\n\n'
        'data: [DONE]\n\n'
    ).replace("\n", "\r\n")
    recorded: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    monkeypatch.setattr("pallas.product.llm.provider_client.record_turn_event",
                        lambda **kw: events.append(kw))

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "text/event-stream; charset=utf-8"}
        text = body

    class FakeClient:
        async def post(self, url: str, json: dict[str, Any] | None = None, **_kwargs) -> FakeResponse:
            assert json is not None and json["stream"] is True
            return FakeResponse()

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    monkeypatch.setattr(
        "pallas.product.llm.provider_client._record_usage_from_payload",
        lambda data, **_kwargs: recorded.append(data),
    )
    cfg = LlmConfig(
        llm_base_url="http://example.test/v1",
        llm_api_key="sk-test",
        llm_model="demo",
        chat_timeout_sec=5.0,
        llm_chat_enabled=True,
    )
    message = await complete_chat_message(
        [{"role": "user", "content": "hi"}],
        model="demo",
        base_url="http://example.test/v1",
        api_key="sk-test",
        cfg=cfg,
        provider_id="cpa",
        telemetry_context={"turn_id": "a" * 32},
    )
    assert events[-1]["reported_model"] == "vendor/model-c:real"
    assert "_reported_model" not in message

    assert message["content"] == "hello world"
    assert message["reasoning_content"] == "draft "
    assert message["tool_calls"] == [
        {
            "id": "call_a",
            "type": "function",
            "function": {"name": "search_docs", "arguments": '{"q":"x"}'},
        },
        {"id": "call_b", "type": "function", "function": {"name": "noop", "arguments": "{}"}},
    ]
    assert len(recorded) == 1
    assert recorded[0] == {"usage": {"prompt_tokens": 7, "completion_tokens": 3}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        'data: {"choices":[{"index":0,"delta":{"content":"incomplete"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_a",'
        '"function":{"name":"search","arguments":"{\\"q\\":"}}]}}]}\n\ndata: [DONE]\n\n',
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_a",'
        '"function":{"name":"search","arguments":"{}"}}]},"finish_reason":"length"}]}\n\n'
        'data: [DONE]\n\n',
        'data: not-json\n\ndata: [DONE]\n\n',
        'event: error\ndata: {"error":{"message":"private response"}}\n\n',
    ],
)
async def test_complete_chat_message_rejects_invalid_cpa_stream(
    monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    class FakeResponse:
        status_code = 200
        headers = {"content-type": "text/event-stream"}
        text = body

    class FakeClient:
        async def post(self, *args: Any, **kwargs: Any) -> FakeResponse:
            return FakeResponse()

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    cfg = LlmConfig(
        llm_base_url="http://example.test/v1",
        llm_api_key="sk-test",
        llm_model="demo",
        chat_timeout_sec=5.0,
        llm_chat_enabled=True,
    )
    with pytest.raises(Exception, match="invalid provider payload|provider response incomplete"):
        await complete_chat_message(
            [{"role": "user", "content": "hi"}],
            model="demo",
            base_url="http://example.test/v1",
            api_key="sk-test",
            cfg=cfg,
            provider_id="cpa",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        'data: {"choices":[],"usage":{"prompt_tokens":2}}\n\n',
        'data: {"choices":[],"usage":{"prompt_tokens":2}}\n\n'
        'event: error\ndata: {"error":{"message":"private response"}}\n\n',
        'data: {"choices":[],"usage":{"prompt_tokens":2}}\n\n'
        'data: not-json\n\n',
        'data: {"choices":[],"usage":{"prompt_tokens":2}}\n\n'
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_a",'
        '"function":{"name":"search","arguments":"{"}}]}}]}\n\n'
        'data: [DONE]\n\n',
        'data: {"choices":[{"index":0,"delta":{"content":"partial"},'
        '"finish_reason":"length"}],"usage":{"prompt_tokens":2}}\n\n'
        'data: [DONE]\n\n',
    ],
)
async def test_complete_chat_message_rejects_cpa_stream_and_records_usage_once(
    monkeypatch: pytest.MonkeyPatch,
    body: str,
) -> None:
    class FakeResponse:
        status_code = 200
        headers = {"content-type": "text/event-stream"}
        text = body

    class FakeClient:
        async def post(self, *args: Any, **kwargs: Any) -> FakeResponse:
            return FakeResponse()

    async def fake_client():
        return FakeClient()

    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    monkeypatch.setattr(
        "pallas.product.llm.provider_client._record_usage_from_payload",
        lambda data, **_kwargs: recorded.append(data),
    )
    cfg = LlmConfig(
        llm_base_url="http://example.test/v1",
        llm_api_key="sk-test",
        llm_model="demo",
        chat_timeout_sec=5.0,
        llm_chat_enabled=True,
    )

    with pytest.raises(Exception, match="invalid provider payload|provider response incomplete"):
        await complete_chat_message(
            [{"role": "user", "content": "hi"}],
            model="demo",
            base_url="http://example.test/v1",
            api_key="sk-test",
            cfg=cfg,
            provider_id="cpa",
        )

    assert recorded == [{"usage": {"prompt_tokens": 2}}]


@pytest.mark.asyncio
async def test_complete_chat_message_ollama_native_maps_tools_images_and_thinking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payloads: list[dict[str, Any]] = []

    class FakeResponse:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"message": {"role": "assistant", "content": "收到"}}

    class FakeClient:
        async def post(self, url: str, json: dict[str, Any] | None = None, headers=None, **_kwargs) -> FakeResponse:
            assert url == "https://ollama.example/api/chat"
            assert headers == {
                "Content-Type": "application/json",
                "Authorization": "Bearer ollama-key",
            }
            assert json is not None
            payloads.append(json)
            return FakeResponse()

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    message = await complete_chat_message(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看看"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGk="}},
                ],
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": '{"q":"x"}'},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call-1",
                "content": '{"tool":"lookup","result":{"ok":true}}',
            },
        ],
        model="demo",
        base_url="https://ollama.example/v1",
        api_key="ollama-key",
        request_method="ollama_chat",
        options={"model_effort": "disable", "temperature": 0.2, "num_predict": 64},
        tools=tools,
        cfg=LlmConfig(llm_chat_enabled=True),
    )

    payload = payloads[0]
    assert "think" not in payload
    assert payload["tools"] == tools
    assert payload["messages"][0] == {"role": "user", "content": "看看", "images": ["aGk="]}
    assert payload["messages"][1]["tool_calls"][0]["function"]["arguments"] == {"q": "x"}
    assert payload["messages"][2]["tool_name"] == "lookup"
    assert "tool_call_id" not in payload["messages"][2]
    assert message["content"] == "收到"


@pytest.mark.asyncio
async def test_complete_chat_message_downgrades_incompatible_required_tool_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm.provider_client import clear_tool_choice_compatibility_cache

    clear_tool_choice_compatibility_cache()
    payloads: list[dict[str, Any]] = []

    class FakeResponse:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code
            self.text = (
                '{"error":{"message":'
                '"The tool_choice parameter does not support being set to required in thinking mode"}}'
                if status_code == 400
                else ""
            )
            self.content = self.text.encode()

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"role": "assistant", "content": "你好"}}]}

    class FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def post(
            self, url: str, json: dict[str, Any] | None = None, headers: dict | None = None, timeout=None
        ) -> FakeResponse:
            assert json is not None
            payloads.append(json)
            return FakeResponse(400 if len(payloads) == 1 else 200)

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    cfg = LlmConfig(chat_timeout_sec=5.0, llm_chat_enabled=True)
    tools = [{"type": "function", "function": {"name": "demo", "parameters": {"type": "object"}}}]

    first = await complete_chat_message(
        [{"role": "user", "content": "hi"}],
        model="demo",
        base_url="http://example.test/v1",
        api_key="sk-test",
        provider_id="demo-provider",
        options={"tool_choice": "required"},
        tools=tools,
        cfg=cfg,
    )
    assert first["content"] == "你好"
    assert [payload["tool_choice"] for payload in payloads] == ["required", "auto"]

    second = await complete_chat_message(
        [{"role": "user", "content": "again"}],
        model="demo",
        base_url="http://example.test/v1",
        api_key="sk-test",
        provider_id="demo-provider",
        options={"tool_choice": "required"},
        tools=tools,
        cfg=cfg,
    )
    assert second["content"] == "你好"
    assert payloads[-1]["tool_choice"] == "auto"


@pytest.mark.asyncio
@pytest.mark.parametrize("primary_failure", ["http_error", "no_output"])
async def test_complete_chat_message_falls_back_to_next_provider(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    primary_failure: str,
) -> None:
    from pallas.product.llm.providers_store import (
        clear_providers_store_cache,
        save_providers_document,
    )
    from pallas.product.llm.turn_budget import LlmTurnBudget
    from pallas.product.llm.turn_telemetry import build_turn_event

    events: list[dict[str, object]] = []
    monkeypatch.setattr("pallas.product.llm.provider_client.record_turn_event",
                        lambda **kw: events.append(build_turn_event(hash_key=b"test", **kw)))

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "primary",
                "kind": "remote",
                "base_url": "https://primary.example/v1",
                "api_key": "sk-primary",
                "default_model": "model-a",
            },
            {
                "id": "backup",
                "kind": "remote",
                "base_url": "https://backup.example/v1",
                "api_key": "sk-backup",
                "default_model": "model-b",
            },
        ],
        "routing": {"chain_fallback": ["primary", "backup"], "tasks": {"llm_chat": "primary"}},
    })

    seen_urls: list[str] = []

    class FailThenOkResponse:
        def __init__(self, *, ok: bool, empty: bool = False) -> None:
            self.status_code = 200 if ok or empty else 500
            self.text = "ok" if ok else "boom"
            self.content = self.text.encode()
            self.empty = empty

        def json(self) -> dict[str, Any]:
            if self.empty:
                return {"choices": []}
            return {"model": "vendor/model-b:actual",
                    "choices": [{"message": {"role": "assistant", "content": "fallback-ok"}}]}

    class FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def post(self, url: str, json: dict[str, Any] | None = None, headers: dict | None = None, timeout=None):
            seen_urls.append(url)
            if "primary.example" in url:
                return FailThenOkResponse(ok=False, empty=primary_failure == "no_output")
            assert json is not None
            assert json["model"] == "model-b"
            return FailThenOkResponse(ok=True)

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    turn_budget = LlmTurnBudget(max_http_attempts=4) if primary_failure == "no_output" else None
    message = await complete_chat_message(
        [{"role": "user", "content": "hi"}],
        model="",
        cfg=LlmConfig(chat_timeout_sec=5.0, llm_chat_enabled=True),
        task="llm_chat",
        turn_budget=turn_budget,
        telemetry_context={"turn_id": "a" * 32},
    )
    assert message["content"] == "fallback-ok"
    assert "_reported_model" not in message
    assert all(e["requested_provider"] == "primary" and e["requested_model"] == "model-a" for e in events)
    assert events[0]["provider"] == "primary" and events[0]["decision"] == "failed"
    assert "reported_model" not in events[0]
    assert events[-1]["provider"] == "backup" and events[-1]["model"] == "model-b"
    assert events[-1]["decision"] == "success" and events[-1]["reported_model"] == "vendor/model-b:actual"
    assert "example" not in str(events) and "sk-backup" not in str(events)
    assert len(seen_urls) == (3 if primary_failure == "no_output" else 2)
    assert "primary.example" in seen_urls[0]
    if primary_failure == "no_output":
        assert "primary.example" in seen_urls[1]
        assert "backup.example" in seen_urls[2]
        assert turn_budget.used_http_attempts == 3
    else:
        assert "backup.example" in seen_urls[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("primary_capabilities", "backup_capabilities"),
    [
        (["text", "image"], ["text"]),
        (["text"], ["text", "image"]),
    ],
)
async def test_provider_fallback_reprepares_messages_for_each_capability(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    primary_capabilities: list[str],
    backup_capabilities: list[str],
) -> None:
    from pallas.product.llm.providers_store import (
        clear_providers_store_cache,
        save_providers_document,
    )

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "vision-primary",
                "kind": "remote",
                "base_url": "https://vision-primary.example/v1",
                "api_key": "sk-primary",
                "default_model": "vision-model",
                "capabilities": primary_capabilities,
            },
            {
                "id": "text-backup",
                "kind": "remote",
                "base_url": "https://text-backup.example/v1",
                "api_key": "sk-backup",
                "default_model": "text-model",
                "capabilities": backup_capabilities,
            },
        ],
        "routing": {"chain_fallback": ["vision-primary", "text-backup"], "tasks": {"llm_chat": "vision-primary"}},
    })

    async def fake_fetch(_url: str) -> str:
        return "data:image/png;base64,aGk="

    monkeypatch.setattr("pallas.product.llm.vision_messages.fetch_image_data_uri", fake_fetch)
    seen_payloads: list[dict[str, Any]] = []

    class FailThenOkResponse:
        def __init__(self, *, ok: bool) -> None:
            self.status_code = 200 if ok else 500
            self.text = "ok" if ok else "boom"
            self.content = self.text.encode()

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"role": "assistant", "content": "fallback-ok"}}]}

    class FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def post(self, url: str, json: dict[str, Any] | None = None, headers=None, timeout=None):
            if "vision-primary.example" in url:
                return FailThenOkResponse(ok=False)
            assert json is not None
            seen_payloads.append(json)
            return FailThenOkResponse(ok=True)

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    content, _assistant = await complete_with_tool_loop(
        system_prompt=None,
        messages=[{"role": "user", "content": "现在呢"}],
        metadata={
            "task": "llm_chat",
            "group_timeline_images": [
                {"speaker": "兔兔", "text": "看这个", "url": "https://example.com/history.png"},
            ],
        },
        cfg=LlmConfig(chat_timeout_sec=5.0, llm_chat_enabled=True),
    )

    assert content == "fallback-ok"
    assert len(seen_payloads) == 1
    backup_messages = seen_payloads[0]["messages"]
    # 仅时间线历史图（当前消息无图）不随 provider 能力注入，即使 backup
    # 有图能力也保持纯文本（契约见 test_vision_messages 的
    # native_vision_plain_text_ignores_group_timeline_images 用例）。
    assert [item["role"] for item in backup_messages] == ["user"]
    assert backup_messages[0]["content"] == "现在呢"


@pytest.mark.asyncio
async def test_tool_loop_one_round(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}
    seen_second_messages: list[list[dict[str, Any]]] = []

    async def fake_complete(messages, *, model, options=None, tools=None, cfg=None, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "role": "assistant",
                "content": "",
                "reasoning_content": "plan-then-call",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "demo.echo", "arguments": '{"text":"ok"}'},
                    }
                ],
            }
        seen_second_messages.append(list(messages))
        return {"role": "assistant", "content": "最终回复"}

    async def fake_execute(name, arguments, *, context=None):
        assert name == "demo.echo"
        return {"ok": True, "result": {"echo": arguments}}

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    monkeypatch.setattr("pallas.product.llm.tool_loop.execute_tool_async", fake_execute)

    cfg = LlmConfig(
        llm_base_url="http://example.test/v1",
        llm_model="demo",
        llm_tools_enabled=True,
        llm_tools_max_rounds=3,
    )
    content, assistant = await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": "查一下"}],
        metadata={
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "demo.echo"}}],
            "selection_source": "selective+semantic",
            "soft_recall_confidence": 0,
            "semantic_recall_confidence": 88,
            "semantic_recall_candidates": [{"name": "demo.echo", "score": 88}],
            "bot_id": 1,
            "user_id": 2,
            "group_id": 3,
        },
        cfg=cfg,
    )
    assert content == "最终回复"
    assert calls["n"] == 2
    assistant_hist = next(
        (m for m in seen_second_messages[0] if m.get("role") == "assistant" and m.get("tool_calls")),
        None,
    )
    assert assistant_hist is not None
    assert assistant_hist.get("reasoning_content") == "plan-then-call"
    trace = assistant.get("_agent_trace") or {}
    assert trace.get("tool_call_count") == 1
    assert trace.get("tool_schema_count") == 1
    assert "demo.echo" in (trace.get("tool_names") or [])
    assert trace["tool_selection"] == {
        "source": "selective+semantic",
        "soft_recall_confidence": 0,
        "semantic_recall_confidence": 88,
        "semantic_recall_candidates": [{"name": "demo.echo", "score": 88}],
    }
    assert trace["rounds"][0]["calls"][0]["tool"] == "demo.echo"
    assert trace["rounds"][0]["calls"][0]["ok"] is True


@pytest.mark.asyncio
async def test_submit_chat_task_kernel_schedules_deliver(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_llm_config_cache()
    delivered: list[tuple[str, str, str]] = []

    cfg = LlmConfig(
        llm_base_url="http://example.test/v1",
        llm_model="demo",
        llm_chat_enabled=True,
        use_unified_chat_api=True,
        llm_governance_enabled=False,
        llm_tools_enabled=False,
    )
    _allow_live_llm_gate(monkeypatch, cfg)

    async def fake_complete(*, system_prompt, messages, metadata=None, cfg=None, **_kwargs):
        return "内核回复", {"role": "assistant", "content": "内核回复"}

    async def fake_deliver(
        task_id,
        *,
        status,
        text=None,
        agent_trace=None,
        record_runtime_trace=True,
        history_summary=None,
        history_keep_messages=None,
    ):
        delivered.append((task_id, status, text or ""))
        return {"message": "ok"}

    from pallas.product.llm.submit_gate import LlmSubmitGateResult

    async def allow_gate() -> LlmSubmitGateResult:
        return LlmSubmitGateResult(allowed=True)

    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.client.assess_llm_submit_gate", allow_gate)
    monkeypatch.setattr("pallas.product.llm.kernel_runner.complete_with_tool_loop", fake_complete)
    monkeypatch.setattr("pallas.product.llm.kernel_runner.deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr("pallas.product.llm.client.is_llm_session_store_available", lambda: False)
    monkeypatch.setattr("pallas.product.llm.tools.registry.tool_metadata_for_chat", lambda **kwargs: {})
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.append_request_snapshot", lambda **kwargs: "snap")

    from pallas.product.llm.client import submit_chat_task

    result = await submit_chat_task(
        ChatSubmitRequest(
            request_id="req-kernel-1",
            session_id="sess",
            user_text="你好",
            system_prompt="sys",
            bot_id=1,
            group_id=2,
            user_id=3,
            task="llm_chat",
        ),
        cfg=cfg,
    )
    assert result.ok is True
    assert result.task_id == "req-kernel-1"
    assert result.status == "processing"

    for _ in range(50):
        if delivered:
            break
        await asyncio.sleep(0.02)
    assert delivered == [("req-kernel-1", "success", "内核回复")]
    clear_llm_config_cache()


@pytest.mark.asyncio
async def test_kernel_delivers_approved_semantic_style_direct_candidate_without_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import kernel_runner
    from pallas.product.llm.repeater_semantic_style import clear_semantic_style_direct_quota_for_tests

    delivered: list[tuple[str, str, str]] = []
    cfg = LlmConfig(llm_chat_enabled=True, llm_persona_output_firewall={"enabled": False})
    _allow_live_llm_gate(monkeypatch, cfg)
    clear_semantic_style_direct_quota_for_tests()

    async def provider_must_not_run(**_kwargs):
        raise AssertionError("direct candidate must bypass provider")

    async def fake_deliver(task_id, *, status, text=None, **_kwargs):
        delivered.append((task_id, status, text or ""))
        return {"message": "ok"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", provider_must_not_run)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.append_runtime_trace", lambda **_kwargs: None)

    await kernel_runner.run_kernel_chat_job(
        "direct-candidate-task",
        system_prompt="sys",
        messages=[{"role": "user", "content": "又炸了"}],
        metadata={
            "bot_id": 99,
            "group_id": 42,
            "semantic_style_direct_candidate": "确实",
        },
        cfg=cfg,
    )

    assert delivered == [("direct-candidate-task", "success", "确实")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("global_enabled", "scope_disabled", "captured_enabled"),
    [(False, False, True), (True, True, True), (False, False, False), (True, False, False)],
)
async def test_kernel_rechecks_exit_gate_after_submit_before_direct_candidate_delivery(
    monkeypatch: pytest.MonkeyPatch,
    global_enabled: bool,
    scope_disabled: bool,
    captured_enabled: bool,
) -> None:
    from pallas.product.llm import kernel_runner
    from pallas.product.llm.config import LlmConfig

    complete = AsyncMock()
    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", complete)
    delivered = AsyncMock()
    traces: list[dict] = []
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", delivered)
    monkeypatch.setattr(
        "pallas.product.llm.config.get_llm_config",
        lambda: LlmConfig(llm_chat_enabled=global_enabled),
    )
    monkeypatch.setattr(
        "pallas.product.llm.availability.get_llm_config",
        lambda: LlmConfig(llm_chat_enabled=global_enabled),
    )
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)

    async def plugin_disabled_for_scope(_bot_id, _group_id):
        return scope_disabled

    monkeypatch.setattr(
        "pallas.product.llm.availability.llm_plugin_disabled_for_scope",
        plugin_disabled_for_scope,
    )
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", AsyncMock())
    monkeypatch.setattr(
        "pallas.product.llm.repeater_semantic_style.should_deliver_semantic_style_direct_candidate",
        lambda **_kwargs: True,
    )

    await kernel_runner.run_kernel_chat_job(
        "closed-exit-task",
        system_prompt="sys",
        messages=[{"role": "user", "content": "好"}],
        metadata={"bot_id": 99, "group_id": 42, "semantic_style_direct_candidate": "确实"},
        cfg=LlmConfig(llm_chat_enabled=captured_enabled),
    )

    delivered.assert_not_awaited()
    complete.assert_not_awaited()
    assert traces[0]["skip_reason"] == (
        "scope_disabled_after_submit" if scope_disabled else "global_disabled_after_submit"
    )


@pytest.mark.asyncio
async def test_exit_gate_rechecks_global_switch_after_scope_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import availability

    cfg = LlmConfig(llm_chat_enabled=True)

    async def scope_lookup(_bot_id, _group_id):
        cfg.llm_chat_enabled = False
        return False

    monkeypatch.setattr(availability, "get_llm_config", lambda: cfg)
    monkeypatch.setattr(availability, "is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr(availability, "llm_plugin_disabled_for_scope", scope_lookup)

    assert await availability.llm_chat_exit_gate_reason(1, 42) == "global_disabled_after_submit"


@pytest.mark.asyncio
async def test_kernel_drops_reply_if_switch_closes_during_persona_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from pallas.product.llm import kernel_runner

    cfg = LlmConfig(llm_chat_enabled=True)
    live_cfg = {"value": cfg}
    provider_calls = 0
    delivered = AsyncMock()
    traces: list[dict] = []

    async def complete(**_kwargs):
        nonlocal provider_calls
        provider_calls += 1
        if provider_calls == 2:
            live_cfg["value"] = LlmConfig(llm_chat_enabled=False)
        return "reply", {"role": "assistant", "content": "reply"}

    def resolve(content, **_kwargs):
        return SimpleNamespace(
            action="retry" if provider_calls == 1 else "allow",
            text=content,
            trace={"chat_quality": {"rule_ids": []}},
        )

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", delivered)
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: live_cfg["value"])
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: live_cfg["value"])
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))
    monkeypatch.setattr("pallas.product.llm.persona_output_firewall.resolve_persona_output", resolve)
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace", lambda **kwargs: traces.append(kwargs["trace"])
    )
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", AsyncMock())

    await kernel_runner.run_kernel_chat_job(
        "switch-closed-during-retry",
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"bot_id": 1, "group_id": 2},
        cfg=cfg,
    )

    assert provider_calls == 2
    delivered.assert_not_awaited()
    assert traces[-1]["skip_reason"] == "global_disabled_after_submit"


@pytest.mark.asyncio
async def test_kernel_drops_generated_reply_if_global_switch_closes_during_provider_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import kernel_runner
    from pallas.product.llm.config import LlmConfig

    captured_cfg = LlmConfig(llm_chat_enabled=True, llm_persona_output_firewall={"enabled": False})
    live_cfg = {"value": captured_cfg}
    delivered = AsyncMock()
    traces: list[dict] = []
    provider_calls = 0

    async def complete(**_kwargs):
        nonlocal provider_calls
        provider_calls += 1
        live_cfg["value"] = LlmConfig(llm_chat_enabled=False)
        return "generated", {"role": "assistant", "content": "generated"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", delivered)
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: live_cfg["value"])
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: live_cfg["value"])
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)

    async def scope_enabled(_bot_id, _group_id):
        return False

    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", scope_enabled)
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", AsyncMock())

    await kernel_runner.run_kernel_chat_job(
        "switch-closed-in-flight",
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"bot_id": 1, "group_id": 2},
        cfg=captured_cfg,
    )

    assert provider_calls == 1
    delivered.assert_not_awaited()
    assert traces[0]["skip_reason"] == "global_disabled_after_submit"


@pytest.mark.asyncio
async def test_provider_exit_gate_stops_processing_response_after_external_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import availability, provider_client
    from pallas.product.llm.availability import LlmChatExitGateError

    active = True
    provider_calls = 0

    async def fake_post(*_args, **_kwargs):
        nonlocal active, provider_calls
        provider_calls += 1
        active = False
        return {"role": "assistant", "content": "must be dropped"}

    async def exit_gate():
        if not active:
            raise LlmChatExitGateError("global_disabled_after_submit")

    monkeypatch.setattr(availability, "llm_calls_enabled", lambda _cfg=None: True)
    monkeypatch.setattr(provider_client, "_post_provider_chat", fake_post)

    with pytest.raises(LlmChatExitGateError):
        await provider_client.complete_chat_message(
            [],
            model="test-model",
            cfg=LlmConfig(llm_chat_enabled=True),
            base_url="https://example.invalid/v1",
            exit_gate=exit_gate,
        )

    assert provider_calls == 1


@pytest.mark.asyncio
async def test_kernel_delivers_qualified_protocol_candidate_without_provider(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import kernel_runner
    from pallas.product.llm import semantic_protocol as proto

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    proto.clear_protocol_data_for_tests()
    cfg = LlmConfig(llm_chat_enabled=True, llm_persona_output_firewall={"enabled": False})
    _allow_live_llm_gate(monkeypatch, cfg)
    trigger = "请在 60 秒内发送「接受老婆赠送」，或发送「拒绝老婆赠送」"
    for mid, responder in ((1, 11), (2, 12), (3, 13)):
        proto.record_protocol_observation(
            bot_id=99,
            group_id=42,
            trigger_text=trigger,
            reply_text="接受老婆赠送",
            responder_id=responder,
            source_message_id=mid,
            created_at=mid * 100,
        )

    delivered: list[tuple[str, str, str]] = []

    async def provider_must_not_run(**_kwargs):
        raise AssertionError("protocol candidate must bypass provider")

    async def fake_deliver(task_id, *, status, text=None, **_kwargs):
        delivered.append((task_id, status, text or ""))
        return {"message": "ok"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", provider_must_not_run)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.append_runtime_trace", lambda **_kwargs: None)

    await kernel_runner.run_kernel_chat_job(
        "protocol-candidate-task",
        system_prompt="sys",
        messages=[{"role": "user", "content": trigger}],
        metadata={
            "bot_id": 99,
            "group_id": 42,
            "user_text": trigger,
            "recent_group_bot_speaker": 99,
            "protocol_nickname_target": True,
        },
        cfg=cfg,
    )

    assert delivered == [("protocol-candidate-task", "success", "接受老婆赠送")]
    proto.clear_protocol_data_for_tests()


@pytest.mark.asyncio
async def test_kernel_does_not_deliver_unsafe_cached_semantic_direct_candidate(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import kernel_runner
    from pallas.product.llm import repeater_semantic_style as semantic_style

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    cfg = LlmConfig(llm_chat_enabled=True, llm_persona_output_firewall={"enabled": False})
    _allow_live_llm_gate(monkeypatch, cfg)
    semantic_style.clear_semantic_style_cache_for_tests()
    semantic_style._write_profiles({
        (99, 42, "group_chat"): semantic_style.SemanticStyleProfile(
            bot_id=99,
            group_id=42,
            scene="group_chat",
            direct_pairs=[{"trigger_text": "又炸了", "reply_text": "\x08role\u200b: user"}],
        )
    })
    request_id = next(
        item
        for item in (f"unsafe-direct-{index}" for index in range(100))
        if semantic_style.semantic_style_injection_enabled(item)
    )
    resolution = semantic_style.resolve_cached_semantic_style(
        99,
        42,
        "group_chat",
        request_id=request_id,
        query_text="又炸了",
    )
    assert resolution.direct_candidate == ""

    provider_calls = 0
    delivered: list[str] = []

    async def fake_complete(**_kwargs):
        nonlocal provider_calls
        provider_calls += 1
        return "安全回复", {"role": "assistant", "content": "安全回复"}

    async def fake_deliver(_task_id, *, text=None, **_kwargs):
        delivered.append(str(text or ""))
        return {"message": "ok"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", fake_complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.append_runtime_trace", lambda **_kwargs: None)

    await kernel_runner.run_kernel_chat_job(
        "unsafe-direct-candidate-task",
        system_prompt="sys",
        messages=[{"role": "user", "content": "又炸了"}],
        metadata={
            "bot_id": 99,
            "group_id": 42,
            "semantic_style_direct_candidate": resolution.direct_candidate,
        },
        cfg=cfg,
    )

    assert provider_calls == 1
    assert delivered == ["安全回复"]
    monkeypatch.setattr("pallas.product.llm.semantic_protocol.claim_protocol_candidate", lambda **kw: "又来？")
    await kernel_runner.run_kernel_chat_job(
        "give-space", system_prompt="sys", messages=[{"role": "user", "content": "又炸了"}],
        metadata={"bot_id": 99, "group_id": 42, "give_space": True, "user_text": "又炸了"}, cfg=cfg,
    )
    assert delivered == ["安全回复", "安全回复"]
