"""入站密钥打码与出站泄露拦截。"""

from __future__ import annotations

import json
import os
import re
import time
from functools import lru_cache
from typing import Any

from nonebot import logger

_SECRET_ENV_NAME_RE = re.compile(
    r"(?:^|_)(?:API_?KEYS?|ACCESS_?KEYS?|SECRETS?|TOKENS?|PASSWORDS?|PASSWD|PRIVATE_?KEY)$",
    re.IGNORECASE,
)
_SECRET_FIELD_NAMES = frozenset({"api_key", "api_keys", "key", "token", "secret", "password", "passwd"})
_API_KEY_PATTERNS = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "sk- 前缀格式密钥"),
    (re.compile(r"\b(?:key|token)[-_][A-Za-z0-9]{16,}\b", re.IGNORECASE), "key/token 前缀格式密钥"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "GitHub token 格式"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS Access Key 格式"),
)
_MIN_SECRET_LEN = 8


def contains_secret_pattern(text: str) -> bool:
    """入站快速筛查，不读取 Provider 配置。"""
    return len(text) >= 19 and any(pattern.search(text) for pattern, _ in _API_KEY_PATTERNS)


def _add_secret_value(values: set[str], raw: Any) -> None:
    if isinstance(raw, (list, tuple)):
        for item in raw:
            _add_secret_value(values, item)
        return
    if not isinstance(raw, str):
        return
    text = raw.strip()
    if len(text) >= _MIN_SECRET_LEN and text not in values:
        values.add(text)


def _collect_from_object(values: set[str], obj: Any, *, depth: int = 0) -> None:
    if depth > 5:
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            name = str(key or "").strip().lower()
            if name in _SECRET_FIELD_NAMES:
                _add_secret_value(values, value)
                continue
            if name.endswith("_env"):
                continue
            _collect_from_object(values, value, depth=depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _collect_from_object(values, item, depth=depth + 1)


@lru_cache(maxsize=2048)
def is_secret_setting_name(name: str) -> bool:
    return _SECRET_ENV_NAME_RE.search(name) is not None


def collect_secret_values(*, read_only: bool = False) -> list[str]:
    """收集当前运行时配置中的敏感值（覆盖环境变量、仓库配置与 Provider 存储）。"""
    values: set[str] = set()
    sources: dict[str, str] = {}
    sources.update({str(k): str(v) for k, v in os.environ.items()})
    try:
        from pallas.core.foundation.config.repo_settings import merged_repo_settings_upper

        sources.update(merged_repo_settings_upper())
    except Exception:
        pass
    for key, value in sources.items():
        if is_secret_setting_name(str(key or "")):
            _add_secret_value(values, value)
    try:
        from pallas.product.llm.providers_store import load_providers_document, providers_store_path

        # 日志 sink 内不能调用可能写配置或再次记录日志的加载器。
        if read_only:
            document = json.loads(providers_store_path().read_text(encoding="utf-8"))
        else:
            document = load_providers_document()
        _collect_from_object(values, document)
    except Exception:
        pass
    return sorted(values, key=len, reverse=True)


def _redact_with_secrets(text: str, secrets: list[str]) -> tuple[str, str]:
    cleaned = str(text or "")
    if not cleaned:
        return cleaned, ""
    reasons: list[str] = []
    for secret in secrets:
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[已屏蔽]")
            if "命中配置密钥" not in reasons:
                reasons.append("命中配置密钥")
    for pattern, label in _API_KEY_PATTERNS:
        cleaned, count = pattern.subn("[已屏蔽]", cleaned)
        if count:
            reason = f"疑似{label}"
            if reason not in reasons:
                reasons.append(reason)
    return cleaned, "、".join(reasons)


def redact_secrets(text: str, *, secrets: list[str] | None = None) -> tuple[str, bool]:
    """返回 (打码后文本, 是否命中)；用于入站消息与日志脱敏。"""
    cleaned, reason = _redact_with_secrets(text, collect_secret_values() if secrets is None else secrets)
    return cleaned, bool(reason)


def check_outbound_leak(text: str) -> tuple[bool, str]:
    """检查出站文本是否疑似泄露密钥；命中时返回原因。"""
    _cleaned, reason = _redact_with_secrets(text, collect_secret_values())
    return bool(reason), reason


def secret_leak_log_path():
    from pallas.core.foundation.paths import DATA_ROOT

    return DATA_ROOT / "llm" / "security" / "secret_leak.log"


def log_secret_leak(direction: str, reason: str, context: str = "") -> None:
    """写入脱敏后的泄露事件记录，绝不保存原始密钥。"""
    try:
        path = secret_leak_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        safe_context, _ = redact_secrets(str(context or ""))
        safe_context = " ".join(safe_context.split())[:120]
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] {direction} | {reason} | {safe_context}\n")
    except Exception as exc:  # noqa: BLE001
        logger.debug("Secret leak log write skipped: {}", type(exc).__name__)
    logger.warning("Secret leak guard blocked [{}] output: [{}]", direction, reason)
