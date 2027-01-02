from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.assembler.chat_prompt import ChatPromptAssembler
from pallas.product.llm.assembler.context import assemble_direct_chat_context
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.knowledge.models import KnowledgeInjectionResult
from pallas.product.llm.memory.inject import (
    MemoryInjectionResult,
    PersonFactsInjectionResult,
    RelationshipInjectionResult,
)
from pallas.product.llm.reply_shape import ReplyShapePolicy
from pallas.product.llm.turn_policy import TurnPolicy


@pytest.mark.asyncio
async def test_timeline_keeps_latest_complete_messages_and_matching_sources(monkeypatch):
    from pallas.product.llm.group_timeline import build_recent_group_timeline_context, format_group_timeline_context

    messages = [
        SimpleNamespace(
            user_id=i,
            time=i,
            sender_name="甲",
            message_id=i,
            reply_to_message_id=None,
            plain_text=f"第{i}条" + "长" * 230,
        )
        for i in range(1, 17)
    ]
    messages[0].raw_message = f"[CQ:image,file=a.jpg,url=https://example.com/old.jpg]{messages[0].plain_text}"
    context = format_group_timeline_context(messages, current_user_id=16)
    assert "当前发言人" in context.text
    assert "其他群友" in context.text
    assert len({line.split("：")[0] for line in context.text.splitlines()[1:]}) == len(context.snapshot_sources)
    assert len(context.text) <= 2400
    assert not context.images
    assert context.text.endswith(messages[-1].plain_text)
    assert [text for _, _, text in context.snapshot_sources] == [
        msg.plain_text for msg in messages if msg.plain_text in context.text
    ]
    messages[1].reply_to_message_id = 1
    repo = SimpleNamespace(find_recent_in_group=AsyncMock(return_value=messages))
    monkeypatch.setattr("pallas.product.llm.group_timeline.make_message_repository", lambda: repo)
    quoted = await build_recent_group_timeline_context(
        42, current_message_id=17, current_message_time=17, current_user_id=16, quoted_message_id=2
    )
    assert [uid for uid, _, _ in quoted.snapshot_sources] == [1, 2]
    assert len(quoted.images) == 1

    from pallas.product.llm.group_timeline import should_include_group_timeline

    assert should_include_group_timeline(is_to_me=False, speak_trigger="ambient", isolated_progress=True)
    assert not should_include_group_timeline(is_to_me=True, speak_trigger="to_me", isolated_progress=True)
    messages[-2].reply_to_message_id = 14
    messages[-1].raw_message = messages[0].raw_message
    progress = await build_recent_group_timeline_context(
        42, current_message_id=17, current_message_time=134, current_user_id=16, limit=4, isolated_progress=True
    )
    assert [uid for uid, _, _ in progress.snapshot_sources] == [14, 15, 16]
    assert "回其他群友" in progress.text
    assert not progress.images

    from pallas.product.llm.group_timeline import assemble_turn_timeline

    args = dict(
        scope=(99, 42, 16),
        message_id=17,
        event_time=17,
        trigger="ambient",
        is_to_me=False,
        quoted_id=2,
        target=None,
        bot_reply="",
    )
    visible = await assemble_turn_timeline(**args, isolated=False)
    assert visible.images and visible.snapshot and visible.quoted_topic == ""
    assert not visible.allow_ambient
    repo.find_recent_in_group.reset_mock()
    for mode in ("disable", "replace"):
        hidden = await assemble_turn_timeline(**args, isolated=False, override=mode)
        assert not (hidden.text or hidden.images or hidden.snapshot or hidden.allow_ambient)
    repo.find_recent_in_group.assert_not_awaited()
    isolated = await assemble_turn_timeline(**args, isolated=True)
    assert isolated.text and not (isolated.images or isolated.snapshot or isolated.allow_ambient)


@pytest.mark.asyncio
async def test_direct_topic_filters_timeline_before_images_and_snapshot(monkeypatch):
    from pallas.product.llm.group_timeline import assemble_turn_timeline

    rows = [
        SimpleNamespace(user_id=i, time=i, message_id=i, sender_name="甲", reply_to_message_id=None, plain_text=text)
        for i, text in enumerate(("今天签到成功", "路由器在数码城有售", "还在等快递"), start=1)
    ]
    rows[0].raw_message = "[CQ:image,file=a.jpg,url=https://example.com/old.jpg]今天签到成功"
    repo = SimpleNamespace(find_recent_in_group=AsyncMock(return_value=rows))
    monkeypatch.setattr("pallas.product.llm.group_timeline.make_message_repository", lambda: repo)
    args = dict(
        scope=(99, 42, 3),
        message_id=4,
        event_time=4,
        is_to_me=True,
        isolated=False,
        target=None,
        bot_reply="",
        current_text="你觉得今天去哪里买路由器？",
    )
    direct = await assemble_turn_timeline(**args, trigger="mention", quoted_id=None)
    assert [row["user_id"] for row in direct.snapshot] == [2, 3]
    assert not direct.images and "签到" not in direct.text
    quoted = await assemble_turn_timeline(**args, trigger="mention", quoted_id=1)
    assert quoted.images and "签到" in quoted.text
    missing = await assemble_turn_timeline(**args, trigger="mention", quoted_id=88)
    assert not (missing.images or missing.snapshot or missing.text or missing.allow_ambient)
    ambient = await assemble_turn_timeline(**args, trigger="ambient", quoted_id=None)
    assert ambient.images and len(ambient.snapshot) == 3


def test_quote_distinguishes_own_message_from_another_speaker():
    from pallas.product.llm.assembler.context import progress_history
    from pallas.product.llm.group_timeline import build_current_reply_context
    from pallas.product.llm.session_models import LlmChatTurn

    candidate = SimpleNamespace(message_id=1, sender_id=22, text="周五再交稿")
    args = {"target": candidate, "self_bot_id": 99, "explicitly_addressed": True}
    own = build_current_reply_context(**args, current_user_id=22)
    other = build_current_reply_context(**args, current_user_id=33)
    assert own != other and candidate.text in own and candidate.text in other
    old = [LlmChatTurn(role="user", content="我在准备面试", user_id=7, created_at=100)]
    assert progress_history("服务器上线了", old) == []
    assert progress_history("我刚考完驾照", []) == []
    assert progress_history("我面试通过了", old) == old
    assert progress_history("通过了", old) is None

    cup = [LlmChatTurn(role="user", content="我在做陶杯", user_id=7, created_at=101)]
    assert progress_history("我的陶杯出窑了", old + cup) == cup
    pair = [
        LlmChatTurn(role="user", content="猜我在做什么", user_id=7, created_at=102),
        LlmChatTurn(role="assistant", content="上次说的陶杯？我想看釉色", user_id=7, created_at=103),
    ]
    assert progress_history("我的陶杯出窑了", old + pair) == pair
    detail = pair[0].model_copy(update={"content": "釉色我选了海蓝", "created_at": 110})
    assert progress_history("我的陶杯出窑了", old + pair + [detail]) == pair + [detail]
    assert progress_history("我的陶杯出窑了", pair + [detail.model_copy(update={"user_id": 8})]) == pair
    assert progress_history("我的陶杯出窑了", pair[1:]) == []
    assert progress_history("我的陶杯出窑了", pair + old) == pair
    assert progress_history("服务器上线了", pair) == []
    assert progress_history("我的陶杯出窑了", [pair[0], pair[1].model_copy(update={"user_id": 8})]) == []
    from pallas.product.llm.turn_style_layers import build_scene_tone_hint, has_previous_exchange, recent_exchange_tone

    assert not build_scene_tone_hint("晚上来点轻松的，猫片还是喜剧？")
    assert not build_scene_tone_hint("裂的是高的，矮的好好的")
    assert build_scene_tone_hint("面试结束了")

    assert has_previous_exchange(pair[0].content, pair)
    assert not has_previous_exchange(old[0].content, old + pair)

    setback = [
        pair[0].model_copy(update={"content": "我面试又没过"}),
        pair[1].model_copy(update={"content": "准备了那么久，我都替你不甘心"}),
    ]
    pivot = "算了，打游戏去"
    assert recent_exchange_tone(pivot, setback, user_id=7, event_time=120)
    more = [
        pair[0].model_copy(update={"content": "面试名额就一个", "created_at": 110}),
        pair[1].model_copy(update={"content": "才一个啊", "created_at": 114}),
    ]
    assert recent_exchange_tone(pivot, setback + more, user_id=7, event_time=120)
    detail = [
        more[0].model_copy(update={"content": "名额上周就定了", "created_at": 118}),
        more[1].model_copy(update={"content": "那还让人跑一趟", "created_at": 119}),
    ]
    thread = setback + more + detail
    again = [more[0].model_copy(update={"content": "面试失败了真难受"}), more[1]]
    normal = recent_exchange_tone(pivot, again, user_id=7, event_time=130)
    stronger = recent_exchange_tone(pivot, setback + again, user_id=7, event_time=130)
    assert normal and stronger and stronger != normal
    assert recent_exchange_tone(pivot, setback + again, user_id=7, event_time=165) == normal
    duplicate = [setback[0].model_copy(update={"content": again[0].content}), setback[1]]
    assert recent_exchange_tone(pivot, duplicate + again, user_id=7, event_time=130) == normal
    unrelated = [setback[0].model_copy(update={"content": "比赛失败了真难受"}), setback[1]]
    assert recent_exchange_tone(pivot, unrelated + again, user_id=7, event_time=130) == normal
    faded = recent_exchange_tone(pivot, thread, user_id=7, event_time=130)
    assert faded and faded == recent_exchange_tone(pivot, setback, user_id=7, event_time=163)
    assert faded != recent_exchange_tone(pivot, setback, user_id=7, event_time=162)
    assert not recent_exchange_tone(pivot, thread, user_id=7, event_time=225)
    assert not recent_exchange_tone(pivot, setback + detail, user_id=7, event_time=130)
    assert not recent_exchange_tone("我面试终于通过了", setback, user_id=7, event_time=120)
    assert not recent_exchange_tone("面试结束了", setback, user_id=7, event_time=120)
    assert not recent_exchange_tone(pivot, setback + more, user_id=7, event_time=225)
    assert not recent_exchange_tone(pivot, setback, user_id=8, event_time=120)
    assert not recent_exchange_tone(pivot, setback, user_id=7, event_time=224)
    assert not recent_exchange_tone(pivot, setback, user_id=7, event_time=103)
    assert not recent_exchange_tone(pivot, setback, user_id=7, event_time=None)
    assert not recent_exchange_tone(pivot, setback[:1], user_id=7, event_time=120)
    for text in ("算了，不想再聊这个", "那帮我查天气", "换个话题", "我买了新键盘", "结果我说错了"):
        assert not recent_exchange_tone(text, setback, user_id=7, event_time=120)
    win = [
        pair[0].model_copy(update={"content": "我驾照终于考过了"}),
        pair[1].model_copy(update={"content": "好耶！"}),
    ]
    assert recent_exchange_tone("那今晚吃顿好的", win, user_id=7, event_time=120)
    license = [more[0].model_copy(update={"content": "我终于拿到驾照了"}), more[1]]
    positive = recent_exchange_tone(pivot, license, user_id=7, event_time=130)
    assert positive and positive != normal
    brighter = recent_exchange_tone(pivot, win + license, user_id=7, event_time=130)
    assert brighter and brighter not in {positive, stronger}
    assert recent_exchange_tone(pivot, setback + license, user_id=7, event_time=130) == positive
    assert progress_history("我也考完了", old) is None
    assert progress_history("我也考完驾照了", old) is None

    from pallas.product.llm.reply_variation import build_recent_reply_variation_hint

    replies = [
        LlmChatTurn(role="assistant", content=text, user_id=7, created_at=102)
        for text in ("蓝色陶杯很漂亮", "蓝色陶杯出窑啦", "这下稳了，真香", "这下稳了，收工")
    ]
    assert not build_recent_reply_variation_hint(cup + replies[:1])
    hint = build_recent_reply_variation_hint(cup + replies, current_text="蓝色陶杯")
    assert "陶杯" not in hint and "蓝色" not in hint
    assert hint.count("这下稳了") == 1
    photo = pair[1].model_copy(update={"content": "快给我看看成品！"})
    assert build_recent_reply_variation_hint([photo], current_text="高的试了雾蓝釉")
    assert not build_recent_reply_variation_hint([photo], current_text="你要看照片吗？")
    from pallas.product.llm.reply_variation import recent_action_replies

    recent = recent_action_replies([photo], user_id=7, event_time=120)
    assert build_recent_reply_variation_hint([], current_text="我的陶杯出窑了", action_replies=recent)
    assert not build_recent_reply_variation_hint([], current_text="给你看成品", action_replies=recent)
    assert not recent_action_replies([photo], user_id=8, event_time=120)
    assert not recent_action_replies([photo], user_id=7, event_time=224)
    assert not recent_action_replies([photo], user_id=7, event_time=102)
    questions = [photo.model_copy(update={"content": text}) for text in ("什么口味？", "留了几块？")]
    assert build_recent_reply_variation_hint(questions, current_text="最大的给你")
    assert not build_recent_reply_variation_hint(questions, current_text="你再问我一个问题")
    praise = [photo.model_copy(update={"content": text}) for text in ("真棒！", "好厉害")]
    assert build_recent_reply_variation_hint(praise, current_text="我还做了别的")
    assert not build_recent_reply_variation_hint(praise, current_text="快夸我")


def test_assembler_package_omits_retired_repeater_context() -> None:
    import pallas.product.llm.assembler as assembler

    assert not hasattr(assembler, "assemble_repeater_context")


@pytest.mark.asyncio
async def test_direct_chat_context_returns_retrieval_blocks_without_expression_append(monkeypatch) -> None:
    memory = AsyncMock(return_value=MemoryInjectionResult(system_prompt="memory", trace={"hit_count": 0}))
    knowledge = AsyncMock(return_value=KnowledgeInjectionResult(system_prompt="knowledge", trace={"hit_count": 0}))
    monkeypatch.setattr("pallas.product.llm.assembler.context.enrich_system_with_memory_context", memory)
    monkeypatch.setattr("pallas.product.llm.assembler.context.enrich_system_with_knowledge_sources", knowledge)
    monkeypatch.setattr(
        "pallas.product.llm.assembler.context.enrich_system_with_relationship_context",
        AsyncMock(return_value=RelationshipInjectionResult(system_prompt="", trace={"hit_count": 0})),
    )
    monkeypatch.setattr(
        "pallas.product.llm.assembler.context.enrich_system_with_person_facts",
        AsyncMock(return_value=PersonFactsInjectionResult(system_prompt="", trace={"hit_count": 0})),
    )
    monkeypatch.setattr("pallas.product.llm.knowledge.embedding_client.embedding_capability_trace", lambda _cfg: {})
    monkeypatch.setattr("pallas.product.llm.knowledge.vector_backend.vector_retrieve_mode", lambda _cfg: "hybrid")

    result = await assemble_direct_chat_context(
        bot_id=1,
        group_id=2,
        user_id=3,
        query_text="牛牛出来",
        cfg=LlmConfig(llm_chat_enabled=True),
        allow_persistent_memory=False,
    )

    assert result.memory == "memory"
    assert result.knowledge == "knowledge"
    assert result.relationship == ""
    assert result.person_facts == ""
    assert "expression" not in result.stage_durations_ms


@pytest.mark.asyncio
async def test_direct_chat_context_keeps_retrieval_blocks_separate(monkeypatch) -> None:
    memory = AsyncMock(return_value=MemoryInjectionResult(system_prompt="memory", trace={"hit_count": 0}))
    knowledge = AsyncMock(return_value=KnowledgeInjectionResult(system_prompt="knowledge", trace={"hit_count": 0}))
    monkeypatch.setattr("pallas.product.llm.assembler.context.enrich_system_with_memory_context", memory)
    monkeypatch.setattr("pallas.product.llm.assembler.context.enrich_system_with_knowledge_sources", knowledge)
    monkeypatch.setattr(
        "pallas.product.llm.assembler.context.enrich_system_with_relationship_context",
        AsyncMock(return_value=RelationshipInjectionResult(system_prompt="", trace={"hit_count": 0})),
    )
    monkeypatch.setattr(
        "pallas.product.llm.assembler.context.enrich_system_with_person_facts",
        AsyncMock(return_value=PersonFactsInjectionResult(system_prompt="", trace={"hit_count": 0})),
    )
    monkeypatch.setattr("pallas.product.llm.knowledge.embedding_client.embedding_capability_trace", lambda _cfg: {})
    monkeypatch.setattr("pallas.product.llm.knowledge.vector_backend.vector_retrieve_mode", lambda _cfg: "hybrid")

    result = await assemble_direct_chat_context(
        bot_id=1,
        group_id=2,
        user_id=3,
        query_text="牛牛出来",
        cfg=LlmConfig(llm_chat_enabled=True),
        allow_persistent_memory=False,
    )

    assert result.memory == "memory"
    assert result.knowledge == "knowledge"
    assert "expression" not in result.stage_durations_ms


@pytest.fixture
def provider_requests(monkeypatch):
    from pallas.product.llm import provider_client

    captured = []

    class Response:
        status_code = 200
        content = b"{}"

        def json(self):
            return {
                "choices": [{"message": {"role": "assistant", "content": "收到"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }

    class HttpClient:
        async def post(self, _url, *, json, **_kwargs):
            captured.append(json)
            return Response()

    async def get_client():
        return HttpClient()

    monkeypatch.setattr(provider_client, "get_llm_shared_httpx_client", get_client)
    monkeypatch.setattr("pallas.product.llm.providers_store.resolve_endpoint_candidates_for_task", lambda _task: [])
    monkeypatch.setattr("pallas.product.llm.providers_store.resolve_endpoint_for_task", lambda _task: None)
    return captured


def seed_group_references(monkeypatch, tmp_path, profile, recall):
    from pallas.product.llm.memory import consent, person_facts
    from pallas.product.llm.memory.relationship_store import RelationshipProfile

    monkeypatch.setattr(consent, "_store_path", lambda: tmp_path / "consent.json")
    facts = [f"兴趣编号{i}" for i in range(8)] + ["周三考试"] if profile == "long" else []
    rows = [
        person_facts.PersonFact(bot_id=1, group_id=42, user_id=7, content=text, source="conversation") for text in facts
    ]
    monkeypatch.setattr(person_facts, "_read_facts", lambda: rows)
    note = None if profile == "empty" else RelationshipProfile(content="希望被叫作阿禾", source="observe")
    monkeypatch.setattr("pallas.product.llm.memory.inject.retrieve_relationship_profile", AsyncMock(return_value=note))
    monkeypatch.setattr(
        "pallas.product.llm.assembler.context.enrich_system_with_memory_context",
        AsyncMock(return_value=MemoryInjectionResult(system_prompt="群内约定" if recall else "")),
    )
    monkeypatch.setattr(
        "pallas.product.llm.assembler.context.recall_mid_term_block",
        AsyncMock(return_value=("旧话题", 1) if recall else ("", 0)),
    )


def test_reply_contract_ignores_sampled_rhythm_but_keeps_delivery_limit():
    render = ChatPromptAssembler.reply_shape_block
    single = render(ReplyShapePolicy(1, 3, 1, 20, "short", "single", 64))
    multi = render(ReplyShapePolicy(2, 3, 4, 30, "short", "multi", 96))
    assert single == multi
    assert single != render(ReplyShapePolicy(1, 1, 1, 20, "short", "single", 64))


def assemble_group_prompt(context):
    assembler = ChatPromptAssembler()
    inputs = dict(
        core_persona="核心人设",
        self_identity="",
        context=context,
        turn_policy=TurnPolicy("fact", "serious", "ANSWER", False, False, False, True),
        reply_shape=ReplyShapePolicy(1, 2, 1, 40, "complete", "single", 128),
    )
    sections = dict(zip(assembler.section_ids, assembler.section_texts(**inputs), strict=True))
    return assembler.assemble(**inputs), sections


@pytest.mark.asyncio
async def test_returning_speaker_sees_only_current_fact_after_correction(monkeypatch, tmp_path):
    from pallas.product.llm.memory import consent, inject, mid_term, person_facts

    monkeypatch.setattr(consent, "_store_path", lambda: tmp_path / "consent.json")
    monkeypatch.setattr(inject, "retrieve_relationship_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(inject, "retrieve_memory_hits", AsyncMock(return_value=[]))
    monkeypatch.setattr(mid_term, "list_mid_term_summaries", AsyncMock(return_value=[]))
    monkeypatch.setattr(person_facts, "_store_path", lambda: tmp_path / "facts.json")
    now = 1_800_000_000
    monkeypatch.setattr(person_facts, "time", SimpleNamespace(time=lambda: now))
    cfg = LlmConfig(llm_chat_enabled=True, llm_knowledge_sources_enabled=False)

    async def prompt(query="考试安排", group=42, speaker=7):
        context = await assemble_direct_chat_context(
            bot_id=1, group_id=group, user_id=speaker, query_text=query, cfg=cfg
        )
        return assemble_group_prompt(context)[0]

    scope = {"bot_id": 1, "group_id": 42, "user_id": 7}
    old, new = "考试安排在周三", "考试安排在周五"
    assert old not in await prompt()
    fact = person_facts.save_person_fact(**scope, content=old)
    now += 86400
    assert old in await prompt()
    assert person_facts.correct_person_fact(fact.fact_id, new)
    now += 2 * 86400
    assert person_facts.save_person_fact_unless_corrected(**scope, content=old) is None
    returned = await prompt()
    assert new in returned
    assert old not in returned
    assert new not in await prompt("早")
    assert new not in await prompt(group=43)
    assert new not in await prompt(speaker=8)
    assert person_facts.forget_person_fact(fact.fact_id)
    assert new not in await prompt()


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["empty", "name", "long"])
@pytest.mark.parametrize("query", ["早", "然后呢", "上次说的考试是什么时候", "他们在讨论周末聚餐"])
async def test_group_relationship_at_provider(monkeypatch, tmp_path, provider_requests, profile, query):
    from pallas.product.llm.tool_loop import complete_with_tool_loop

    recall = "考试" in query
    seed_group_references(monkeypatch, tmp_path, profile, recall)
    cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_relationship_notes_enabled=True,
        llm_knowledge_sources_enabled=False,
        llm_base_url="http://provider.invalid/v1",
        llm_model="test-model",
        llm_tools_enabled=False,
    )
    context = await assemble_direct_chat_context(
        bot_id=1, group_id=42, user_id=7, query_text=query, cfg=cfg, group_timeline="甲：周末见\n乙：几点？"
    )
    prompt, sections = assemble_group_prompt(context)
    history = [{"role": "user", "content": "刚才的追问"}, {"role": "assistant", "content": "前一轮回答"}]
    await complete_with_tool_loop(
        system_prompt=prompt,
        messages=[*history, {"role": "user", "content": query}],
        metadata={"task": "llm_chat", "resolved_model": "test-model"},
        cfg=cfg,
    )
    assert len(provider_requests) == 1
    messages = provider_requests[0]["messages"]
    system = next(item["content"] for item in messages if item["role"] == "system")
    keys = ("relationship", "person_facts", "memory", "mid_term", "group_timeline")
    sizes = {key: len(sections[key]) for key in keys}
    sizes["history"] = sum(len(m["content"]) for m in messages[-3:-1])
    print("context_chars", profile, sizes, "name_hits", system.count("阿禾"), "ninth_fact", "周三考试" in system)
    assert messages[-3:-1] == history
    assert messages[-1]["content"] == query
    assert sections["group_timeline"] == context.group_timeline and context.group_timeline in system
    assert ("群内约定" in system) == ("旧话题" in system) == recall
    assert bool(sections["person_facts"]) == (profile == "long" and recall)
    assert ("周三考试" in system) == (profile == "long" and recall)
    assert "兴趣编号" not in system
    assert all(sections[key] in system for key in keys if sections[key])
    assert not context.relationship_trace["fallback"]
    if profile == "empty":
        assert not sections["relationship"] and "打过照面的群友" not in system
    else:
        assert sections["relationship"].count("阿禾") == system.count("阿禾") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["早！", "哈哈", "然后呢", "他呢", "他们的考试什么时候？"])
async def test_social_turn_keeps_name_without_optional_lookups(monkeypatch, tmp_path, query):
    seed_group_references(monkeypatch, tmp_path, "name", False)
    people, topics = AsyncMock(), AsyncMock()
    monkeypatch.setattr("pallas.product.llm.assembler.context.enrich_system_with_person_facts", people)
    monkeypatch.setattr("pallas.product.llm.assembler.context.recall_mid_term_block", topics)
    context = await assemble_direct_chat_context(
        bot_id=1,
        group_id=42,
        user_id=7,
        query_text=query,
        cfg=LlmConfig(llm_chat_enabled=True, llm_knowledge_sources_enabled=False),
    )
    assert "阿禾" in context.relationship
    assert not context.person_facts and not context.mid_term
    people.assert_not_awaited()
    topics.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("quote", "speaker", "age", "expected"),
    [
        (None, 7, 20, True),
        (None, 8, 20, False),
        (None, 7, 601, False),
        (None, 7, -5, False),
        ("", 7, 20, False),
        ("下周考试", 8, 20, True),
        ("周末聚餐", 7, 20, False),
    ],
)
async def test_personal_followup_uses_only_confirmed_topic(monkeypatch, tmp_path, quote, speaker, age, expected):
    from pallas.product.llm.session_models import LlmChatTurn

    seed_group_references(monkeypatch, tmp_path, "long", False)
    turn = LlmChatTurn(role="user", content="我在准备考试", user_id=speaker, created_at=1000 - age)
    context = await assemble_direct_chat_context(
        bot_id=1,
        group_id=42,
        user_id=7,
        query_text="然后呢？",
        recent_user_turns=[turn],
        event_time=1000,
        quoted_topic=quote,
        group_timeline="乙：我在准备考试",
        cfg=LlmConfig(llm_chat_enabled=True, llm_knowledge_sources_enabled=False),
    )
    assert ("周三考试" in context.person_facts) == expected
    assert "阿禾" in context.relationship


@pytest.mark.parametrize(
    ("event_time", "previous"),
    [
        (None, "考试"),
        (100, "考试"),
        (99, "考试"),
        (701, "考试"),
        (110, "【此前对话摘要】\n下周考试"),
        (110, "下周考试" * 40),
        (110, "早"),
        (110, "然后呢？"),
        (110, "他呢"),
    ],
)
def test_followup_does_not_search_past_invalid_anchor(event_time, previous):
    from pallas.product.llm.memory.planner import group_reference_query
    from pallas.product.llm.session_models import LlmChatTurn

    history = [LlmChatTurn(role="user", content=text, user_id=7, created_at=100) for text in ("考试", previous)]
    assert not group_reference_query(
        "然后呢", quoted_topic=None, recent_turns=history, user_id=7, event_time=event_time
    )


@pytest.mark.asyncio
async def test_private_mid_term_query_unchanged_for_greeting(monkeypatch, tmp_path):
    seed_group_references(monkeypatch, tmp_path, "empty", False)
    topics = AsyncMock(return_value=("旧话题", 2))
    monkeypatch.setattr("pallas.product.llm.assembler.context.recall_mid_term_block", topics)
    context = await assemble_direct_chat_context(
        bot_id=1,
        group_id=None,
        user_id=7,
        query_text="早",
        cfg=LlmConfig(llm_chat_enabled=True, llm_knowledge_sources_enabled=False),
    )
    topics.assert_awaited_once_with(bot_id=1, group_id=None, user_id=7, query_text="早")
    assert context.mid_term == "旧话题"
    assert context.personal_old_topics_injected_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["append", "disable", "replace"])
async def test_only_visible_relationship_suppresses_same_fact(monkeypatch, tmp_path, mode):
    from pallas.product.llm.memory.relationship_store import RelationshipProfile

    seed_group_references(monkeypatch, tmp_path, "long", False)
    profile = RelationshipProfile(content="周三考试", source="teach")
    monkeypatch.setattr(
        "pallas.product.llm.memory.inject.retrieve_relationship_profile", AsyncMock(return_value=profile)
    )
    context = await assemble_direct_chat_context(
        bot_id=1,
        group_id=42,
        user_id=7,
        query_text="考试什么时候",
        relationship_override=mode,
        cfg=LlmConfig(llm_chat_enabled=True, llm_knowledge_sources_enabled=False),
    )
    assert ("周三考试" in context.person_facts) == (mode != "append")


def seed_event_candidates(monkeypatch, tmp_path, hits, summaries):
    from pallas.product.llm.memory import inject, mid_term, person_facts

    hits = [dict(item, bot_id=1, group_id=42, visibility="group") for item in hits]
    summaries = [dict(item, bot_id=1, group_id=42, user_id=7) for item in summaries]
    monkeypatch.setattr(inject, "retrieve_memory_hits", AsyncMock(return_value=hits))
    monkeypatch.setattr(inject, "rank_memory_hits_by_feedback", lambda items, **kw: items)
    monkeypatch.setattr(inject, "retrieve_relationship_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(person_facts, "_read_facts", lambda: [])
    monkeypatch.setattr("pallas.product.llm.memory.consent._store_path", lambda: tmp_path / "consent.json")
    monkeypatch.setattr(mid_term, "list_mid_term_summaries", AsyncMock(return_value=summaries))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("聚餐怎么安排？", ["聚餐定在周五"]),
        ("还记得上次聚餐的安排吗？", ["聚餐定在周五", "聚餐地点在南门", "聚餐的旧话题"]),
    ],
)
async def test_shared_event_budget_at_provider(monkeypatch, tmp_path, provider_requests, query, expected):
    from pallas.product.llm.tool_loop import complete_with_tool_loop

    hits = [
        {"source": source, "content": text, "score": 90 - index}
        for index, (source, text) in enumerate([
            ("auto_episode_sum", "聚餐定在周五"),
            ("auto_episode_sum", "聚餐地点在南门"),
            ("teach", "聚餐暗号是香蕉"),
            ("auto_ip_knowledge", "游戏内的聚餐活动"),
        ])
    ]
    seed_event_candidates(monkeypatch, tmp_path, hits, [{"summary": "聚餐的旧话题"}])
    cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_knowledge_sources_enabled=False,
        llm_memory_rag_top_k=4,
        llm_tools_enabled=False,
        llm_base_url="http://provider.invalid/v1",
        llm_model="test-model",
    )
    context = await assemble_direct_chat_context(bot_id=1, group_id=42, user_id=7, query_text=query, cfg=cfg)
    prompt, _ = assemble_group_prompt(context)
    await complete_with_tool_loop(
        system_prompt=prompt,
        messages=[{"role": "user", "content": query}],
        metadata={"task": "llm_chat", "resolved_model": "test-model"},
        cfg=cfg,
    )
    assert len(provider_requests) == 1
    system = next(item["content"] for item in provider_requests[0]["messages"] if item["role"] == "system")
    assert "聚餐暗号是香蕉" in system and "游戏内的聚餐活动" in system
    assert [text for text in ("聚餐定在周五", "聚餐地点在南门", "聚餐的旧话题") if text in system] == expected
    trace = context.hybrid_retrieval_trace["memory"]
    assert trace["hit_count"] == len(trace["entries"]) == (3 if len(expected) == 1 else 4)
    assert all(entry["text_preview"] in system for entry in trace["entries"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "unrelated", "related"),
    [
        ("打王者", "群友晚上约玩瓦，其他三人先玩", ""),
        ("牛牛钓鱼", "群友正在备考英语", ""),
        ("浇水", "群友讨论服务器地址", ""),
        ("抢老婆", "群友讨论服务器地址", "群友讨论抢老婆"),
        ("浇水", "群友讨论服务器地址 ![浇水](https://example.com/img.jpg)", ""),
        ("还记得上次打王者吗？", "群友晚上约玩瓦，其他三人先玩", ""),
    ],
)
async def test_group_auto_summary_matches_current_topic(monkeypatch, tmp_path, query, unrelated, related):
    hits = [{"source": "auto_episode_summary", "content": unrelated, "score": 90}]
    if related:
        hits.append({"source": "auto_episode_sum", "content": related, "score": 80})
    seed_event_candidates(monkeypatch, tmp_path, hits, [])
    context = await assemble_direct_chat_context(
        bot_id=1,
        group_id=42,
        user_id=7,
        query_text=query,
        cfg=LlmConfig(llm_chat_enabled=True, llm_knowledge_sources_enabled=False),
    )

    expected = [unrelated] if query.startswith("还记得") else ([related] if related else [])
    assert [text for text in (unrelated, related) if text and text in context.memory] == expected
    trace = context.hybrid_retrieval_trace["memory"]
    assert [entry["text_preview"] for entry in trace["entries"]] == expected
    assert trace["hit_count"] == len(expected)
    assert trace["sources"] == (["auto_episode_summary"] if expected else [])


@pytest.mark.asyncio
async def test_image_markup_does_not_resurface_personal_notes(monkeypatch, tmp_path):
    from pallas.product.llm.memory import person_facts

    old = "旧话题 ![#640 #480](https://img.example/album/old.jpg)"
    new = "![#640 #480](https://img.example/album/new.jpg)"
    seed_event_candidates(monkeypatch, tmp_path, [], [{"summary": old}])
    fact = person_facts.PersonFact(bot_id=1, group_id=42, user_id=7, content=old, source="conversation")
    monkeypatch.setattr(person_facts, "_read_facts", lambda: [fact])
    for query in (new, "周末聚餐 " + new):
        context = await assemble_direct_chat_context(
            bot_id=1,
            group_id=42,
            user_id=7,
            query_text=query,
            cfg=LlmConfig(llm_chat_enabled=True, llm_knowledge_sources_enabled=False),
        )
        assert not context.person_facts
        assert not context.mid_term


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted", [False, True])
async def test_joke_in_visible_quote_is_not_a_second_memory(monkeypatch, tmp_path, quoted):
    joke = "这池谁抽谁是狗"
    timeline = f"【当前引用】阿禾：{joke}" if quoted else ""
    hits = [{"source": "auto_episode", "content": joke, "score": 90}] if quoted else []
    seed_event_candidates(monkeypatch, tmp_path, hits, [])
    context = await assemble_direct_chat_context(
        bot_id=1,
        group_id=42,
        user_id=7,
        query_text="怎么说",
        group_timeline=timeline,
        quoted_topic=joke if quoted else None,
        cfg=LlmConfig(llm_chat_enabled=True, llm_knowledge_sources_enabled=False),
    )
    prompt, _ = assemble_group_prompt(context)
    assert prompt.count(joke) == int(quoted)
    assert not context.memory and not context.mid_term


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query", ["之前提到的星轨项目怎么查？", "星轨项目怎么查？\n![#640 #480](https://img.example/album/new.jpg)"]
)
async def test_scoped_context_reaches_provider_without_other_group_or_bot_data(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    provider_requests,
    query,
) -> None:
    from pallas.product.llm.knowledge import registry as knowledge_registry
    from pallas.product.llm.knowledge.models import (
        KnowledgeChunkDecl,
        KnowledgeSourceDecl,
        KnowledgeSourceScope,
    )
    from pallas.product.llm.memory import consent, person_facts, store
    from pallas.product.llm.tool_loop import complete_with_tool_loop

    rows = [
        SimpleNamespace(
            id=index,
            bot_id=bot_id,
            group_id=group_id,
            content=content,
            keywords="星轨,项目",
            source="teach",
            importance=0.9,
            confidence=0.9,
            expires_at=0,
            visibility="group",
            created_at=1,
            updated_at=1,
            embedding_json=None,
            embedding_model=None,
        )
        for index, bot_id, group_id, content in (
            (1, 1, 42, "当前群的星轨项目记忆"),
            (2, 1, 41, "其他群的星轨项目哨兵"),
            (3, 2, 42, "其他机器人的星轨项目哨兵"),
        )
    ]

    rows.append(
        SimpleNamespace(**{
            **vars(rows[0]),
            "id": 4,
            "source": "auto_episode",
            "keywords": "img,example,album,jpg",
            "content": "无关旧图哨兵 ![#640 #480](https://img.example/album/old.jpg)",
        })
    )

    class QueryResult:
        def scalars(self):
            return self

        def all(self):
            return rows

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _statement):
            return QueryResult()

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(store, "is_llm_memory_store_available", lambda: True)
    monkeypatch.setattr(store, "_use_mongodb_backend", lambda: False)
    monkeypatch.setattr(store, "_use_postgresql_backend", lambda: True)
    monkeypatch.setattr(store, "get_session", lambda **_kwargs: Session())
    monkeypatch.setattr(store, "touch_memory_hit_timestamps", noop)
    monkeypatch.setattr("pallas.product.llm.memory.retrieve.vector_retrieve_mode", lambda _cfg=None: "keyword")
    monkeypatch.setattr("pallas.product.llm.knowledge.vector_backend.vector_retrieve_mode", lambda _cfg=None: "keyword")

    monkeypatch.setattr(person_facts, "_store_path", lambda: tmp_path / "person_facts.json")
    monkeypatch.setattr(consent, "_store_path", lambda: tmp_path / "person_consent.json")
    person_facts.save_person_fact(bot_id=1, group_id=41, user_id=7, content="星轨项目其他群人物事实哨兵")
    person_facts.save_person_fact(bot_id=1, group_id=42, user_id=7, content="星轨项目当前群人物事实")
    consent.set_consent(7, platform="qq", granted=True, scopes=["stable_preferences"])
    person_facts.save_person_fact(
        bot_id=1,
        group_id=42,
        user_id=7,
        content="星轨项目同意跨群复用的人物事实",
        scope="global",
    )

    current_bot_source = KnowledgeSourceDecl(
        source_id="test.current_bot",
        title="当前 bot 知识",
        scope=KnowledgeSourceScope.BOT,
        bot_id=1,
        chunks=[KnowledgeChunkDecl(title="星轨项目", content="当前 bot 的星轨项目知识", keywords="星轨,项目")],
    )
    other_bot_source = KnowledgeSourceDecl(
        source_id="test.other_bot",
        title="其他 bot 知识",
        scope=KnowledgeSourceScope.BOT,
        bot_id=2,
        chunks=[KnowledgeChunkDecl(title="星轨项目", content="其他 bot 知识哨兵", keywords="星轨,项目")],
    )
    monkeypatch.setattr(
        knowledge_registry,
        "iter_loaded_plugin_knowledge_sources",
        lambda: [
            ("test", "test", current_bot_source),
            ("test", "test", other_bot_source),
        ],
    )
    monkeypatch.setattr(
        "pallas.product.llm.knowledge.file_ingest.ensure_file_knowledge_registered",
        lambda **_kwargs: False,
    )
    monkeypatch.setattr(knowledge_registry, "_BUILTIN_SOURCES", [])
    monkeypatch.setattr("pallas.product.llm.memory.inject.retrieve_relationship_profile", AsyncMock(return_value=None))
    monkeypatch.setattr("pallas.product.llm.assembler.context.recall_mid_term_block", AsyncMock(return_value=("", 0)))

    cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_memory_rag_enabled=True,
        llm_knowledge_sources_enabled=True,
        llm_knowledge_file_ingest_enabled=False,
        llm_knowledge_min_score=1,
        llm_vector_retrieve="keyword",
        llm_embedding_model="stub",
        llm_base_url="http://provider.invalid/v1",
        llm_model="test-model",
        llm_tools_enabled=False,
    )
    context = await assemble_direct_chat_context(
        bot_id=1,
        group_id=42,
        user_id=7,
        query_text=query,
        cfg=cfg,
        group_timeline="【当前群时间线哨兵】",
    )
    system_prompt, _ = assemble_group_prompt(context)
    content, _assistant = await complete_with_tool_loop(
        system_prompt=system_prompt,
        messages=[{"role": "user", "content": query}],
        metadata={"task": "llm_chat", "resolved_model": "test-model"},
        cfg=cfg,
    )

    provider_system = next(item["content"] for item in provider_requests[0]["messages"] if item["role"] == "system")
    assert content == "收到"
    assert provider_requests[0]["messages"][-1]["content"] == query
    assert "无关旧图哨兵" not in provider_system
    assert "当前群的星轨项目记忆" in provider_system
    assert "当前群人物事实" in provider_system
    assert "同意跨群复用的人物事实" in provider_system
    assert "当前 bot 的星轨项目知识" in provider_system
    assert "其他群的星轨项目哨兵" not in provider_system
    assert "其他机器人的星轨项目哨兵" not in provider_system
    assert "其他群人物事实哨兵" not in provider_system
    assert "其他 bot 知识哨兵" not in provider_system
    assert "【当前群时间线哨兵】" in provider_system


@pytest.mark.asyncio
async def test_short_social_turn_skips_persistent_personal_retrieval_but_keeps_timeline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from pallas.product.llm.memory import consent, person_facts
    from pallas.product.llm.memory.relationship_store import RelationshipProfile

    monkeypatch.setattr(person_facts, "_store_path", lambda: tmp_path / "person_facts.json")
    monkeypatch.setattr(consent, "_store_path", lambda: tmp_path / "person_consent.json")
    person_facts.save_person_fact(bot_id=1, group_id=42, user_id=7, content="短回合不该出现的人物事实")

    async def relationship_profile(*_args, **_kwargs):
        return RelationshipProfile(content="短回合不该出现的关系事实")

    async def old_topic(*_args, **_kwargs):
        return [{"summary": "短回合不该出现的旧话题"}]

    relationship_retrieval = AsyncMock(side_effect=relationship_profile)
    monkeypatch.setattr("pallas.product.llm.memory.inject.retrieve_relationship_profile", relationship_retrieval)
    monkeypatch.setattr("pallas.product.llm.memory.mid_term.recall_related_mid_term_summaries", old_topic)
    monkeypatch.setattr("pallas.product.llm.knowledge.embedding_client.embedding_capability_trace", lambda _cfg: {})
    monkeypatch.setattr("pallas.product.llm.knowledge.vector_backend.vector_retrieve_mode", lambda _cfg: "keyword")
    monkeypatch.setattr(
        "pallas.product.llm.assembler.context.enrich_system_with_knowledge_sources",
        AsyncMock(
            return_value=KnowledgeInjectionResult(system_prompt="", trace={"hit_count": 0}),
        ),
    )

    context = await assemble_direct_chat_context(
        bot_id=1,
        group_id=42,
        user_id=7,
        query_text="今天怎么样",
        cfg=LlmConfig(llm_chat_enabled=True),
        allow_persistent_memory=False,
        group_timeline="【允许保留的群时间线】",
    )
    prompt = ChatPromptAssembler().assemble(
        core_persona="核心人设",
        self_identity="",
        turn_policy=TurnPolicy("emotion", "light", "ACK", True, True, False, False),
        context=context,
        reply_shape=ReplyShapePolicy(1, 1, 1, 20, "short", "single", 64),
    )

    assert "短回合不该出现的人物事实" not in prompt
    assert "短回合不该出现的关系事实" not in prompt
    assert "短回合不该出现的旧话题" not in prompt
    assert "【允许保留的群时间线】" in prompt
    relationship_retrieval.assert_not_awaited()
    from pallas.product.llm.memory.inject import read_turn_relationship

    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True, llm_memory_rag_enabled=False)
    snapshot = await read_turn_relationship(1, 42, 7, cfg)
    relationship_retrieval.return_value = None
    relationship_retrieval.side_effect = None
    for speaker in (7, 8):
        context = await assemble_direct_chat_context(
            bot_id=1,
            group_id=42,
            user_id=speaker,
            query_text="今天怎么样",
            cfg=cfg,
            turn_relationship=snapshot,
        )
        assert ("短回合不该出现的关系事实" in context.relationship) == (speaker == 7)
    assert relationship_retrieval.await_count == 2


@pytest.mark.asyncio
async def test_personal_followup_memory_is_scoped_recent_and_topic_matched(monkeypatch) -> None:
    import time

    from pallas.product.llm.assembler.context import assemble_group_experience_context
    from pallas.product.llm.memory.followup_guard import (
        clear_followup_guard_state_for_tests,
        mark_followup_memory_asked,
    )

    clear_followup_guard_state_for_tests()
    now = int(time.time())
    base = {
        "id": 501,
        "source": "auto_episode",
        "content": "正在做陶杯",
        "score": 90,
        "bot_id": 1,
        "group_id": 42,
        "visibility": "group",
        "user_id": 7,
        "created_at": now - 3600,
    }

    async def empty_mid_term(*_args, **_kwargs):
        return "", 0

    monkeypatch.setattr("pallas.product.llm.assembler.context.recall_mid_term_block", empty_mid_term)

    async def run(query: str, item: dict, explicit: bool = False):
        memory_result = MemoryInjectionResult(system_prompt="", trace={"entries": []}, shared_experiences=[item])
        text, _mid, _count = await assemble_group_experience_context(
            memory_result=memory_result,
            bot_id=1,
            group_id=42,
            user_id=7,
            query_text=query,
            topic=query,
            group_timeline="",
            existing_context=[],
            explicit_memory_recall=explicit,
            max_len=500,
        )
        return text, memory_result

    text, result = await run("我的陶杯出窑了", base)
    assert "正在做陶杯" in text
    assert result.trace["followup_entry_ids"] == ["501"]
    from pallas.product.llm.memory.retrieve import filter_memory_candidates_for_scope

    same_text = [{**base, "subject_user_id": uid} for uid in (8, 7)]
    scope = dict(bot_id=1, group_id=42, now=now)
    assert filter_memory_candidates_for_scope(same_text, user_id=7, **scope) == same_text[1:]
    assert not filter_memory_candidates_for_scope(same_text, **scope)
    assert not filter_memory_candidates_for_scope(
        same_text, bot_id=1, group_id=43, user_id=7, shared_group_ids={42}, now=now
    )
    from pallas.product.llm.memory import auto_episode
    from pallas.product.llm.memory.auto_episode import personal_episode_subject
    from pallas.product.llm.memory.followup_guard import asked_about_episode, reports_completion

    saved = AsyncMock(return_value=True)
    monkeypatch.setattr(auto_episode, "is_llm_memory_store_available", lambda: True)
    monkeypatch.setattr(auto_episode, "_cooldown_ok", lambda *args, **kwargs: True)
    monkeypatch.setattr(auto_episode, "_mark_written", lambda *args, **kwargs: None)
    monkeypatch.setattr(auto_episode, "save_memory_entry", saved)
    cfg = LlmConfig(llm_chat_enabled=True, llm_memory_rag_enabled=True, llm_memory_auto_episode_enabled=True)
    for plan in (
        "我最近在学做蛋糕",
        "我在准备驾照考试",
        "我在组一把机械键盘",
        "我最近在做陶杯，试了海蓝釉",
        "我明天考科二",
        "我下周去面试",
    ):
        assert await auto_episode.maybe_auto_save_episode(bot_id=1, group_id=42, user_id=7, user_text=plan, cfg=cfg)
        assert saved.await_args.kwargs["subject_user_id"] == 7
    for unsafe in ("我最近在医院检查病情", "我在帮朋友准备驾照考试", "我在想要不要换电脑", "我正在做什么呢"):
        assert not await auto_episode.maybe_auto_save_episode(
            bot_id=1, group_id=42, user_id=7, user_text=unsafe, cfg=cfg
        )

    offer = "我准备做两个杯子，成功了送你一个"
    args = dict(bot_id=1, group_id=42, user_id=7, user_text=offer, cfg=cfg)
    assert not await auto_episode.maybe_auto_save_episode(**args)
    assert await auto_episode.maybe_auto_save_episode(**args, addressed=True, delivered_reply="那我要蓝色的！")
    joint = saved.await_args.args[2]
    assert saved.await_args.kwargs["subject_user_id"] == 7 and "我要蓝色的" in joint
    assert personal_episode_subject("我准备替你做杯子", 7, addressed=True) is None
    assert personal_episode_subject("我明天考科二吗", 7) is None
    assert await auto_episode.maybe_auto_save_episode(**args, addressed=True, delivered_reply="你喜欢红色吗？")
    assert "红色" not in saved.await_args.args[2]
    for reply in ("我选蓝色的，算了，我选红色的。", "我选红色的，可以吗？", "如果有货，我选红色的。"):
        assert auto_episode.with_delivered_choice(offer, reply, 120) == offer
    assert "我更喜欢蓝色的" in auto_episode.with_delivered_choice(offer, "我更喜欢蓝色的，看着清爽。", 120)
    joint_item = {**base, "subject_user_id": 7, "content": joint}
    from pallas.product.llm.memory.auto_episode import extend_episode

    stage = extend_episode(joint, "我的杯子上釉了", 500)
    from pallas.product.llm.memory.followup_guard import progress_target

    query = "我的杯子上釉了"
    from pallas.product.llm.memory.retrieve import rank_memory_candidates

    for keywords in ("牛牛,准备", "杯子,蓝色"):
        ranked = rank_memory_candidates(query, [dict(joint_item, keywords=keywords)], mode="keyword")
        assert ranked[0]["score"] >= 12
    assert (await run(query, joint_item))[1].progress_target == (501, joint)
    assert not progress_target([joint_item], (1, 42, 8), query)
    assert not progress_target([joint_item], (1, 43, 7), query)
    assert not progress_target([joint_item, dict(joint_item, id=502)], (1, 42, 7), query)
    assert stage.startswith(joint) and "上釉了" in stage
    done = extend_episode(stage, "我的杯子出窑了！", 500)
    assert done.startswith(stage) and "出窑了" in done
    assert not extend_episode(stage, "我的杯子上釉了！", 500)
    assert not extend_episode(done, "我的杯子又出窑了", 500)
    for unsafe in (
        "他做的杯子出窑了",
        "如果我的杯子出窑了",
        "我朋友的杯子出窑了",
        "我换键盘了",
        "过了",
        "我的杯子出窑了吗",
    ):
        assert not extend_episode(joint, unsafe, 500)
    assert not extend_episode(joint, "我的杯子出窑了", len(joint) + 2)
    finished = dict(joint_item, content=done, created_at=now - 21 * 86400)
    assert done in (await run("还记得我的杯子吗", finished, explicit=True))[0]
    assert not (await run("我的杯子出窑了", dict(joint_item, content=done)))[0]
    from pallas.product.llm.memory.followup_guard import confirm_plan_history
    from pallas.product.llm.session_models import LlmChatTurn

    pair = [
        LlmChatTurn(role="user", user_id=7, content=offer, created_at=now - 3601),
        LlmChatTurn(role="assistant", user_id=7, content="那我要蓝色的！", created_at=now - 3600),
    ]
    lookup = AsyncMock(return_value={**joint_item, "expires_at": 0})
    monkeypatch.setattr("pallas.product.llm.memory.store.get_memory_entry", lookup)
    assert await confirm_plan_history(joint_item, pair)
    from pallas.product.llm.assembler.context import ChatContextBundle

    context = ChatContextBundle()
    checked = await context.with_active_plan(joint_item, [], "晚上好", checkin=True, max_len=500)
    assert checked and checked.followup_memory_entry_ids == (str(joint_item["id"]),)
    assert checked.memory.count(offer) == 1
    assert not await checked.with_active_plan(joint_item, [], "晚上好", checkin=True, max_len=500)
    assert not await confirm_plan_history(joint_item, [pair[0].model_copy(update={"content": "说点别的"}), pair[1]])
    lookup.return_value = None
    assert not await context.with_active_plan(joint_item, [], "晚上好", checkin=True, max_len=500)
    assert not await confirm_plan_history(joint_item, pair)
    assert "我要蓝色的" in (await run("我的杯子出窑了", joint_item))[0]
    assert reports_completion("我的杯子出窑了")
    assert not reports_completion("如果我的杯子出窑了呢？")
    assert not (await run("我买了蓝色的背包", joint_item))[0]
    for correction in ("杯子不是我做的", "我的杯子已经取消了", "杯子别再问了"):
        text, closed = await run(correction, joint_item)
        assert not text and closed.trace["closed_followup_ids"] == ["501"]
    assert not (await run("朋友的杯子已经取消了", joint_item))[1].trace.get("closed_followup_ids")

    kiln = {**base, "subject_user_id": 7, "content": "我正在做陶杯，明天入窑烧制，担心会裂", "embedding_score": 58}
    linked, _ = await run("今天又炸窑了", kiln)
    assert "入窑烧制" in linked
    exam = {**kiln, "content": "我在准备驾照考试，正在练习科目二", "embedding_score": 63}
    assert "科目二" in (await run("今天科二终于过了", exam))[0]
    assert not (await run("楼下蛋糕店关门了", {**kiln, "content": "我最近在学做蛋糕"}))[0]
    for query, item in (
        ("今天又炸窑了", {**kiln, "embedding_score": 30}),
        ("今天又炸窑了", {**kiln, "subject_user_id": 8}),
        ("朋友今天炸窑了", kiln),
        ("陶杯是朋友的，我没做", kiln),
        ("陶杯不是我做的", kiln),
        ("陶杯别再问了", kiln),
        ("我买了个蓝色杯子", {**kiln, "embedding_score": 85}),
    ):
        assert not (await run(query, item))[0]

    assert personal_episode_subject("我正在做陶杯，准备周末拿去烧制", 7) == 7
    for text in ("我朋友正在做陶杯", "我听说小李要做陶杯", "我在帮他做陶杯", "我们要做陶杯", "小李说我在做陶杯"):
        assert personal_episode_subject(text, 7) is None
    assert asked_about_episode("陶杯烧好了吗？", base["content"])
    assert not asked_about_episode("恭喜呀！", base["content"])
    assert not asked_about_episode("陶杯真好看", base["content"])
    assert not asked_about_episode("今天吃什么？", base["content"])
    assert not asked_about_episode("你准备什么时候出发？", "我准备烧制陶杯")
    unrelated, _ = await run("我正在准备驾照考试", {**base, "content": "我正在做陶杯"})
    assert not unrelated

    cases = [
        ("我的陶杯出窑了", {**base, "user_id": 8}),
        ("我的陶杯出窑了", {**base, "group_id": 43}),
        ("我的陶杯出窑了", {**base, "created_at": now - 8 * 86400}),
        ("早", base),
        ("现在几点了", base),
        ("服务器上线了", base),
        ("我的陶杯出窑了", {**base, "content": "在医院检查病情"}),
        ("我的陶杯出窑了", {**base, "content": "正在做陶杯，已经好了"}),
        ("我的陶杯出窑了", {**base, "followup_asked_at": now - 100}),
        ("我的陶杯出窑了", {**base, "visibility": "private"}),
        ("我的陶杯出窑了", {key: value for key, value in base.items() if key != "user_id"}),
        ("我的陶杯出窑了", {key: value for key, value in base.items() if key != "user_id"} | {"participants": [7, 8]}),
        ("我的陶杯出窑了", {key: value for key, value in base.items() if key != "user_id"} | {"speaker_id": 7}),
    ]
    for query, item in cases:
        blocked, blocked_result = await run(query, item)
        assert "正在做陶杯" not in blocked
        assert not blocked_result.trace.get("followup_entry_ids")

    mark_followup_memory_asked(1, 42, 7, result.trace["followup_entry_ids"])
    after_question, update = await run("我的杯子出窑了", joint_item)
    assert not after_question and update.progress_target == (501, joint)
    from pallas.product.llm.memory.inject import _ambient_episode_note_hits

    ambient = [LlmChatTurn(role="user", user_id=7, content="我的杯子出窑了", created_at=now)]
    assert not _ambient_episode_note_hits(ambient, query_text="还记得我的杯子吗", user_id=8, max_len=500)
    assert _ambient_episode_note_hits(ambient, query_text="还记得我的杯子吗", user_id=7, max_len=500)
    again, _ = await run("我的陶杯出窑了", base)
    assert "正在做陶杯" not in again

    recalled, _ = await run(
        "还记得上次做陶杯吗",
        {key: value for key, value in base.items() if key != "user_id"},
        explicit=True,
    )
    assert "正在做陶杯" in recalled


@pytest.mark.asyncio
async def test_relationship_guidance_hides_numeric_affinity_and_respects_serious_turn(monkeypatch) -> None:
    from pallas.product.llm.memory.inject import enrich_system_with_relationship_context
    from pallas.product.llm.memory.relationship_store import RelationshipProfile

    profile = RelationshipProfile(content="希望被叫作阿禾", affinity=0.5, source="observe")
    monkeypatch.setattr(
        "pallas.product.llm.memory.inject.retrieve_relationship_profile",
        AsyncMock(return_value=profile),
    )
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True, llm_knowledge_sources_enabled=False)

    normal = await enrich_system_with_relationship_context(
        "",
        bot_id=1,
        group_id=42,
        user_id=7,
        cfg=cfg,
        include_fallback=False,
        compact=True,
        query_text="周末一起玩吗",
    )
    serious = await enrich_system_with_relationship_context(
        "",
        bot_id=1,
        group_id=42,
        user_id=7,
        cfg=cfg,
        include_fallback=False,
        compact=True,
        query_text="我今天面试没过，好难受",
    )

    assert "阿禾" in normal.system_prompt
    assert "互动分寸" in normal.system_prompt
    assert "互相开玩笑" in normal.system_prompt
    assert "好感度" not in normal.system_prompt
    assert "+0.50" not in normal.system_prompt
    assert "认真回应" in serious.system_prompt
    assert "先收住玩笑" in serious.system_prompt


def test_self_reference_distinguishes_names_and_conversation_repair():
    from pallas.product.llm.session_models import LlmChatTurn
    from pallas.product.llm.turn_style_layers import conversation_repair
    from pallas.product.persona.self_identity import account_names, self_reference

    names = account_names("晴天牛牛", "云朵")
    assert self_reference("晴天牛牛！", names) == "call"
    assert self_reference("晴天牛牛也遇到了", names) == "mention"
    assert self_reference("晴天牛今天真好看", names) == "mention"
    assert not self_reference("晴天适合骑车", names)
    assert not self_reference("牛牛", names)
    assert self_reference("小云朵", account_names("云朵", "小云朵")) == "call"
    assert not self_reference("小云朵", account_names("其他账号", None))
    assert not self_reference("Marble", account_names("Mar", None))

    pair = [
        LlmChatTurn(role="user", content="晴天牛牛也遇到了", user_id=7, created_at=101),
        LlmChatTurn(role="assistant", content="晴天牛牛也这么倒霉？", user_id=7, created_at=105),
    ]
    assert conversation_repair("我说的晴天牛就是你", pair, names, 7, 110)
    assert conversation_repair("你理解错了", pair, names, 7, 110)
    assert not conversation_repair("晴天牛你吃饭了吗", pair, names, 7, 110)
    assert not conversation_repair("你理解错了", pair, names, 8, 110)
    assert not conversation_repair("你理解错了", pair, names, 7, 405)


def test_secondary_disposition_distinguishes_accounts_without_overriding_manual_style():
    from pallas.product.persona.account_profile import AccountPersonaProfile
    from pallas.product.persona.disposition import chat_disposition_prompt

    a = AccountPersonaProfile(energy=0.17, mischief=0.15)
    b = AccountPersonaProfile(energy=0.17, mischief=-0.15)
    assert chat_disposition_prompt({}, a) != chat_disposition_prompt({}, b)
    swapped = AccountPersonaProfile(energy=0.15, mischief=0.17)
    assert chat_disposition_prompt({}, a) == chat_disposition_prompt({}, swapped)
    explicit = {"disposition": {"approach": "喜欢听大家讲完再开口"}}
    assert chat_disposition_prompt(explicit, a) == chat_disposition_prompt(explicit, b)


def test_peer_mentioned_beyond_prompt_limit_is_retained():
    from pallas.product.persona.peer_bots_prompt import compile_peer_bots_prompt_for_message

    labels = [f"伙伴{index}" for index in range(10)]
    prompt = compile_peer_bots_prompt_for_message(self_bot_id=1, plain_text="伙伴9去了哪里", peer_labels=labels)
    assert "伙伴9" in prompt
    assert "伙伴0" not in prompt


def test_visual_followup_requires_matching_recent_delivered_exchange(monkeypatch):
    from pallas.product.llm import bot_reply_context as ctx
    from pallas.product.llm.session_models import LlmChatTurn

    scope = (17, 9, 21)
    turns = [
        LlmChatTurn(role="user", content="我也这样", user_id=21, created_at=101),
        LlmChatTurn(role="assistant", content="有点可惜", user_id=21, created_at=102),
    ]
    monkeypatch.setattr(ctx.time, "monotonic", lambda: 10)
    ctx.record_visual_exchange(scope, "有点可惜", "屏幕显示活动取消", 31)
    assert ctx.previous_visual_fact(scope, turns, None) == "屏幕显示活动取消"
    assert not ctx.previous_visual_fact((17, 9, 20), turns, None)
    assert not ctx.previous_visual_fact((17, 8, 21), turns, None)
    assert not ctx.previous_visual_fact((16, 9, 21), turns, None)
    assert not ctx.previous_visual_fact(scope, turns, 32)
    assert ctx.previous_visual_fact(scope, turns, 31)
    turns[-1].content = "换个话题吧"
    assert not ctx.previous_visual_fact(scope, turns, None)
    monkeypatch.setattr(ctx.time, "monotonic", lambda: 131)
    assert not ctx.previous_visual_fact(scope, turns, 31)


@pytest.mark.asyncio
async def test_group_mentions_survive_recording_and_vision_without_account_ids(monkeypatch):
    from pallas.core.platform.ingress.message_recorder import build_message
    from pallas.product.llm import sender_identity
    from pallas.product.llm.group_timeline import format_group_timeline_context
    from pallas.product.llm.message_guard import normalize_llm_chat_user_text

    monkeypatch.setattr(sender_identity, "_group_names", {})

    async def member_info(*, group_id, user_id):
        if user_id == 111111:
            return {"card": "晴天"}
        return {"card": "小雨\n123456789", "nickname": "雨"}

    bot = SimpleNamespace(self_id="111111", get_group_member_info=member_info)
    raw = "[CQ:at,qq=111111] 问[CQ:at,qq=123456789]来吗"
    await sender_identity.load_group_names(bot, 42, raw)
    for image in ("", "[CQ:image,file=x,url=https://example.org/x.jpg]"):
        text = normalize_llm_chat_user_text(raw + image, plain="问来吗", bot_self_id=111111, group_id=42)
        assert text == "问@小雨来吗" + image
        event = SimpleNamespace(group_id=42, user_id=2, original_message=raw + image, get_plaintext=lambda: "问来吗")
        message = build_message(event, bot)
        assert "@晴天" in message.plain_text and "@小雨" in message.plain_text
        context = format_group_timeline_context([message], self_bot_id=111111)
        assert "@小雨" in context.text and "123456789" not in context.text and "CQ:at" not in context.text
    assert normalize_llm_chat_user_text(raw, plain="问来吗", bot_self_id=111111, group_id=43) == "问@群友来吗"
    assert normalize_llm_chat_user_text("[CQ:at,qq=all]来吗", group_id=42) == "@全体成员来吗"
    assert sender_identity.speaker_label(111111, "", self_bot_id=111111, group_id=42) == "你自己（晴天）"


@pytest.mark.asyncio
async def test_history_and_timeline_show_beijing_midnight_and_idle_gap(monkeypatch):
    from pallas.product.llm import sender_identity, session_store
    from pallas.product.llm.group_timeline import format_group_timeline_context
    from pallas.product.llm.session_models import LlmChatTurn

    monkeypatch.setattr(sender_identity, "peer_bot_ids", lambda: {2, 3})
    monkeypatch.setattr(sender_identity, "resolve_managed_display_name", lambda uid: {2: "甲", 3: "乙"}.get(uid, ""))
    times = [1704124740, 1704128400]  # 北京时间 23:59、次日 01:00
    turns = [
        LlmChatTurn(role=role, content="发言", user_id=4, created_at=t)
        for role, t in zip(("user", "assistant"), times, strict=True)
    ]
    history = await session_store.build_llm_chat_messages(
        1,
        42,
        4,
        "现在",
        cfg=LlmConfig(llm_chat_enabled=True, llm_session_enabled=True),
        selected_history=turns,
        include_group_ambient=False,
    )
    assert [m.role for m in history] == ["user", "assistant", "user"]
    ambient, snapshots = session_store.format_group_ambient_block_with_snapshot(
        turns, bot_id=1, group_id=42, max_len=128
    )
    assert [s["text_preview"] for s in snapshots] == ["发言", "发言"]
    timeline = format_group_timeline_context(
        [
            SimpleNamespace(
                user_id=i, sender_name="", time=t, message_id=i, reply_to_message_id=None, plain_text="发言"
            )
            for i, t in enumerate(times, 2)
        ],
        self_bot_id=1,
    ).text
    assert "甲" in timeline and "乙" in timeline
    for block in (ambient, timeline, " ".join(m.content for m in history[:-1])):
        assert "23:59" in block and "01:00" in block and "跨日" in block and "61分钟" in block


@pytest.mark.asyncio
async def test_timeline_resolves_old_mentions_after_cache_loss(monkeypatch):
    from pallas.product.llm import group_timeline, sender_identity

    async def member_info(*, group_id, user_id):
        if user_id == 222222:
            raise TimeoutError
        return {"card": "333333", "nickname": "阿青"}

    row = SimpleNamespace(
        group_id=42,
        user_id=4,
        time=100,
        sender_name="发言者",
        message_id=1,
        reply_to_message_id=None,
        plain_text="转告",
        raw_message="[CQ:at,qq=333333]转告[CQ:at,qq=222222]",
    )
    monkeypatch.setattr(sender_identity, "_group_names", {})
    monkeypatch.setattr(group_timeline, "get_bots", lambda: {"1": SimpleNamespace(get_group_member_info=member_info)})
    repo = SimpleNamespace(find_recent_in_group=AsyncMock(return_value=[row]))
    monkeypatch.setattr(group_timeline, "make_message_repository", lambda: repo)
    context = await group_timeline.build_recent_group_timeline_context(
        42, current_message_id=2, current_message_time=101, self_bot_id=1
    )
    assert context.snapshot_sources == ((4, 100, "@阿青转告@群友"),)
    assert "333333" not in context.text and "222222" not in context.text


@pytest.mark.asyncio
async def test_recall_and_cached_media_on_group_timeline(monkeypatch):
    from pallas.core.platform.ingress import notice_gate
    from pallas.product.llm import group_timeline as timeline, reply_target_candidates as targets

    group = 8877
    rows = [
        SimpleNamespace(
            group_id=group,
            message_id=i,
            time=i,
            user_id=7,
            sender_name="甲",
            reply_to_message_id=None,
            plain_text="",
            raw_message=raw,
        )
        for i, raw in enumerate(
            [
                "已撤回",
                "[CQ:record,file=a]",
                "[CQ:mface,url=https://e/0]",
                *[f"[CQ:image,url=https://e/{n}]" for n in range(1, 5)],
            ],
            1,
        )
    ]
    rows[0].plain_text = "已撤回"
    repo = SimpleNamespace(find_recent_in_group=AsyncMock(return_value=rows))
    monkeypatch.setattr(timeline, "make_message_repository", lambda: repo)
    monkeypatch.setattr(notice_gate, "ingress_gate_runtime_active", lambda: True)
    monkeypatch.setattr(notice_gate, "try_claim_group_message_once", AsyncMock(return_value=True))
    for gid in (group, group + 1):
        targets.record_reply_target_candidate(group_id=gid, message_id=1, sender_id=7, text="已撤回")
    try:
        await notice_gate.ingress_notice_gate(
            None, SimpleNamespace(post_type="notice", notice_type="group_recall", group_id=group, message_id=1)
        )
        assert not targets.list_reply_target_candidates(group_id=group)
        assert targets.quote_decision({}, group, 1, LlmConfig()) == "quote_recalled"
        assert targets.list_reply_target_candidates(group_id=group + 1)
        cache = SimpleNamespace(
            content_hashes_by_cq_codes=AsyncMock(side_effect=lambda codes: dict.fromkeys(codes, "a" * 64))
        )
        monkeypatch.setattr(timeline, "make_image_cache_repository", lambda: cache)
        monkeypatch.setattr(
            timeline,
            "make_sticker_label_repository",
            lambda: SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(is_sticker=True, caption="猫猫挥手"))),
        )
        monkeypatch.setattr("pallas.product.llm.image_memory.recall_image_observations", lambda *a, **kw: ["雪山"])
        context = await timeline.build_recent_group_timeline_context(
            group, current_message_id=9, current_message_time=9
        )
        assert "已撤回" not in context.text and "语音" in context.text
        assert "表情包" in context.text and "猫猫挥手" in context.text
        assert context.text.count("雪山") == 1 and len(context.images) == 3
        cache.content_hashes_by_cq_codes.assert_awaited_once()
        rows[2].raw_message = "[CQ:mface,summary=挥手123456789]"
        cache.content_hashes_by_cq_codes.side_effect = lambda codes: {c: "a" * 64 for c in codes if "mface" not in c}
        text_only = await timeline.build_recent_group_timeline(group, current_message_id=9, current_message_time=9)
        assert text_only.count("雪山") == 4
        assert "挥手" in text_only and "123456789" not in text_only
        monkeypatch.setattr("pallas.product.llm.image_memory.recall_image_observations", lambda *a, **kw: [])
        labeled = await timeline.build_recent_group_timeline(group, current_message_id=9, current_message_time=9)
        assert "表情包：猫猫挥手" in labeled and "图片：猫猫挥手" not in labeled
    finally:
        targets.clear_reply_target_candidates()
