from __future__ import annotations

from pallas.core.platform.ai_callback.task_types import LLM_CHAT_TASK_TYPE
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.output_filter import (
    CHAT_HARD_BLOCK_PHRASES,
    _press_reply_to_limit,
    match_output_filter,
    output_filter_enabled,
    resolve_output_filtered_reply,
)


def test_match_output_filter_chat_hard_block_celebration_template(monkeypatch) -> None:
    from pallas.product.llm.config import LlmConfig

    monkeypatch.setattr(
        "pallas.product.llm.config.get_llm_config",
        lambda: LlmConfig(llm_output_filter_chat_hard_phrases=list(CHAT_HARD_BLOCK_PHRASES)),
    )
    hit = match_output_filter("晚安！希望每个庆典都能顺利举行", "chat")
    assert hit is not None
    assert hit.tier == "hard_block"
    assert hit.phrase == "希望每个庆典"


def test_match_output_filter_allows_doctor_term() -> None:
    hit = match_output_filter("博士在吗？", "chat")
    assert hit is None


def test_match_output_filter_chat_hard_block() -> None:
    hit = match_output_filter("您好，想聊点什么？", "chat")
    assert hit is not None
    assert hit.tier == "hard_block"
    assert hit.phrase == "聊点什么"


def test_match_output_filter_chat_soft_retry() -> None:
    hit = match_output_filter("今天很高兴见到你", "chat")
    assert hit is not None
    assert hit.tier == "soft_retry"
    assert hit.phrase == "很高兴"


def test_resolve_output_filtered_reply_allows_doctor_term() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    reply = "博士在吗？"
    assert resolve_output_filtered_reply(task, reply) == reply


def test_resolve_output_filtered_reply_allows_clean_text() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, "在的，咋了") == "在的，咋了"
    quoted = "我报名的是“边摸边装忙”组。"
    assert resolve_output_filtered_reply(task, quoted) == quoted
    steps = "点击“视图”→“冻结窗格”→“冻结首列”。"
    assert resolve_output_filtered_reply(task, steps) == steps


def test_resolve_output_filtered_reply_preserves_single_character_confirmation() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, "在。") == "在。"


def test_output_filter_enabled_defaults_true(monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.config.get_llm_config",
        lambda: LlmConfig(llm_output_filter_enabled=True),
    )
    assert output_filter_enabled() is True


def test_output_filter_can_be_disabled(monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.config.get_llm_config",
        lambda: LlmConfig(llm_output_filter_enabled=False),
    )
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, "您好") == "您好"


def test_match_output_filter_uses_configured_phrases(monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.config.get_llm_config",
        lambda: LlmConfig(llm_output_filter_chat_hard_phrases=["测试词"]),
    )
    hit = match_output_filter("这里有测试词", "chat")
    assert hit is not None
    assert hit.phrase == "测试词"


def test_chat_hard_block_phrases_non_empty() -> None:
    assert "博士" not in CHAT_HARD_BLOCK_PHRASES


def test_resolve_output_filtered_reply_blocks_attack_or_plugin_reply() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, "我操你妈。群里最近有啥新鲜事儿吗？") == ""
    assert resolve_output_filtered_reply(task, "匹配失败，积分不足18点") == ""


def test_resolve_output_filtered_reply_pass_is_silent() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, '{"reply":"PASS"}') == ""
    assert resolve_output_filtered_reply(task, "PASS") == ""


def test_resolve_output_filtered_reply_extracts_json_reply() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, '{"reply":"在的，咋了","intent":"chat"}') == "在的，咋了"


def test_resolve_output_filtered_reply_drops_token_leak() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, "你好 <thinking>x</thinking>") == ""


def test_resolve_output_filtered_reply_blocks_filler_and_soft_refuse() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, "还行吧") == ""
    assert resolve_output_filtered_reply(task, "哞~ 别这么说嘛，我们还是好朋友呢。还行吧。") == ""
    assert resolve_output_filtered_reply(task, "哈哈 Jest~") == ""
    # 口语里带「还行吧」但非整句垫词：允许
    assert resolve_output_filtered_reply(task, "谢谢，还行吧") == "谢谢，还行吧"


def test_resolve_output_filtered_reply_strips_orphan_leading_particle() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, "吧。深目的确是个特色。") == "深目的确是个特色。"


def test_resolve_output_filtered_reply_blocks_service_tone_after_strip() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, "吧。时间管理真的很重要呢。你有没有什么好方法来提高效率？") == ""
    assert resolve_output_filtered_reply(task, "得看设定啦。") == ""


def test_resolve_output_filtered_reply_preserves_normal_chat_sentences() -> None:
    """收窄后的内置风格词不应误杀正常聊天的继续/想聊/聊聊等表述。"""
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, "这个我还想继续聊") == "这个我还想继续聊"
    assert resolve_output_filtered_reply(task, "我还想聊这个问题") == "我还想聊这个问题"
    assert resolve_output_filtered_reply(task, "那咱们聊聊吗") == "那咱们聊聊吗"


def test_resolve_output_filtered_reply_soft_retry_is_non_destructive() -> None:
    """soft_retry 仅作非破坏性信号，不应静默丢弃整条回复。"""
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, "今天很高兴见到你") == "今天很高兴见到你"


def test_resolve_output_filtered_reply_preserves_normal_sentences_multi_bubble() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    reply = '{"reply_segments":["这个我还想继续聊","那咱们聊聊吗"]}'
    assert resolve_output_filtered_reply(task, reply) == "这个我还想继续聊\n那咱们聊聊吗"


def test_resolve_output_filtered_reply_honors_user_configured_hard_phrase(monkeypatch) -> None:
    """用户显式配置的 hard_block 契约即使包含泛短片段也须保留。"""
    monkeypatch.setattr(
        "pallas.product.llm.config.get_llm_config",
        lambda: LlmConfig(llm_output_filter_chat_hard_phrases=["继续聊"]),
    )
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    assert resolve_output_filtered_reply(task, "这个我还想继续聊") == ""


def test_resolve_output_filtered_reply_enforces_max_length() -> None:
    task = {
        "task_type": LLM_CHAT_TASK_TYPE,
        "reply_max_length": 20,
        "fallback_text": "行",
    }
    long = "听说你对科目录得挺全的，我这记性就没那么好啦。对了，你喜欢哪种动物啊？"
    assert resolve_output_filtered_reply(task, long) == "行"


def test_press_reply_to_limit_truncates_at_sentence_ending() -> None:
    pressed = _press_reply_to_limit("哎，今天真是累死了。明天还要早起呢。", max_len=12)
    assert len(pressed) <= 12
    assert pressed.endswith("。")


def test_press_reply_to_limit_keeps_single_bubble_when_no_clean_cut() -> None:
    text = "这个参数的中文名确实念起来有点长，你仔细读两遍可能就顺了"
    assert _press_reply_to_limit(text, max_len=12) == text


def test_press_reply_to_limit_truncates_at_space_separator() -> None:
    pressed = _press_reply_to_limit("早上好 今天天气真不错呀 出去走走吧", max_len=10)
    assert len(pressed) <= 10
    assert pressed == "早上好"


def test_resolve_output_filtered_reply_splits_overlength_short_band() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE, "reply_max_length": 12}
    reply = "哎呀这个我回头帮你查查。【我们吃个饭吧】。行了先这样。"
    filtered = resolve_output_filtered_reply(task, reply)
    assert filtered == "哎呀这个我回头帮你查查\n【我们吃个饭吧】\n行了先这样"
    assert all(len(segment) <= 12 for segment in filtered.split("\n"))


def test_resolve_output_filtered_reply_splits_past_single_bubble_cap() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE, "reply_max_length": 16, "reply_max_bubbles": 1}
    reply = "她开着飞船冲出了泰拉，没有后续了。"

    filtered = resolve_output_filtered_reply(task, reply)

    assert filtered == "她开着飞船冲出了泰拉\n没有后续了"


def test_resolve_output_filtered_reply_splits_overlength_reply_and_keeps_tail() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE, "reply_max_length": 12}
    reply = "今天先说第一件事。后面还有第二件事。最后还有第三件事。"

    filtered = resolve_output_filtered_reply(task, reply)

    assert filtered == "今天先说第一件事\n后面还有第二件事\n最后还有第三件事"
    assert all(len(segment) <= 12 for segment in filtered.split("\n"))


def test_resolve_output_filtered_reply_splits_at_commas_without_boundary_punctuation() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE, "reply_max_length": 10}
    reply = "先说第一件事，再说第二件事，最后再补一句"

    filtered = resolve_output_filtered_reply(task, reply)

    assert filtered == "先说第一件事\n再说第二件事\n最后再补一句"


def test_resolve_output_filtered_reply_splits_recognition_answer_when_over_cap() -> None:
    """识别问句的超限单泡应按句读拆成多泡，保留题目答案而非硬截断。"""
    task = {
        "task_type": LLM_CHAT_TASK_TYPE,
        "reply_max_length": 24,
        "user_text": "这是谁",
    }
    reply = "这是一个金发绿眼戴眼镜的年轻人。答案：这是柯西。"
    filtered = resolve_output_filtered_reply(task, reply)
    assert "这是柯西" in filtered
    for segment in filtered.split("\n"):
        assert len(segment) <= 24


def test_resolve_output_filtered_reply_splits_recognition_multi_segment_over_cap() -> None:
    """识别问句多段（join 后含换行）整体超限，仍应按断点重切保住答案而非压短。"""
    task = {
        "task_type": LLM_CHAT_TASK_TYPE,
        "reply_max_length": 26,
        "user_text": "这是谁",
    }
    reply = "这个看着像是个cosplay的妹子，黑长发、白衬衫、黑色短裤，但我不太确定具体是谁，感觉有点像宫子。\n这个是"
    filtered = resolve_output_filtered_reply(task, reply)
    assert "宫子" in filtered
    assert filtered.split("\n")
    for segment in filtered.split("\n"):
        assert len(segment) <= 26


def test_resolve_output_filtered_reply_splits_non_recognition_over_cap() -> None:
    """非识别问句超限时也完整拆成多泡，不丢掉后续内容。"""
    task = {"task_type": LLM_CHAT_TASK_TYPE, "reply_max_length": 12}
    reply = "哎呀这个我回头帮你查查。【我们吃个饭吧】。行了先这样。"
    filtered = resolve_output_filtered_reply(task, reply)
    assert filtered == "哎呀这个我回头帮你查查\n【我们吃个饭吧】\n行了先这样"
    assert all(len(segment) <= 12 for segment in filtered.split("\n"))


def test_resolve_output_filtered_reply_keeps_multi_bubble_when_each_fits() -> None:
    """多泡回复：每个气泡各自落在上限内时保持分条，而不是整串 join 后一刀切静默。"""
    task = {"task_type": LLM_CHAT_TASK_TYPE, "reply_max_length": 24}
    reply = '{"reply_segments":["这是土狼，会搞笑。","然后呢？","别怕别怕。"]}'
    filtered = resolve_output_filtered_reply(task, reply)
    assert filtered == "这是土狼，会搞笑。\n然后呢？\n别怕别怕。"
    for segment in filtered.split("\n"):
        assert len(segment) <= 24


def test_resolve_output_filtered_reply_keeps_long_tool_answer_across_bubbles() -> None:
    task = {
        "task_type": LLM_CHAT_TASK_TYPE,
        "reply_max_length": 20,
        "reply_max_bubbles": 8,
    }
    reply = "。".join(f"第{i}条资料内容" for i in range(1, 9)) + "。"

    filtered = resolve_output_filtered_reply(task, reply)

    segments = filtered.split("\n")
    assert 2 <= len(segments) <= 8
    assert "第1条资料内容" in filtered
    assert "第8条资料内容" in filtered
    assert all(len(segment) <= 20 for segment in segments)


def test_resolve_output_filtered_reply_blocks_cross_segment_hard_phrase(monkeypatch) -> None:
    """跨泡拼接出的 hard 短语不能被前段 soft 命中短路（issue B）。"""
    monkeypatch.setattr(
        "pallas.product.llm.config.get_llm_config",
        lambda: LlmConfig(llm_output_filter_chat_hard_phrases=["甲乙"]),
    )
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    reply = '{"reply_segments":["今天很高兴","甲","乙"]}'
    assert resolve_output_filtered_reply(task, reply) == ""


def test_resolve_output_filtered_reply_blocks_builtin_cross_segment_hard_phrase() -> None:
    """内置 hard 短语跨泡拼接也须拦截，不能用任一 soft 表示遮 hard。"""
    task = {"task_type": LLM_CHAT_TASK_TYPE}
    reply = '{"reply_segments":["有什么","想聊聊吗"]}'
    assert resolve_output_filtered_reply(task, reply) == ""


def test_resolve_output_filtered_reply_falls_back_to_clean_on_cross_segment_hard(monkeypatch) -> None:
    """跨泡 hard 命中后落到合法 fallback，而不是静默或原样放行。"""
    monkeypatch.setattr(
        "pallas.product.llm.config.get_llm_config",
        lambda: LlmConfig(llm_output_filter_chat_hard_phrases=["甲乙"]),
    )
    task = {"task_type": LLM_CHAT_TASK_TYPE, "fallback_text": "好的"}
    reply = '{"reply_segments":["今天很高兴","甲","乙"]}'
    assert resolve_output_filtered_reply(task, reply) == "好的"
