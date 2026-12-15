from pallas.product.llm.task_metrics import (
    clear_llm_task_metrics_for_tests,
    llm_task_metrics_snapshot,
    record_bot_llm_route,
    record_bot_llm_task,
)


def test_record_bot_llm_task_snapshot() -> None:
    clear_llm_task_metrics_for_tests()
    record_bot_llm_task("llm_chat", "submit_ok")
    record_bot_llm_task("llm_chat", "callback_fail")
    record_bot_llm_route("llm_chat", "plain_llm_chat")
    snap = llm_task_metrics_snapshot()
    assert snap["by_task"]["llm_chat"]["submit_ok"] == 1
    assert snap["by_task"]["llm_chat"]["callback_fail"] == 1
    assert snap["by_task"]["llm_chat"]["route_counts"] == {"plain_llm_chat": 1}
    clear_llm_task_metrics_for_tests()


def test_record_bot_llm_task_background_events() -> None:
    clear_llm_task_metrics_for_tests()
    record_bot_llm_task("llm_chat", "background_enqueued")
    record_bot_llm_task("llm_chat", "background_coalesced")
    snap = llm_task_metrics_snapshot()
    assert snap["by_task"]["llm_chat"]["background_enqueued"] == 1
    assert snap["by_task"]["llm_chat"]["background_coalesced"] == 1
    assert snap["totals"]["background_enqueued"] == 1
    assert snap["totals"]["background_coalesced"] == 1
    clear_llm_task_metrics_for_tests()


def test_track_llm_callback_ignores_retired_repeater_task() -> None:
    from pallas.product.llm.delivery import track_llm_callback

    clear_llm_task_metrics_for_tests()
    track_llm_callback(
        {"task_type": "repeater_fallback", "llm_route": "pipeline_generate"},
        "callback_ok",
    )
    track_llm_callback({"task_type": "repeater_fallback"}, "callback_ok")
    snap = llm_task_metrics_snapshot()
    assert "repeater_fallback" not in snap["by_task"]
    clear_llm_task_metrics_for_tests()


def test_track_llm_callback_records_explicit_llm_chat_route() -> None:
    from pallas.product.llm.delivery import track_llm_callback

    clear_llm_task_metrics_for_tests()
    track_llm_callback(
        {"task_type": "llm_chat", "llm_route": "plain_llm_chat"},
        "callback_ok",
    )
    snap = llm_task_metrics_snapshot()
    assert snap["by_task"]["llm_chat"]["callback_ok"] == 1
    assert snap["by_task"]["llm_chat"]["route_counts"] == {"plain_llm_chat": 1}
    clear_llm_task_metrics_for_tests()


def test_track_llm_callback_splits_reply_route_by_trigger() -> None:
    from pallas.product.llm.delivery import track_llm_callback

    clear_llm_task_metrics_for_tests()
    track_llm_callback({"task_type": "llm_chat", "speak_trigger": "to_me"}, "callback_ok")
    track_llm_callback({"task_type": "llm_chat", "speak_trigger": "alias"}, "callback_ok")
    track_llm_callback({"task_type": "llm_chat", "speak_trigger": "mention"}, "callback_ok")
    track_llm_callback({"task_type": "llm_chat", "speak_trigger": "ambient"}, "callback_ok")
    track_llm_callback({"task_type": "llm_chat", "speak_trigger": "followup"}, "callback_ok")
    snap = llm_task_metrics_snapshot()
    assert snap["by_task"]["llm_chat"]["route_counts"] == {
        "plain_llm_chat": 1,
        "alias": 2,
        "ambient": 1,
        "followup": 1,
    }
    clear_llm_task_metrics_for_tests()


def test_record_bot_llm_task_guardrail_events() -> None:
    clear_llm_task_metrics_for_tests()
    record_bot_llm_task("llm_chat", "persona_firewall_hit")
    record_bot_llm_task("llm_chat", "persona_firewall_retry")
    record_bot_llm_task("llm_chat", "output_filter_block")
    record_bot_llm_task("llm_chat", "reply_silenced")
    snap = llm_task_metrics_snapshot()
    chat_stats = snap["by_task"]["llm_chat"]
    assert chat_stats["persona_firewall_hit"] == 1
    assert chat_stats["persona_firewall_retry"] == 1
    assert chat_stats["output_filter_block"] == 1
    assert chat_stats["reply_silenced"] == 1
    assert snap["totals"]["output_filter_block"] == 1
    clear_llm_task_metrics_for_tests()
