"""AI 异步任务回调 task_type 常量。"""

from __future__ import annotations

from typing import Literal

LLM_CHAT_TASK_TYPE = "llm_chat"
LEGACY_LLM_CHAT_TASK_TYPES = frozenset({LLM_CHAT_TASK_TYPE, "ollama"})
CHAT_DRUNK_TASK_TYPE = "chat"
DRAW_IMAGE_TASK_TYPE = "draw"
SING_TASK_TYPES = frozenset({"sing", "play", "request"})
TTS_TASK_TYPE = "tts"
VOICE_TASK_TYPES = SING_TASK_TYPES | {CHAT_DRUNK_TASK_TYPE, TTS_TASK_TYPE}
MEDIA_TASK_TYPES = SING_TASK_TYPES | {TTS_TASK_TYPE, DRAW_IMAGE_TASK_TYPE}

LLM_SESSION_TASK_TYPES = LEGACY_LLM_CHAT_TASK_TYPES

DEFAULT_FAIL_REPLY = "我习惯了站着不动思考。有时候啊，也会被大家突然戳一戳，看看睡着了没有。"


MediaSubmitFailure = Literal["submit_failed", "connect_failed", "submit_rejected", "auth_failed", "queue_failed"]
MEDIA_SUBMIT_FAILURES = frozenset({"submit_failed", "connect_failed", "submit_rejected", "auth_failed", "queue_failed"})
MEDIA_STAGE_FAILURES = {
    "download": "download_failed",
    "slice": "slice_failed",
    "separate": "separation_failed",
    "svc": "svc_failed",
    "mix": "mix_failed",
    "splice": "splice_failed",
    "select_song": "song_selection_failed",
    "load_song": "song_load_failed",
    "synthesize": "synthesis_failed",
}
MEDIA_EXECUTION_FAILURES = frozenset({
    "timeout",
    "connect_error",
    "provider_unavailable",
    "unsupported_operation",
    "invalid_upstream_response",
    "runtime_overloaded",
    "rate_limited",
    "task_failed",
    "internal_error",
    *MEDIA_STAGE_FAILURES.values(),
    "model_unavailable",
    "worker_lost",
    "queue_failed",
})
