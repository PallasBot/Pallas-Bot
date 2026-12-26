"""Provider 错误类型 / 文案格式化与失败分类。"""

from __future__ import annotations

import json
from urllib.parse import urlparse

import httpx

from pallas.product.llm import provider_client as _repo
from pallas.product.llm.turn_telemetry import NO_OUTPUT_SHAPES

_PROVIDER_OUTPUT_FAILURE_CLASSES = frozenset({
    "refusal",
    "reasoning_only",
    "incomplete",
    "incomplete_token_limit",
    "provider_failed",
    "no_output",
    "invalid_payload",
    "unknown",
})


class LlmProviderError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        failure_class: str | None = None,
        no_output_shape: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.quota_exhausted = False
        self.failure_class = (
            failure_class
            if failure_class is None
            or isinstance(failure_class, str)
            and failure_class in _PROVIDER_OUTPUT_FAILURE_CLASSES
            else "unknown"
        )
        self.no_output_shape = (
            no_output_shape
            if self.failure_class == "no_output"
            and isinstance(no_output_shape, str)
            and no_output_shape in NO_OUTPUT_SHAPES
            else None
        )


class ModelQuotaCooldownError(LlmProviderError):
    """上游已明确额度不足，本次没有发出 HTTP 请求。"""


# 同 Provider 内换下一把密钥；400 等业务错误不换
API_KEY_FAILOVER_STATUSES = frozenset({401, 403, 429, 502, 503})


def should_failover_api_key(exc: BaseException) -> bool:
    return isinstance(exc, LlmProviderError) and exc.status in API_KEY_FAILOVER_STATUSES


def _provider_failure_class(exc: BaseException) -> str:
    if isinstance(exc, LlmProviderError) and exc.status is not None:
        return f"http_{exc.status}"
    if isinstance(exc, LlmProviderError) and exc.failure_class is not None:
        failure_class = exc.failure_class
        return (
            failure_class
            if isinstance(failure_class, str) and failure_class in _PROVIDER_OUTPUT_FAILURE_CLASSES
            else "unknown"
        )
    if isinstance(exc, TimeoutError):
        return "timeout"
    return "provider_error"


def _emit_provider_attempt(
    *,
    telemetry_context: dict[str, str] | None,
    decision: str,
    reason: str,
    provider: str,
    model: str,
    request_method: str,
    attempt: int,
    latency_ms: int,
    failure_class: str | None = None,
    no_output_shape: str | None = None,
    reported_model: str | None = None,
) -> None:
    if not (
        decision == "failed"
        and provider == "cpa"
        and failure_class == "no_output"
        and isinstance(no_output_shape, str)
        and no_output_shape in NO_OUTPUT_SHAPES
    ):
        no_output_shape = None
    context = telemetry_context if isinstance(telemetry_context, dict) else {}
    turn_id = str(context.get("turn_id") or "").strip()
    if not turn_id:
        return
    try:
        _repo.record_turn_event(
            turn_id=turn_id,
            stage="provider",
            decision=decision,
            reason=reason,
            text="",
            request_id=context.get("request_id"),
            provider=provider,
            model=model,
            requested_provider=context.get("requested_provider", provider),
            requested_model=context.get("requested_model", model),
            reported_model=reported_model,
            request_method=request_method,
            attempt=attempt,
            latency_ms=latency_ms,
            failure_class=failure_class,
            no_output_shape=no_output_shape,
        )
    except Exception:
        pass


def mask_api_key_hint(key: str) -> str:
    text = str(key or "").strip()
    if len(text) <= 9:
        return "****"
    return f"{text[:6]}*****{text[-3:]}"


def host_from_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        host = (urlparse(raw).hostname or "").strip()
    except Exception:
        return ""
    return host


def format_provider_http_error(status: int, body: str = "", *, limit: int = 200) -> str:
    """统一 HTTP 错误文案，保留 524 等状态码与短正文。"""
    detail = " ".join(str(body or "").split())
    if len(detail) > limit:
        detail = detail[: limit - 1] + "…"
    if detail:
        return f"HTTP {int(status)}: {detail}"
    return f"HTTP {int(status)}"


def format_provider_transport_error(exc: BaseException, *, url: str = "") -> str:
    """传输层失败：类型名 + host，避免 toast 只剩含糊「不可达」。"""
    host = host_from_url(url)
    name = type(exc).__name__
    if isinstance(exc, httpx.TimeoutException):
        label = "连接超时" if "Connect" in name else "请求超时"
    elif isinstance(exc, httpx.ConnectError):
        label = "连接失败"
    elif isinstance(exc, httpx.HTTPError):
        label = "网络错误"
    else:
        label = name or "请求失败"
    brief = " ".join(str(exc).split())
    if len(brief) > 160:
        brief = brief[:159] + "…"
    parts = [label]
    if host:
        parts.append(host)
    if brief and brief.lower() not in {label.lower(), name.lower()}:
        parts.append(brief)
    return " · ".join(parts)


def raise_provider_http_error(response: httpx.Response, *, redact: bool = False) -> None:
    status = response.status_code
    detail = f"provider status {status}" if redact else format_provider_http_error(status, response.text or "")
    exc = LlmProviderError(detail, status=status)
    if status == 429:
        try:
            data = json.loads(getattr(response, "text", "") or "{}")
        except ValueError:
            data = {}
        error = data.get("error", data) if isinstance(data, dict) else None
        if isinstance(error, dict):
            exc.quota_exhausted = error.get("code") in ("model_cooldown", "usage_limit_reached", "insufficient_quota")
    raise exc from None
