from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


def test_redact_secrets_masks_configured_and_pattern_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import secret_guard

    secret = "very-secret-token-123456"
    monkeypatch.setattr(secret_guard, "collect_secret_values", lambda: [secret])
    cleaned, hit = secret_guard.redact_secrets(f"配置里是 {secret}，还有 sk-abcdefghijklmnop1234")
    assert hit is True
    assert secret not in cleaned
    assert "sk-abcdefghijklmnop1234" not in cleaned
    assert cleaned.count("[已屏蔽]") >= 2

    blocked, reason = secret_guard.check_outbound_leak(f"token={secret}")
    assert blocked is True
    assert "配置密钥" in reason and secret not in reason


def test_message_guard_redacts_inbound_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import message_guard, secret_guard

    secret = "sk-inbound-secret-1234567890"
    monkeypatch.setattr(secret_guard, "collect_secret_values", lambda: [])
    cleaned = message_guard.sanitize_user_message(f"帮我看看 {secret}")
    assert secret not in cleaned
    assert "[已屏蔽]" in cleaned


@pytest.mark.asyncio
async def test_group_delivery_blocks_outbound_secret_and_logs_redacted_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from pallas.core.platform.ai_callback.delivery import send_group_message_with_receipt
    from pallas.product.llm import secret_guard

    secret = "sk-outbound-secret-1234567890"
    log_path = tmp_path / "secret_leak.log"
    monkeypatch.setattr(secret_guard, "collect_secret_values", lambda: [])
    monkeypatch.setattr(secret_guard, "secret_leak_log_path", lambda: log_path)
    bot = MagicMock()
    bot.call_api = AsyncMock()
    bot.self_id = "10001"

    receipt = await send_group_message_with_receipt(bot, 200, f"key is {secret}")

    assert receipt.delivered is False
    bot.call_api.assert_not_awaited()
    log_text = log_path.read_text(encoding="utf-8")
    assert secret not in log_text
    assert "已屏蔽" in log_text


def test_log_secret_leak_redacts_before_truncating(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from pallas.product.llm import secret_guard

    secret = "boundary-secret-token-123456"
    log_path = tmp_path / "secret_leak.log"
    monkeypatch.setattr(secret_guard, "collect_secret_values", lambda: [secret])
    monkeypatch.setattr(secret_guard, "secret_leak_log_path", lambda: log_path)

    secret_guard.log_secret_leak("group", "test", "x" * 150 + secret)

    log_text = log_path.read_text(encoding="utf-8")
    assert secret[:8] not in log_text


def test_secret_guard_collects_provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import providers_store, secret_guard

    monkeypatch.setattr(
        providers_store,
        "load_providers_document",
        lambda: {"providers": [{"id": "p1", "api_key": "provider-key-abcdef123", "api_key_env": "SOME_ENV"}]},
    )
    monkeypatch.setenv("LLM_API_KEY", "env-api-key-123456")
    secrets = secret_guard.collect_secret_values()
    assert "provider-key-abcdef123" in secrets
    assert "env-api-key-123456" in secrets
    assert "SOME_ENV" not in secrets
