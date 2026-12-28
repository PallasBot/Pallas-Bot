from __future__ import annotations

from types import SimpleNamespace

import pytest

from pallas.product.llm.assembler import assemble_tool_bundle
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.tool_loop import complete_with_tool_loop
from pallas.product.llm.tools.registry import (
    LlmToolSource,
    LlmToolSpec,
    clear_tool_registry,
    register_tool,
)


@pytest.fixture(autouse=True)
def restore_pending_runtime(monkeypatch):
    from pallas.product.llm.tools import registry
    from pallas.product.llm.tools.pending_args import clear_pending_tool_drafts_for_tests

    clear_pending_tool_drafts_for_tests()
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
    clear_pending_tool_drafts_for_tests()
    clear_tool_registry()


def register_reminder_tool(executed: list[dict]) -> None:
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


def make_responses(*items: dict) -> dict:
    return {"items": iter(items)}


async def run_tool_turn(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict,
    responses: dict,
    *,
    prompt_text: str = "提醒我开会",
    prompts: list[str] | None = None,
    tools_enabled: bool = True,
) -> str:
    async def fake_complete(messages, *, model, options=None, tools=None, cfg=None, **_kwargs):
        del model, options, tools, cfg
        if prompts is not None:
            prompts.append("\n".join(str(item.get("content") or "") for item in messages))
        return next(responses["items"])

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    meta = dict(metadata)
    meta.update({"task": "llm_chat", "bot_id": 1, "group_id": 2, "user_id": 3})
    content, _assistant = await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": prompt_text}],
        metadata=meta,
        cfg=LlmConfig(
            llm_base_url="http://example.test/v1",
            llm_model="demo",
            llm_tools_enabled=tools_enabled,
            llm_tools_max_rounds=4,
        ),
    )
    return content


@pytest.mark.asyncio
async def test_missing_arguments_wait_for_same_user_and_merge_on_followup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[dict] = []
    register_reminder_tool(executed)
    first_meta = assemble_tool_bundle(
        task="llm_chat",
        user_text="提醒我开会",
        bot_id=1,
        group_id=2,
        user_id=3,
    )
    assert "demo__remind" in {item["function"]["name"] for item in first_meta["tool_schemas"]}

    from pallas.product.llm.tools.pending_args import pending_tool_draft

    for override, enabled in (
        ({"tools_enabled": False}, True),
        ({"tool_schemas": []}, True),
        ({"tool_schemas": [{"function": {"name": "other__query"}}]}, True),
        ({}, False),
    ):
        await run_tool_turn(
            monkeypatch,
            {**first_meta, "missing_required_params": {"demo.remind": ["run_at"]}, **override},
            make_responses({"role": "assistant", "content": "好的"}),
            tools_enabled=enabled,
        )
        assert pending_tool_draft(1, 2, 3) is None

    first_text = await run_tool_turn(
        monkeypatch,
        first_meta,
        make_responses(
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
        ),
    )

    assert first_text == "几点提醒你？"
    assert executed == []
    draft = pending_tool_draft(1, 2, 3)
    assert draft is not None
    await run_tool_turn(
        monkeypatch, {}, make_responses({"role": "assistant", "content": "早呀"}), prompt_text="早上好"
    )
    assert pending_tool_draft(1, 2, 3) == draft
    assert not assemble_tool_bundle(
        task="llm_chat",
        user_text="明天下午三点",
        bot_id=1,
        group_id=2,
        user_id=4,
    ).get("tool_schemas")
    second_meta = assemble_tool_bundle(
        task="llm_chat",
        user_text="明天下午三点",
        bot_id=1,
        group_id=2,
        user_id=3,
    )
    assert "demo__remind" in {item["function"]["name"] for item in second_meta["tool_schemas"]}

    prompts: list[str] = []
    await run_tool_turn(
        monkeypatch,
        second_meta,
        make_responses(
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
        ),
        prompt_text="明天下午三点",
        prompts=prompts,
    )

    assert executed == [{"text": "开会", "run_at": 1700000000}]
    assert "待补参数工具 demo.remind" in prompts[0]
    assert "run_at" in prompts[0]
    assert "仅当当前用户" in prompts[0]
    from pallas.product.llm.tools.pending_args import pending_tool_draft

    assert pending_tool_draft(1, 2, 3) is None


@pytest.mark.asyncio
async def test_corrected_arguments_override_pending_values_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[dict] = []
    register_reminder_tool(executed)
    first_meta = assemble_tool_bundle(task="llm_chat", user_text="提醒我开会", bot_id=1, group_id=2, user_id=3)
    await run_tool_turn(
        monkeypatch,
        first_meta,
        make_responses(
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
        ),
    )
    assert executed == []

    corrected_meta = assemble_tool_bundle(
        task="llm_chat",
        user_text="改成拿快递，明天四点",
        bot_id=1,
        group_id=2,
        user_id=3,
    )
    await run_tool_turn(
        monkeypatch,
        corrected_meta,
        make_responses(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "corrected-1",
                        "type": "function",
                        "function": {"name": "demo__remind", "arguments": '{"text":"拿快递","run_at":1700000100}'},
                    }
                ],
            },
            {"role": "assistant", "content": "改好了"},
        ),
        prompt_text="改成拿快递，明天四点",
    )

    assert executed == [{"text": "拿快递", "run_at": 1700000100}]


def test_pending_draft_scope_cancel_and_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    import pallas.product.llm.tools.pending_args as pending_args

    now = [100.0]
    monkeypatch.setattr(pending_args.time, "monotonic", lambda: now[0])
    register_reminder_tool([])
    context = SimpleNamespace(bot_id=1, group_id=2, user_id=3)
    pending_args.remember_pending_tool_draft(
        context,
        "demo.remind",
        {"text": "开会"},
        missing_required=("run_at",),
        source_text="提醒我开会",
    )

    assert pending_args.pending_tool_draft(1, 2, 3) is not None
    assert pending_args.pending_tool_draft(1, 3, 3) is None
    assert pending_args.pending_tool_draft(1, 2, 4) is None
    assert pending_args.merge_pending_tool_arguments(1, 2, 4, "demo.remind", {"run_at": 1}) == ({"run_at": 1}, False)
    assert pending_args.clear_pending_tool_draft_for_text(1, 2, 4, "算了") is False
    assert pending_args.pending_tool_draft(1, 2, 3) is not None

    visible = assemble_tool_bundle(task="llm_chat", user_text="明天下午三点", bot_id=1, group_id=2, user_id=3)
    assert "demo__remind" in {item["function"]["name"] for item in visible["tool_schemas"]}
    now[0] += 601
    expired = assemble_tool_bundle(task="llm_chat", user_text="明天下午三点", bot_id=1, group_id=2, user_id=3)
    assert not expired.get("tool_schemas")


def test_cancel_followup_text_accepts_short_cancel_phrases() -> None:
    from pallas.product.llm.tools.pending_args import is_cancel_followup_text

    for text in ("算了", "取消", "取消提醒。", "不用了", "别提醒了"):
        assert is_cancel_followup_text(text) is True, text


def test_cancel_followup_text_ignores_sentences_with_new_requests() -> None:
    from pallas.product.llm.tools.pending_args import is_cancel_followup_text

    for text in ("算了，明天下午三点提醒我开会", "好的", "取消这个提醒后重新提醒我"):
        assert is_cancel_followup_text(text) is False, text


@pytest.mark.asyncio
async def test_tool_choice_uses_capabilities_and_request_intent(monkeypatch):
    from pallas.product.llm.tools.discovery import register_discovery_tools
    from pallas.product.llm.tools.tasks import register_task_tools
    from pallas.product.llm.tools.web import register_web_tools

    register_web_tools()
    register_task_tools()
    for name, hint, capability in (
        ("demo.draw", "算命", "side_effecting"),
        ("demo.lookup", "查运势", "read_only"),
    ):
        register_tool(
            LlmToolSpec(
                name=name,
                description=hint,
                parameters={"type": "object", "properties": {}},
                domains=frozenset({"demo"}),
                handler=lambda args: {},
                source=LlmToolSource.PLUGIN_COMMAND,
                capabilities=frozenset({capability}),
                hints=frozenset({hint}),
            )
        )

    def select(text):
        return assemble_tool_bundle(task="llm_chat", user_text=text)

    for text in ("你会算命吗", "他昨天算命了", "你会搜索吗", "你会提醒我吗", "明天出门要带伞吗"):
        meta = select(text)
        assert not meta.get("tool_choice_prefer"), text
        assert not meta.get("missing_required_params"), text
    assert not select("别给我算命")["tool_schema_count"]
    assert select("请帮我算命")["tool_choice_prefer"] == "required"
    assert select("查运势")["tool_choice_prefer"] == "required"
    assert "web__search" in {s["function"]["name"] for s in select("明天出门要带伞吗")["tool_schemas"]}
    mixed = select("查一下北京明天天气，再提醒我带伞")
    assert {"web__search", "task__create"} <= {s["function"]["name"] for s in mixed["tool_schemas"]}
    assert not mixed.get("tool_choice_prefer")
    explicit = select("帮我搜一下北京的天气，再提醒我带伞")
    assert {"web__search", "task__create"} <= {s["function"]["name"] for s in explicit["tool_schemas"]}
    assert not explicit.get("tool_choice_prefer")
    weather = "明天出门要带伞吗"
    await run_tool_turn(
        monkeypatch,
        select(weather),
        make_responses({"role": "assistant", "content": "你在哪个城市？"}),
        prompt_text=weather,
    )
    scope = {"task": "llm_chat", "bot_id": 1, "group_id": 2}
    city = assemble_tool_bundle(user_text="北京", user_id=3, **scope)
    assert city["pending_tool_call"]["tool"] == "web.search"
    assert "web__search" in {s["function"]["name"] for s in city["tool_schemas"]}
    assert not assemble_tool_bundle(user_text="北京", user_id=4, **scope).get("pending_tool_call")
    register_discovery_tools()
    for text in ("你有没有想我", "有没有人打王者？"):
        meta = select(text)
        assert "tools__find" in {s["function"]["name"] for s in meta["tool_schemas"]}
        assert not meta.get("tool_choice_prefer"), text

    from unittest.mock import AsyncMock

    from pallas.product.llm.tools.declare import llm_command_tool_row
    from pallas.product.llm.tools.inventory import capability_summary
    from pallas.product.llm.tools.metadata import parse_llm_command_tool_decl
    from pallas.product.llm.tools.plugin_bootstrap import build_command_tool_spec

    for plugin, action, hint in (("art", "ink", "水墨"), ("art", "oil", "油彩"), ("other", "copy", "临摹")):
        name = f"{plugin}.{action}"
        row = llm_command_tool_row(
            name=name, command_id=name, description=hint, parameters={"type": "object"},
            command_template=hint, hints=[hint], choice_group="paint",
        )
        decl = parse_llm_command_tool_decl(row)
        register_tool(build_command_tool_spec(decl, plugin_name=plugin, plugin_title=hint))
    offered = select("想试试水墨山水")
    assert {s["function"]["name"] for s in offered["tool_schemas"]} == {"art__ink", "art__oil"}
    assert not offered.get("tool_choice_prefer")
    monkeypatch.setattr("packages.help.plugin_manager.is_plugin_disabled_for_help_display", AsyncMock(return_value=False))
    permission = AsyncMock(side_effect=lambda bot, event, name: name == "art.ink")
    monkeypatch.setattr("pallas.core.perm.satisfies_command_permission", permission)
    bot, event = SimpleNamespace(self_id=1), SimpleNamespace(group_id=2)
    assert not await capability_summary("有没有人打王者？", bot, event)
    permission.assert_not_awaited()
    summary = await capability_summary("你有哪些功能？", bot, event)
    assert "水墨" in summary and "油彩" not in summary and "临摹" not in summary
    monkeypatch.setattr("packages.help.plugin_manager.is_plugin_disabled_for_help_display", AsyncMock(return_value=True))
    assert "水墨" not in await capability_summary("你会啥", bot, event)


def register_media_tools(handler=lambda args: {"ok": True}):
    for name, hint in (("sing.sing", "唱一首"), ("sing.request_song", "点歌"), ("draw.image", "画图")):
        param = "prompt" if name == "draw.image" else "song"
        register_tool(
            LlmToolSpec(
                name=name,
                description=hint,
                parameters={"type": "object", "properties": {param: {"type": "string"}}, "required": [param]},
                domains=frozenset({name.split(".")[0]}),
                handler=handler,
                capabilities=frozenset({"side_effecting"}),
                source=LlmToolSource.PLUGIN_COMMAND,
                plugin_name=name.split(".")[0],
                choice_group="song" if param == "song" else "",
                hints=frozenset({hint, "唱歌"}) if name == "sing.sing" else frozenset({hint}),
            )
        )


@pytest.mark.asyncio
async def test_dispatched_media_is_not_delivery_and_correction_is_scoped(monkeypatch):
    from pallas.product.llm.tools import pending_args

    dispatched = []

    async def handler(args, ctx):
        dispatched.append(args)
        return {"ok": True, "result": {"dispatched": True}}

    register_media_tools(handler)
    scope = dict(task="llm_chat", bot_id=1, group_id=2, user_id=3)
    text = "牛牛唱一首青花瓷"
    call = {"name": "sing__sing", "arguments": '{"song":"青花瓷"}'}
    responses = iter([
        {"role": "assistant", "tool_calls": [{"id": i, "function": call} for i in ("first", "again")]},
        {"role": "assistant", "content": "PASS"},
    ])

    async def complete(*args, **kwargs):
        return next(responses)

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", complete)
    _, assistant = await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": text}],
        metadata={**scope, **assemble_tool_bundle(user_text=text, **scope)},
        cfg=LlmConfig(llm_tools_enabled=True, llm_model="demo"),
    )
    trace = assistant["_agent_trace"]
    assert dispatched == [{"song": "青花瓷"}]
    assert trace["successful_side_effect_call_count"] == trace["successful_delivery_call_count"] == 0
    assert trace["dispatched_command_count"] == 1
    assert trace["duplicate_tool_call_blocked"] == 1
    correction = "不对，换成晴天"
    followup = assemble_tool_bundle(user_text=correction, **scope)
    assert [s["function"]["name"] for s in followup["tool_schemas"]] == ["sing__sing"]
    assert not followup.get("tool_choice_prefer")
    assert not assemble_tool_bundle(user_text=correction, **{**scope, "user_id": 4}).get("tool_schemas")
    assert not assemble_tool_bundle(user_text="今天好热", **scope).get("tool_schemas")
    pending_args.clear_pending_tool_draft_for_text(1, 2, 3, "别唱了")
    assert not assemble_tool_bundle(user_text=correction, **scope).get("tool_schemas")
    pending_args.remember_tool_input(SimpleNamespace(**scope), "draw.image", "红猫")
    assert not pending_args.tool_followup(1, 2, 3, "换首晴天")
    assert pending_args.tool_followup(1, 2, 3, "换成蓝色的")["previous"] == "红猫"
    with monkeypatch.context() as clock:
        later = pending_args.time.monotonic() + 121
        clock.setattr(pending_args.time, "monotonic", lambda: later)
        assert pending_args.tool_followup(1, 2, 3, "换成蓝色的") is None
    responses = iter([{"role": "assistant", "content": "已经唱好了！"}])
    content, assistant = await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": text}],
        metadata={**scope, **assemble_tool_bundle(user_text=text, **scope)},
        cfg=LlmConfig(llm_tools_enabled=True, llm_model="demo"),
    )
    assert content and "已经唱好了" not in content
    assert assistant["_agent_trace"]["status"] == "required_tool_missing"

    text = "点歌温青音我恋爱了"
    call = {"name": "sing__request_song", "arguments": '{"song":"我恋爱了"}'}
    responses = iter([
        {"role": "assistant", "tool_calls": [{"id": "song", "function": call}]},
        {"role": "assistant", "content": "PASS"},
    ])
    await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": text}],
        metadata={**scope, **assemble_tool_bundle(user_text=text, **scope)},
        cfg=LlmConfig(llm_tools_enabled=True, llm_model="demo"),
    )
    assert dispatched[-1] == {"song": "温青音我恋爱了"}


@pytest.mark.asyncio
async def test_singing_request_keeps_song_slot_for_next_turn(monkeypatch):
    from pallas.product.llm.tools.pending_args import clear_pending_tool_draft_for_text, pending_tool_draft

    register_media_tools()
    scope = dict(task="llm_chat", bot_id=1, group_id=2, user_id=3)
    first = assemble_tool_bundle(user_text="你唱一个", **scope)
    assert first.get("missing_required_params") == {"sing.sing": ["song"]}
    assert "tool_choice_prefer" not in first
    await run_tool_turn(
        monkeypatch, first, make_responses({"role": "assistant", "content": "想听什么？"}), prompt_text="你唱一个"
    )
    followup = assemble_tool_bundle(user_text="青花瓷", **scope)
    assert followup["pending_tool_call"]["tool"] == "sing.sing"
    assert [item["function"]["name"] for item in followup["tool_schemas"]] == ["sing__sing"]
    assert not clear_pending_tool_draft_for_text(1, 2, 4, "别唱了")
    assert not clear_pending_tool_draft_for_text(1, 2, 3, "别画了")
    assert clear_pending_tool_draft_for_text(1, 2, 3, "别唱了")
    assert pending_tool_draft(1, 2, 3) is None


@pytest.mark.asyncio
async def test_random_singing_routes_voice_request_without_song(monkeypatch):
    register_media_tools()
    text = "那你给我随便唱一首歌吧，发语音"
    legacy = assemble_tool_bundle(task="llm_chat", user_text=text)
    assert legacy.get("missing_required_params") == {"sing.sing": ["song"]}
    register_tool(
        LlmToolSpec(
            name="sing.play",
            description="随机播放",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"sing"}),
            handler=lambda args: {"ok": True},
            source=LlmToolSource.PLUGIN_COMMAND,
            capabilities=frozenset({"side_effecting"}),
            hints=frozenset({"随便唱", "随机唱"}),
        )
    )
    meta = assemble_tool_bundle(task="llm_chat", user_text=text)
    assert [s["function"]["name"] for s in meta["tool_schemas"]] == ["sing__play"]
    assert meta["tool_choice_prefer"] == "required"
    reply = await run_tool_turn(
        monkeypatch, meta, make_responses({"role": "assistant", "content": "发不了语音"}), prompt_text=text
    )
    assert reply and "发不了语音" not in reply
    for discussion in ("别随便唱一首", "你会随机唱歌吗", "牛牛唱得好听", "牛牛唱不了歌了"):
        assert not assemble_tool_bundle(task="llm_chat", user_text=discussion).get("tool_choice_prefer")
    for text in ("牛牛唱朋友的酒", "牛牛唱好运来"):
        named = assemble_tool_bundle(task="llm_chat", user_text=text)
        assert [s["function"]["name"] for s in named["tool_schemas"]] == ["sing__sing"]
        assert named["tool_choice_prefer"] == "required"
    bare = assemble_tool_bundle(task="llm_chat", user_text="唱听说我喜欢你")
    assert "sing__sing" in {s["function"]["name"] for s in bare["tool_schemas"]}


def test_media_choice_distinguishes_request_from_discussion(monkeypatch):
    register_media_tools()
    direct = assemble_tool_bundle(task="llm_chat", user_text="牛牛唱个体面")
    assert direct["tool_choice_prefer"] == "required"
    for text in ("给我画个圣诞帽", "给你画个圣诞帽"):
        meta = assemble_tool_bundle(task="llm_chat", user_text=text)
        assert [s["function"]["name"] for s in meta["tool_schemas"]] == ["draw__image"], text
        assert meta["tool_choice_prefer"] == "required", text
    assert assemble_tool_bundle(task="llm_chat", user_text="他唱一个就走了")["tool_schema_count"] == 0
    for text in ("你会唱歌吗", "昨天听牛牛唱歌了", "你会画图吗", "昨天有人点歌了", "画图怎么用", "唱歌好听吗"):
        meta = assemble_tool_bundle(task="llm_chat", user_text=text)
        assert meta["tool_schema_count"] > 0
        assert not meta.get("tool_choice_prefer"), text
        assert not meta.get("missing_required_params"), text
    for text in ("唱首歌给我听", "牛牛唱一首歌吧"):
        meta = assemble_tool_bundle(task="llm_chat", user_text=text)
        assert meta["missing_required_params"] == {"sing.sing": ["song"]}, text
        assert not meta.get("tool_choice_prefer")
    for text in ("别唱一首青花瓷", "不要画图了", "不用点歌了"):
        assert assemble_tool_bundle(task="llm_chat", user_text=text)["tool_schema_count"] == 0
    ambiguous = assemble_tool_bundle(task="llm_chat", user_text="我想听你唱一首青花瓷")
    assert {s["function"]["name"] for s in ambiguous["tool_schemas"]} == {"sing__sing", "sing__request_song"}
    assert not ambiguous.get("tool_choice_prefer")
    monkeypatch.setattr("pallas.product.llm.tools.registry.effective_tool_visibility", lambda spec: "deferred")
    limited = assemble_tool_bundle(task="llm_chat", user_text="我想听你唱一首青花瓷")
    assert [s["function"]["name"] for s in limited["tool_schemas"]] == ["sing__sing"]


@pytest.mark.asyncio
async def test_reminder_selection_records_missing_time_without_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm.tools.pending_args import pending_tool_draft
    from pallas.product.llm.tools.tasks import register_task_tools

    register_task_tools()
    metadata = assemble_tool_bundle(task="llm_chat", user_text="提醒我开会", bot_id=1, group_id=2, user_id=3)
    assert "task__create" in {item["function"]["name"] for item in metadata["tool_schemas"]}
    assert metadata["missing_required_params"]["task.create"] == ["run_at"]
    assert metadata["ask_before_call"] is True

    complete = assemble_tool_bundle(
        task="llm_chat",
        user_text="明天下午三点提醒我开会",
        bot_id=1,
        group_id=2,
        user_id=4,
    )
    assert "run_at" not in (complete.get("missing_required_params") or {}).get("task.create", [])

    content = await run_tool_turn(
        monkeypatch,
        metadata,
        make_responses({"role": "assistant", "content": "想几点提醒你？"}),
    )
    assert content == "想几点提醒你？"
    draft = pending_tool_draft(1, 2, 3)
    assert draft is not None
    assert draft.tool_name == "task.create"
    assert draft.missing_required == ("run_at",)
    assert draft.source_text == "提醒我开会"
    followup = assemble_tool_bundle(task="llm_chat", user_text="明天下午三点", bot_id=1, group_id=2, user_id=3)
    assert "task__create" in {item["function"]["name"] for item in followup["tool_schemas"]}


@pytest.mark.asyncio
async def test_direct_reminder_runs_once_without_model_and_reports_store_failure(monkeypatch, tmp_path):
    from pallas.product.llm.assembler.tools import assemble_turn_tools
    from pallas.product.llm.orchestration import scheduler, task_store
    from pallas.product.llm.tools.tasks import register_task_tools

    register_task_tools()
    path = tmp_path / "tasks.json"
    monkeypatch.setattr(task_store, "_path", lambda: path)
    text = "牛牛，半小时后提醒我喝水"
    event = SimpleNamespace(group_id=2, user_id=3, get_plaintext=lambda: text)
    for scope, directed in [((1, 2, 4), True), ((1, 2, 3), False)]:
        meta, _ = assemble_turn_tools(scope, text, source=event, is_to_me=directed)
        assert "wake_consent" not in meta
    meta, _ = assemble_turn_tools((1, 2, 3), text, source=event, is_to_me=True)
    reply = await run_tool_turn(monkeypatch, meta, make_responses(), prompt_text=text)
    assert "喝水" in reply and "北京时间" in reply
    (task,) = task_store.list_tasks()
    assert task.payload == {"text": "喝水"} and task.run_at - task.created_at in (1799, 1800)
    sent = []

    async def deliver(row):
        sent.append(row.task_id)

    monkeypatch.setattr(scheduler, "deliver_wake", deliver)
    await scheduler.run_due_wakes(now=task.run_at - 1)
    assert not sent
    await scheduler.run_due_wakes(now=task.run_at)
    await scheduler.run_due_wakes(now=task.run_at + 15)
    assert sent == [task.task_id] and task_store.list_tasks()[0].status == "done"
    path.write_text("broken")
    reply = await run_tool_turn(monkeypatch, meta, make_responses(), prompt_text=text)
    assert "未能" in reply and path.read_text() == "broken"


def test_reminder_management_and_followup_are_offered_without_consent():
    from pallas.product.llm.assembler.tools import assemble_turn_tools
    from pallas.product.llm.tool_loop import offered_tool_names
    from pallas.product.llm.tools.tasks import register_task_tools

    register_task_tools()
    for text, expected in [
        ("取消刚才那个提醒", {"task.cancel", "task.list"}),
        ("我有哪些提醒", {"task.list"}),
        ("我明天要考试", {"task.followup"}),
    ]:
        event = SimpleNamespace(group_id=2, user_id=3, get_plaintext=lambda: text)
        meta, _ = assemble_turn_tools((1, 2, 3), text, source=event, is_to_me=True)
        assert expected <= offered_tool_names(meta.get("tool_schemas", []))
        assert "wake_consent" not in meta and "approval_consent" not in meta


def test_wake_times_use_beijing_and_require_clear_intent():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from pallas.product.llm.tools.wake_consent import parse_wake_request

    now = datetime(2026, 12, 31, 16, tzinfo=ZoneInfo("Asia/Shanghai"))
    for text, due in [
        ("明早八点半叫我起床", "2027-01-01 08:30"),
        ("今晚九点喊我起床", "2026-12-31 21:00"),
        ("明天 08:05 提醒我起床", "2027-01-01 08:05"),
    ]:
        stamp = int(datetime.fromisoformat(due).replace(tzinfo=now.tzinfo).timestamp())
        assert parse_wake_request(text, now=now) == ("task.schedule", {"run_at": stamp, "text": "起床"})
    assert parse_wake_request("请十分钟后提醒我喝水") == ("task.wait", {"seconds": 600, "text": "喝水"})
    for text in (
        "明天提醒我喝水",
        "今天上午八点提醒我开会",
        "今晚九点六十分提醒我开会",
        "不要半小时后提醒我喝水",
        "等会儿提醒我开会",
        "八天后提醒我开会",
        "2分钟后提醒我吗？",
    ):
        assert parse_wake_request(text, now=now) is None


@pytest.mark.asyncio
async def test_approved_reminder_deduplicates_equivalent_expanded_arguments(monkeypatch, tmp_path) -> None:
    import json
    import time

    from pallas.product.llm.orchestration import task_store
    from pallas.product.llm.tools.pending_args import remember_pending_tool_draft
    from pallas.product.llm.tools.tasks import register_task_tools

    monkeypatch.setattr(task_store, "_path", lambda: tmp_path / "tasks.json")
    register_task_tools()
    remember_pending_tool_draft(
        SimpleNamespace(bot_id=1, group_id=2, user_id=3),
        "task.create",
        {"text": "开会"},
        missing_required=("run_at",),
    )
    metadata = assemble_tool_bundle(task="llm_chat", user_text="提醒我开会", bot_id=1, group_id=2, user_id=3)
    metadata["approved_tools"] = ["task.create"]
    due = int(time.time()) + 600
    calls = [
        {
            "id": f"reminder-{index}",
            "type": "function",
            "function": {"name": "task__create", "arguments": json.dumps(arguments)},
        }
        for index, arguments in enumerate(({"run_at": due}, {"text": "开会", "run_at": due}))
    ]

    prompts: list[str] = []
    await run_tool_turn(
        monkeypatch,
        metadata,
        make_responses(
            {"role": "assistant", "content": "", "tool_calls": calls},
            {"role": "assistant", "content": "记下了"},
        ),
        prompts=prompts,
    )

    assert '"already_completed": true' in prompts[-1]
    assert [(record.payload, record.run_at) for record in task_store.list_tasks()] == [({"text": "开会"}, due)]
    from pallas.core.foundation.logging.task_errors import read_task_errors

    bogus = task_store.create_task("bogus", {"text": "x"}, bot_id=1, group_id=2, user_id=3, run_at=due)
    settled, claimed = task_store.poll_timed_tasks(now=due + 1, claim_wake=False)
    assert settled == 1 and claimed is None
    assert any(
        row["plugin"] == "task/ai" and bogus.task_id in row["message"] and "task_unsupported" in row["message"]
        for row in read_task_errors(limit=10)
    )


def test_confirm_followup_text_accepts_common_particles() -> None:
    from pallas.product.llm.tools.pending_args import is_confirm_followup_text

    for text in ("确认", "确认一下", "好的", "好的谢谢", "可以吧", "嗯嗯", "没问题！"):
        assert is_confirm_followup_text(text) is True
    for text in ("不要", "取消", "确认取消", "好的，明天三点", "算了"):
        assert is_confirm_followup_text(text) is False


@pytest.mark.asyncio
async def test_approval_tool_creates_pending_confirmation_then_executes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm.tools.pending_args import pending_tool_draft

    executed: list[dict] = []

    async def handler(args: dict, _ctx=None) -> dict[str, object]:
        executed.append(dict(args))
        return {"ok": True, "result": {"summary": "done"}}

    register_tool(
        LlmToolSpec(
            name="demo.approved_action",
            description="需要确认的动作工具。",
            parameters={
                "type": "object",
                "properties": {"job": {"type": "string"}},
                "required": ["job"],
                "additionalProperties": False,
            },
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({"side_effect"}),
            hints=frozenset({"审批演示"}),
            approval_required=True,
        )
    )
    metadata = assemble_tool_bundle(task="llm_chat", user_text="审批演示", bot_id=1, group_id=2, user_id=3)
    assert "demo__approved_action" in {item["function"]["name"] for item in metadata["tool_schemas"]}

    first = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "approve-1",
                "type": "function",
                "function": {"name": "demo__approved_action", "arguments": '{"job":"整理"}'},
            }
        ],
    }
    reply = "需要确认后才执行，确认吗？"
    content = await run_tool_turn(
        monkeypatch,
        metadata,
        make_responses(first, {"role": "assistant", "content": reply}),
        prompt_text="审批演示",
    )
    assert content == reply
    assert executed == []
    draft = pending_tool_draft(1, 2, 3)
    assert draft is not None
    assert draft.tool_name == "demo.approved_action"
    assert draft.arguments == {"job": "整理"}
    assert draft.requires_confirmation is True

    unrelated = assemble_tool_bundle(task="llm_chat", user_text="今天好热", bot_id=1, group_id=2, user_id=3)
    assert not unrelated.get("tool_choice_prefer")
    from pallas.product.llm.assembler.tools import assemble_turn_tools

    other, pending = assemble_turn_tools((1, 2, 4), "确认", source=None, is_to_me=True)
    assert not pending and not other.get("approval_consent")
    followup, pending = assemble_turn_tools((1, 2, 3), "确认", source=None, is_to_me=True)
    assert pending
    assert "demo__approved_action" in {item["function"]["name"] for item in followup["tool_schemas"]}
    assert followup["tool_choice_prefer"] == "required"
    assert followup["approval_consent"] == {"demo.approved_action": {"job": "整理"}}
    calls = [
        {
            "id": "approve-2",
            "type": "function",
            "function": {"name": "demo__approved_action", "arguments": "{}"},
        },
        {
            "id": "approve-3",
            "type": "function",
            "function": {"name": "demo__approved_action", "arguments": '{"job":"整理"}'},
        },
    ]
    final = await run_tool_turn(
        monkeypatch,
        followup,
        make_responses(
            {"role": "assistant", "content": "", "tool_calls": calls},
            {"role": "assistant", "content": "已确认"},
        ),
        prompt_text="确认",
    )
    assert final == "已确认"
    assert executed == [{"job": "整理"}]
    assert pending_tool_draft(1, 2, 3) is None


@pytest.mark.asyncio
async def test_wrong_approved_arguments_do_not_execute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm.tools.pending_args import pending_tool_draft

    executed: list[dict] = []

    async def handler(args: dict, _ctx=None) -> dict[str, object]:
        executed.append(dict(args))
        return {"ok": True, "result": {"summary": "done"}}

    register_tool(
        LlmToolSpec(
            name="demo.approved_action",
            description="需要确认的动作工具。",
            parameters={
                "type": "object",
                "properties": {"job": {"type": "string"}},
                "required": ["job"],
                "additionalProperties": False,
            },
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({"side_effect"}),
            hints=frozenset({"审批演示"}),
            approval_required=True,
        )
    )
    from types import SimpleNamespace

    from pallas.product.llm.tools.pending_args import remember_pending_tool_draft

    remember_pending_tool_draft(
        SimpleNamespace(bot_id=1, group_id=2, user_id=3),
        "demo.approved_action",
        {"job": "整理"},
        missing_required=(),
        source_text="审批演示",
        requires_confirmation=True,
    )
    metadata = assemble_tool_bundle(task="llm_chat", user_text="确认", bot_id=1, group_id=2, user_id=3)
    metadata["approval_consent"] = {"demo.approved_action": {"job": "整理"}}
    await run_tool_turn(
        monkeypatch,
        metadata,
        make_responses(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "wrong-1",
                        "type": "function",
                        "function": {"name": "demo__approved_action", "arguments": '{"job":"取消"}'},
                    }
                ],
            },
            {"role": "assistant", "content": "参数不一致，需要重新确认。"},
        ),
        prompt_text="确认",
    )
    assert executed == []
    draft = pending_tool_draft(1, 2, 3)
    assert draft is not None
    assert draft.arguments == {"job": "取消"}
    assert draft.requires_confirmation is True


def test_sensitive_reminder_rejected_before_consent_and_storage(tmp_path, monkeypatch):
    from pallas.product.llm.orchestration import task_store
    from pallas.product.llm.tools.wake_consent import wake_request, direct_wake_message

    path = tmp_path / "tasks.json"
    monkeypatch.setattr(task_store, "_path", lambda: path)
    monkeypatch.setattr("pallas.product.llm.secret_guard.collect_secret_values", lambda: ["configured-secret"])
    for body in ("备份sk-12345678901234567890再下线", "configured-secret"):
        event = SimpleNamespace(group_id=2, user_id=3, get_plaintext=lambda: f"十分钟后提醒我{body}")
        assert wake_request(event, 2, 3) is None
        args = {"seconds": 600, "text": body}
        assert direct_wake_message({"task.wait": args}, ["task.wait"]) is None
        with pytest.raises(ValueError):
            task_store.create_task("task.wait", args, bot_id=1, group_id=2, user_id=3)
    assert not path.exists()
