from __future__ import annotations

from types import SimpleNamespace

import pytest

from pallas.product.llm.assembler import assemble_tool_bundle
from pallas.product.llm.tools.activation_cache import (
    clear_activation_cache_for_tests,
    remember_activated_tools,
)
from pallas.product.llm.tools.registry import (
    LlmToolSource,
    LlmToolSpec,
    clear_tool_registry,
    register_tool,
)

pytestmark = pytest.mark.usefixtures("restore_tool_runtime")


def test_discovery_only_fallback(monkeypatch):
    from pallas.product.llm.tools.discovery import register_discovery_tools

    register_discovery_tools()
    register_deferred_demo()
    bundle = assemble_tool_bundle(task="llm_chat", user_text="嗯")
    assert [s["function"]["name"] for s in bundle["tool_schemas"]] == ["tools__find"]
    assert bundle.get("tool_choice_prefer") != "required"
    assert not assemble_tool_bundle(task="drunk", user_text="嗯").get("tool_schemas")
    monkeypatch.setattr("pallas.product.llm.tools.registry.tool_override_disabled", lambda n: n == "tools.find")
    assert not assemble_tool_bundle(task="llm_chat", user_text="嗯").get("tool_schemas")


def test_discovery_rechecks_eligibility(monkeypatch):
    from pallas.product.llm.tool_loop import _activate_names_from_tool_result
    from pallas.product.llm.tools.discovery import register_discovery_tools, search_tools

    register_discovery_tools()
    register_deferred_demo()
    matches = search_tools("冷门演示")
    assert matches
    result = {"ok": True, "result": {"matches": matches, "activate": ["demo.deferred_ping"]}}
    assert not _activate_names_from_tool_result("demo.deferred_ping", result)
    assert not _activate_names_from_tool_result("tools.find", dict(result, ok=False))
    monkeypatch.setattr("pallas.product.llm.tools.registry.tool_override_disabled", lambda n: n.startswith("demo."))
    assert not search_tools("冷门演示")
    assert not _activate_names_from_tool_result("tools.find", result)


def test_assemble_tool_bundle_adds_direct_chat_stage_plan(monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.tools.registry.tool_metadata_for_chat",
        lambda **kwargs: {"tools_enabled": True, "tool_schemas": [{"name": "search"}]},
    )

    bundle = assemble_tool_bundle(task="llm_chat", user_text="查资料")

    assert bundle["agent_stage_plan"] == ["plan", "tool_loop", "generate"]
    assert bundle["tool_schema_count"] == 1


def test_assemble_tool_bundle_reuses_precomputed_metadata(monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.tools.registry.tool_metadata_for_chat",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("should not resolve twice")),
    )

    bundle = assemble_tool_bundle(
        task="llm_chat",
        user_text="查资料",
        tool_metadata={"tools_enabled": False, "tool_schemas": []},
    )

    assert bundle["agent_stage_plan"] == ["generate"]
    assert bundle["tool_schema_count"] == 0


@pytest.fixture
def restore_tool_runtime(monkeypatch):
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
    yield
    clear_activation_cache_for_tests()
    clear_tool_registry()


def register_deferred_demo(*, approval_required=False) -> None:
    async def handler(_args: dict, _ctx=None) -> dict[str, object]:
        return {"ok": True, "result": {"done": True}}

    register_tool(
        LlmToolSpec(
            name="demo.deferred_ping",
            approval_required=approval_required,
            description="冷门演示工具",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            visibility="deferred",
            hints=frozenset({"冷门演示"}),
        )
    )


def test_discovery_approval_is_per_turn():
    from pallas.product.llm.tools.context import ToolInvokeContext
    from pallas.product.llm.tools.discovery import search_tools

    register_deferred_demo(approval_required=True)
    assert not search_tools("冷门演示")
    approved = ToolInvokeContext(1, 2, 3, approved_tools=frozenset({"demo.deferred_ping"}))
    assert search_tools("冷门演示", context=approved)
    remember_activated_tools(1, 2, 3, ["demo.deferred_ping"])
    bundle = assemble_tool_bundle(task="llm_chat", user_text="嗯", bot_id=1, group_id=2, user_id=3)
    assert not bundle.get("tool_schemas")


def test_activated_tool_survives_fresh_or_precomputed_followup() -> None:
    register_deferred_demo()
    remember_activated_tools(1, 2, 3, ["demo.deferred_ping"])

    precomputed = assemble_tool_bundle(
        task="llm_chat",
        user_text="嗯",
        bot_id=1,
        group_id=2,
        user_id=3,
    )
    reused = assemble_tool_bundle(
        task="llm_chat",
        user_text="那就这样",
        tool_metadata=precomputed,
        bot_id=1,
        group_id=2,
        user_id=3,
    )
    fresh = assemble_tool_bundle(
        task="llm_chat",
        user_text="那就这样",
        bot_id=1,
        group_id=2,
        user_id=3,
    )

    for bundle in (precomputed, reused, fresh):
        names = {item["function"]["name"] for item in bundle.get("tool_schemas") or []}
        assert "demo__deferred_ping" in names
    assert precomputed["selection_source"] == "activated"
    assert precomputed.get("tool_choice_prefer") != "required"


@pytest.mark.parametrize(
    ("bot_id", "group_id", "user_id"),
    [
        pytest.param(11, 2, 3, id="other-bot"),
        pytest.param(1, 20, 3, id="other-group"),
        pytest.param(1, 2, 30, id="other-user"),
        pytest.param(1, None, 3, id="private-chat"),
    ],
)
def test_activated_tool_is_scoped_to_chat_identity(bot_id: int, group_id: int | None, user_id: int) -> None:
    register_deferred_demo()
    remember_activated_tools(1, 2, 3, ["demo.deferred_ping"])

    bundle = assemble_tool_bundle(
        task="llm_chat",
        user_text="那就这样",
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
    )

    names = {item["function"]["name"] for item in bundle.get("tool_schemas") or []}
    assert "demo__deferred_ping" not in names


def test_expired_activation_is_not_injected(monkeypatch: pytest.MonkeyPatch) -> None:
    import pallas.product.llm.tools.activation_cache as activation_cache

    now = [100.0]
    monkeypatch.setattr(activation_cache.time, "monotonic", lambda: now[0])
    register_deferred_demo()
    remember_activated_tools(1, 2, 3, ["demo.deferred_ping"])

    first = assemble_tool_bundle(task="llm_chat", user_text="那就这样", bot_id=1, group_id=2, user_id=3)
    assert "demo__deferred_ping" in {item["function"]["name"] for item in first.get("tool_schemas") or []}

    now[0] += 601
    expired = assemble_tool_bundle(task="llm_chat", user_text="那就这样", bot_id=1, group_id=2, user_id=3)
    assert "demo__deferred_ping" not in {item["function"]["name"] for item in expired.get("tool_schemas") or []}


def test_disabled_or_blacklisted_activation_is_not_injected(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.tools import registry

    state = {"enabled": True, "blacklist": [], "disabled": False}
    monkeypatch.setattr(
        registry,
        "get_llm_config",
        lambda: SimpleNamespace(
            llm_tools_enabled=state["enabled"],
            llm_tools_selective=True,
            llm_tools_soft_recall_enabled=True,
            llm_tools_soft_recall_min_score=6,
            llm_tools_soft_recall_max_candidates=3,
            llm_tools_blacklist=state["blacklist"],
            llm_tools_desc_max_len=200,
        ),
    )
    monkeypatch.setattr(
        registry,
        "tool_override_disabled",
        lambda name: state["disabled"] and name == "demo.deferred_ping",
    )
    register_deferred_demo()
    remember_activated_tools(1, 2, 3, ["demo.deferred_ping"])

    for changes in (
        {"disabled": True},
        {"disabled": False, "blacklist": ["demo.deferred_ping"]},
        {"blacklist": ["demo"], "enabled": False},
    ):
        state.update(changes)
        bundle = assemble_tool_bundle(task="llm_chat", user_text="那就这样", bot_id=1, group_id=2, user_id=3)
        assert "demo__deferred_ping" not in {item["function"]["name"] for item in bundle.get("tool_schemas") or []}


def test_activated_tool_survives_soft_recall_hit() -> None:
    async def handler(_args, _ctx=None):
        return {"ok": True}

    register_deferred_demo()
    register_tool(
        LlmToolSpec(
            name="demo.other_query",
            description="另一个演示查询工具",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"other"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            visibility="deferred",
            hints=frozenset({"触发词"}),
        )
    )
    remember_activated_tools(1, 2, 3, ["demo.deferred_ping"])
    bundle = assemble_tool_bundle(task="llm_chat", user_text="触发词", bot_id=1, group_id=2, user_id=3)
    names = {item["function"]["name"] for item in bundle.get("tool_schemas") or []}
    assert {"demo__deferred_ping", "demo__other_query"} <= names
