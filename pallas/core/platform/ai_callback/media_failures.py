"""媒体失败归因。跨服务只保留已知原因码和异常类型，不保存异常正文。"""

from __future__ import annotations

from typing import Any

from pallas.core.platform.ai_callback.task_types import MEDIA_EXECUTION_FAILURES, MEDIA_STAGE_FAILURES

_DETAIL_LABELS = {
    "no_slices": "切片后没有生成音频片段",
    "chunk_out_of_range": "请求的片段索引超出切片范围",
    "source_not_found": "未找到音频源文件",
    "separation_returned_no_output": "人声分离没有生成音频",
    "svc_returned_no_output": "音色转换没有生成音频",
    "mix_returned_no_output": "混音没有生成音频",
    "tts_returned_no_output": "语音合成没有生成音频",
    "no_playable_audio": "没有可播放的音频",
    "CouldntDecodeError": "音频解码失败",
    "CouldntEncodeError": "音频编码失败",
    "FileNotFoundError": "找不到所需文件",
    "PermissionError": "访问权限不足",
    "AssetBusyError": "媒体资源正被占用",
    "OSError": "系统读写或进程操作失败",
    "CalledProcessError": "外部命令执行失败",
    "TimeoutExpired": "外部命令执行超时",
    "TimeoutError": "操作超时",
    "ReadTimeout": "等待响应超时",
    "ConnectTimeout": "连接超时",
    "ConnectError": "建立连接失败",
    "ConnectionError": "连接失败",
    "HTTPStatusError": "上游返回异常 HTTP 状态",
    "OutOfMemoryError": "可用内存不足",
    "MemoryError": "内存分配失败",
    "ValueError": "参数或数据值无效",
    "TypeError": "数据类型不匹配",
    "RuntimeError": "执行时发生异常",
}

_DELIVERY_LABELS = {
    "media_read_failed": "读取回调媒体文件失败",
    "empty_media": "回调媒体文件为空",
    "missing_media": "回调没有附带媒体文件",
    "invalid_image": "图片格式校验失败",
    "missing_target": "未指定投递群",
    "bot_unavailable": "未找到在线的目标 Bot",
    "ActionFailed": "协议端拒绝发送",
    "NetworkError": "发送时发生网络错误，未确认送达",
    "CancelledError": "投递处理被取消，未确认送达",
}

_CLASS_LABELS = {
    "download_failed": "下载失败",
    "slice_failed": "音频切片失败",
    "separation_failed": "人声分离失败",
    "svc_failed": "音色转换失败",
    "mix_failed": "混音失败",
    "splice_failed": "音频拼接失败",
    "song_selection_failed": "选歌失败",
    "song_load_failed": "读取歌曲失败",
    "synthesis_failed": "语音合成失败",
    "submit_failed": "提交任务失败",
    "submit_rejected": "服务拒绝接收任务",
    "auth_failed": "服务鉴权失败",
    "queue_failed": "任务入队失败",
    "connect_failed": "提交时连接服务失败",
    "connect_error": "连接服务失败",
    "worker_lost": "执行进程失联",
    "model_unavailable": "模型不可用",
    "provider_unavailable": "上游服务不可用",
    "runtime_overloaded": "服务负载过高",
    "unsupported_operation": "服务不支持该操作",
    "invalid_upstream_response": "上游响应格式异常",
    "internal_error": "服务内部错误",
    "rate_limited": "请求受到限流",
    "content_rejected": "内容被上游拦截",
    "local_content_rejected": "内容被本地规则拦截",
    "upstream_rejected": "上游拒绝请求",
    "upstream_timeout": "上游响应超时",
    "delivery_failed": "结果投递失败",
    "delivery_unknown": "未能确认投递结果",
    "timeout": "任务超时",
    "task_failed": "未收到具体失败原因",
}


def media_failure_detail(value: object, *, delivery: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    code = value[:240].partition(":")[0].strip()
    return code if code in _DETAIL_LABELS or (delivery and code in _DELIVERY_LABELS) else None


def failed_stage_reason(stage: object, fallback: str) -> tuple[str, str | None]:
    if not isinstance(stage, dict) or stage.get("status") != "failed":
        return fallback, None
    reason = stage.get("failure_class")
    if not isinstance(reason, str) or reason not in MEDIA_EXECUTION_FAILURES or reason == "task_failed":
        stage_id = stage.get("stage") or stage.get("detail")
        reason = MEDIA_STAGE_FAILURES.get(stage_id, "task_failed") if isinstance(stage_id, str) else "task_failed"
    if fallback not in {"task_failed", reason}:
        return fallback, None
    return reason, media_failure_detail(stage.get("failure_detail"))


def apply_execution_failure(record: dict[str, Any], failure: str, detail: object = None) -> None:
    details = record["details"]
    diagnostic = None
    if failure in {"delivery_failed", "delivery_unknown"}:
        diagnostic = media_failure_detail(detail, delivery=True)
    elif record.get("local_draw_deadline") is None and failure in MEDIA_EXECUTION_FAILURES:
        stage = next((s for s in reversed(record["stages"]) if s.get("event") == "stage"), {})
        attempt = details.get("attempt")
        if attempt is None or stage.get("attempt") in (None, attempt):
            failure, diagnostic = failed_stage_reason(stage, failure)
        diagnostic = media_failure_detail(detail) or diagnostic
    if diagnostic:
        details["failure_detail"] = diagnostic
    record["failure_class"] = record["error"] = failure


def media_failure_summary(failure: str, details: dict[str, Any]) -> str:
    detail = media_failure_detail(details.get("failure_detail"), delivery=True)
    if detail:
        label = _DETAIL_LABELS.get(detail) or _DELIVERY_LABELS[detail]
        index = details.get("chunk_index")
        if detail == "chunk_out_of_range" and type(index) is int and 0 <= index <= 10_000_000:
            label += f"（请求索引 {index}）"
        return f"{label} [{detail}]"
    return _CLASS_LABELS.get(failure, "")
