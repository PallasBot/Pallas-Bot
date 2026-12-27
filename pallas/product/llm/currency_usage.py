"""按请求携带的币种分桶；多币种不提供伪造的单币种总额。"""

from __future__ import annotations

from typing import Any

from pallas.product.llm.token_cost import normalize_cost_currency

TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "cache_read_tokens", "cache_write_tokens")


def currency_rows(row: dict[str, Any], fallback: str = "") -> dict[str, dict[str, Any]]:
    """旧快照仅有原始币种和合计；不使用当前模型配置回填。"""
    parts = row.get("by_currency")
    if isinstance(parts, dict):
        return {str(key): dict(value) for key, value in parts.items() if isinstance(value, dict)}
    if not any(float(row.get(key) or 0) for key in (*TOKEN_FIELDS, "cost_total", "requests")):
        return {}
    currency = normalize_cost_currency(row.get("cost_currency", fallback))
    return {
        currency: {key: row[key] for key in (*TOKEN_FIELDS, "total_tokens", "cost_total", "requests") if key in row}
    }


def summarize_currency(row: dict[str, Any]) -> None:
    amounts = {
        currency: float(bucket.get("cost_total") or 0)
        for currency, bucket in row["by_currency"].items()
        if float(bucket.get("cost_total") or 0) > 0
    }
    currency, total = next(iter(amounts.items())) if len(amounts) == 1 else ("", 0.0)
    row["cost_total"] = total
    row["cost_currency"] = currency
    row["cost_mixed"] = len(amounts) > 1


def add_currency_usage(
    row: dict[str, Any], *, currency: str, prompt: int, completion: int, cache_read: int, cache_write: int, cost: float
) -> None:
    parts = row.setdefault("by_currency", {})
    bucket = parts.setdefault(normalize_cost_currency(currency), {})
    for key, value in zip(TOKEN_FIELDS, (prompt, completion, cache_read, cache_write), strict=True):
        bucket[key] = int(bucket.get(key) or 0) + value
    bucket["total_tokens"] = bucket["prompt_tokens"] + bucket["completion_tokens"]
    bucket["requests"] = int(bucket.get("requests") or 0) + 1
    bucket["cost_total"] = round(float(bucket.get("cost_total") or 0) + cost, 6)
    summarize_currency(row)
