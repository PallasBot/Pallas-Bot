"""LLM 请求级 usage 账本（按日 JSONL，含 token 与费用）。"""

from __future__ import annotations

import copy
import csv
import io
import json
import os
import threading
import time
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from pallas.product.llm.currency_usage import add_currency_usage

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_LOCK = threading.Lock()
_MAX_RETAIN_DAYS = 120
# 单日总量超过该值视为脏数据（旧 AI 侧曾灌入百亿级）
_MAX_SANE_DAY_TOKENS = 50_000_000


def usage_ledger_dir() -> Path:
    from pallas.core.foundation.paths import plugin_data_dir

    return plugin_data_dir("pb_webui", create=True) / "llm_usage"


def ledger_path_for_day(day: str) -> Path:
    day_key = str(day or "").strip()[:10]
    return usage_ledger_dir() / f"{day_key}.jsonl"


def append_usage_record(
    *,
    task: str | None,
    provider: str | None,
    model: str | None,
    prompt_tokens: int,
    completion_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    cost: float = 0.0,
    currency: str = "",
    pricing_rule: dict[str, Any] | None = None,
    trigger_source: str | None = None,
    group_id: str | int | None = None,
    day_key: str | None = None,
    ts: float | None = None,
) -> None:
    """追加一条请求级用量；失败静默（不影响热路径）。"""
    prompt = max(0, int(prompt_tokens))
    completion = max(0, int(completion_tokens))
    cache_read = max(0, int(cache_read_tokens))
    cache_write = max(0, int(cache_write_tokens))
    if prompt == 0 and completion == 0 and cache_read == 0 and cache_write == 0:
        return
    try:
        from pallas.product.llm.token_cost import normalize_cost_currency
        from pallas.product.llm.token_metrics import today_key

        day = str(day_key or today_key()).strip()[:10]
        if len(day) < 10:
            return
        row = {
            "ts": float(ts if ts is not None else time.time()),
            "day": day,
            "task": str(task or "llm_chat").strip().lower() or "llm_chat",
            "provider": str(provider or "").strip().lower(),
            "model": str(model or "").strip(),
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "cost": round(float(cost or 0.0), 6),
            "currency": normalize_cost_currency(currency),
        }
        source = str(trigger_source or "").strip().lower()
        if source:
            row["trigger_source"] = source
        group = "" if group_id is None else str(group_id).strip()[:32]
        if group:
            row["group_id"] = group
        if isinstance(pricing_rule, dict):
            row["pricing_rule"] = pricing_rule
        path = ledger_path_for_day(day)
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with _LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)
        _drop_day_aggregate_cache(day)
    except Exception:
        pass


def monthly_model_tokens(provider: str | None, model: str | None, *, ts: float | None = None) -> int:
    """返回上海自然月内已成功落盘的单模型 Token 总量。"""
    provider_key = str(provider or "").strip().lower()
    model_key = str(model or "").strip()
    if not provider_key or not model_key:
        return 0
    month = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=ZoneInfo("Asia/Shanghai")).strftime(
        "%Y-%m"
    )
    total = 0
    try:
        for path in usage_ledger_dir().glob("*.jsonl"):
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    try:
                        row = json.loads(line)
                        row_month = datetime.fromtimestamp(
                            float(row.get("ts") or 0), tz=ZoneInfo("Asia/Shanghai")
                        ).strftime("%Y-%m")
                    except (TypeError, ValueError, json.JSONDecodeError):
                        continue
                    if (
                        row_month != month
                        or str(row.get("provider") or "").strip().lower() != provider_key
                        or str(row.get("model") or "").strip() != model_key
                    ):
                        continue
                    total += sum(
                        max(0, int(row.get(key) or 0))
                        for key in ("prompt_tokens", "completion_tokens", "cache_read_tokens", "cache_write_tokens")
                    )
    except OSError:
        return 0
    return total


def _iter_day_files(day: str) -> list[Path]:
    day_key = str(day or "").strip()[:10]
    if len(day_key) < 10:
        return []
    root = usage_ledger_dir()
    if not root.is_dir():
        return []
    return sorted(path for path in root.glob(f"{day_key}*.jsonl") if path.is_file())


def _empty_day_bucket() -> dict[str, Any]:
    return {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "total_tokens": 0,
        "cost_total": 0.0,
        "cost_currency": "",
        "by_currency": {},
        "request_count": 0,
        "by_task": {},
        "by_provider": {},
        "by_model": {},
        "by_hour": {},
        "by_trigger_source": {},
        "by_group": {},
        "by_group_task": {},
        "source": "ledger",
    }


def _bump_breakdown(
    dst: dict[str, dict[str, Any]],
    key: str,
    *,
    prompt: int,
    completion: int,
    cache_read: int,
    cache_write: int,
    cost: float,
    currency: str,
) -> None:
    name = str(key or "").strip()
    if not name:
        return
    row = dst.setdefault(
        name,
        {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cost_total": 0.0,
            "requests": 0,
        },
    )
    row["prompt_tokens"] = int(row.get("prompt_tokens") or 0) + prompt
    row["completion_tokens"] = int(row.get("completion_tokens") or 0) + completion
    row["cache_read_tokens"] = int(row.get("cache_read_tokens") or 0) + cache_read
    row["cache_write_tokens"] = int(row.get("cache_write_tokens") or 0) + cache_write
    add_currency_usage(
        row,
        currency=currency,
        prompt=prompt,
        completion=completion,
        cache_read=cache_read,
        cache_write=cache_write,
        cost=cost,
    )
    row["requests"] = int(row.get("requests") or 0) + 1


_AGG_MEMO: dict[tuple[str, str], tuple[tuple[tuple[str, int, int], ...], dict[str, Any]]] = {}
_AGG_LOCK = threading.Lock()


def _day_files_signature(files: list[Path]) -> tuple[tuple[str, int, int], ...]:
    items: list[tuple[str, int, int]] = []
    for path in files:
        try:
            st = path.stat()
        except OSError:
            continue
        items.append((path.name, st.st_mtime_ns, st.st_size))
    return tuple(items)


def _day_aggregate_cache_path(day_key: str) -> Path:
    return usage_ledger_dir().parent / "llm_usage_aggregate" / f"{day_key}.json"


def _read_day_aggregate_cache(path: Path, sig: tuple[tuple[str, int, int], ...]) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("v") != 2:
        return None
    stored_sig = raw.get("sig")
    if not isinstance(stored_sig, list):
        return None
    try:
        parsed_sig = tuple(
            (str(item[0]), int(item[1]), int(item[2]))
            for item in stored_sig
            if isinstance(item, list) and len(item) == 3
        )
    except (TypeError, ValueError):
        return None
    if parsed_sig != sig:
        return None
    bucket = raw.get("bucket")
    return bucket if isinstance(bucket, dict) else None


def _write_day_aggregate_cache(path: Path, sig: tuple[tuple[str, int, int], ...], bucket: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        body = json.dumps({"v": 2, "sig": [list(item) for item in sig], "bucket": bucket}, ensure_ascii=False)
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _drop_day_aggregate_cache(day: str) -> None:
    day_key = str(day or "").strip()[:10]
    if len(day_key) < 10:
        return
    with _AGG_LOCK:
        for key in [key for key in _AGG_MEMO if key[1] == day_key]:
            _AGG_MEMO.pop(key, None)


def aggregate_day_from_ledger(day: str) -> dict[str, Any] | None:
    """汇总某日账本；无记录返回 None。"""
    files = _iter_day_files(day)
    if not files:
        return None
    day_key = str(day or "").strip()[:10]
    sig = _day_files_signature(files)
    root_key = (str(usage_ledger_dir()), day_key)
    if sig:
        with _AGG_LOCK:
            memo = _AGG_MEMO.get(root_key)
        if memo is not None and memo[0] == sig:
            return copy.deepcopy(memo[1])
        cached = _read_day_aggregate_cache(_day_aggregate_cache_path(day_key), sig)
        if cached is not None:
            with _AGG_LOCK:
                _AGG_MEMO[root_key] = (sig, cached)
            return copy.deepcopy(cached)
    bucket = _empty_day_bucket()
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            prompt = max(0, int(row.get("prompt_tokens") or 0))
            completion = max(0, int(row.get("completion_tokens") or 0))
            cache_read = max(0, int(row.get("cache_read_tokens") or 0))
            cache_write = max(0, int(row.get("cache_write_tokens") or 0))
            try:
                cost = round(float(row.get("cost") or 0.0), 6)
            except (TypeError, ValueError):
                cost = 0.0
            if cost != cost or cost < 0:
                cost = 0.0
            currency = str(row.get("currency") or "").strip().upper()
            bucket["prompt_tokens"] += prompt
            bucket["completion_tokens"] += completion
            bucket["cache_read_tokens"] += cache_read
            bucket["cache_write_tokens"] += cache_write
            add_currency_usage(
                bucket,
                currency=currency,
                prompt=prompt,
                completion=completion,
                cache_read=cache_read,
                cache_write=cache_write,
                cost=cost,
            )
            bucket["request_count"] += 1
            _bump_breakdown(
                bucket["by_task"],
                str(row.get("task") or "llm_chat"),
                prompt=prompt,
                completion=completion,
                cache_read=cache_read,
                cache_write=cache_write,
                cost=cost,
                currency=currency,
            )
            _bump_breakdown(
                bucket["by_provider"],
                str(row.get("provider") or ""),
                prompt=prompt,
                completion=completion,
                cache_read=cache_read,
                cache_write=cache_write,
                cost=cost,
                currency=currency,
            )
            _bump_breakdown(
                bucket["by_model"],
                str(row.get("model") or ""),
                prompt=prompt,
                completion=completion,
                cache_read=cache_read,
                cache_write=cache_write,
                cost=cost,
                currency=currency,
            )
            try:
                ts = float(row.get("ts") or 0)
            except (TypeError, ValueError):
                ts = 0.0
            if ts > 0:
                hour_key = time.strftime("%H", time.localtime(ts))
                _bump_breakdown(
                    bucket["by_hour"],
                    hour_key,
                    prompt=prompt,
                    completion=completion,
                    cache_read=cache_read,
                    cache_write=cache_write,
                    cost=cost,
                    currency=currency,
                )
            _bump_breakdown(
                bucket["by_trigger_source"],
                str(row.get("trigger_source") or "unknown"),
                prompt=prompt,
                completion=completion,
                cache_read=cache_read,
                cache_write=cache_write,
                cost=cost,
                currency=currency,
            )
            group_key = str(row.get("group_id") or "").strip()
            if group_key:
                _bump_breakdown(
                    bucket["by_group"],
                    group_key,
                    prompt=prompt,
                    completion=completion,
                    cache_read=cache_read,
                    cache_write=cache_write,
                    cost=cost,
                    currency=currency,
                )
                group_tasks = bucket["by_group_task"].setdefault(group_key, {})
                _bump_breakdown(
                    group_tasks,
                    str(row.get("task") or "llm_chat"),
                    prompt=prompt,
                    completion=completion,
                    cache_read=cache_read,
                    cache_write=cache_write,
                    cost=cost,
                    currency=currency,
                )
    if int(bucket["request_count"]) <= 0:
        return None
    bucket["total_tokens"] = int(bucket["prompt_tokens"]) + int(bucket["completion_tokens"])
    bucket["day_key"] = day_key
    for label in ("by_task", "by_provider", "by_model", "by_hour", "by_trigger_source", "by_group"):
        for values in bucket[label].values():
            values["total_tokens"] = int(values.get("prompt_tokens") or 0) + int(values.get("completion_tokens") or 0)
    for group_tasks in bucket["by_group_task"].values():
        for values in group_tasks.values():
            values["total_tokens"] = int(values.get("prompt_tokens") or 0) + int(values.get("completion_tokens") or 0)
    if sig:
        with _AGG_LOCK:
            _AGG_MEMO[root_key] = (sig, copy.deepcopy(bucket))
        _write_day_aggregate_cache(_day_aggregate_cache_path(day_key), sig, bucket)
    return bucket


def aggregate_ledger_range(*, start_day: str, end_day: str) -> dict[str, dict[str, Any]]:
    """返回 day -> tokens 快照（仅账本有数据的日期）。"""
    try:
        sd = date.fromisoformat(str(start_day).strip()[:10])
        ed = date.fromisoformat(str(end_day).strip()[:10])
    except ValueError:
        return {}
    if sd > ed:
        sd, ed = ed, sd
    out: dict[str, dict[str, Any]] = {}
    cur = sd
    while cur <= ed:
        key = cur.isoformat()
        bucket = aggregate_day_from_ledger(key)
        if bucket is not None:
            out[key] = bucket
        cur += timedelta(days=1)
    return out


def tokens_look_corrupt(tokens: dict[str, Any] | None) -> bool:
    """日汇总 token 是否明显异常（避免脏历史污染 7d/30d）。"""
    if not isinstance(tokens, dict):
        return False
    prompt = int(tokens.get("prompt_tokens") or 0)
    completion = int(tokens.get("completion_tokens") or 0)
    total = int(tokens.get("total_tokens") or 0) or (prompt + completion)
    return total > _MAX_SANE_DAY_TOKENS


def _ledger_files_in_range(start_day: str, end_day: str) -> list[Path]:
    try:
        sd = date.fromisoformat(str(start_day).strip()[:10])
        ed = date.fromisoformat(str(end_day).strip()[:10])
    except ValueError:
        return []
    if sd > ed:
        sd, ed = ed, sd
    files: list[Path] = []
    cur = sd
    while cur <= ed:
        files.extend(_iter_day_files(cur.isoformat()))
        cur += timedelta(days=1)
    return files


def iter_ledger_rows(start_day: str, end_day: str) -> Iterator[dict[str, Any]]:
    """按日迭代区间内账本原始记录（含 .wN 分片文件）；坏行静默跳过。"""
    for path in _ledger_files_in_range(start_day, end_day):
        try:
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict):
                        yield row
        except OSError:
            continue


def count_ledger_rows(start_day: str, end_day: str) -> int:
    """区间内非空账本行数（不解析 JSON，供导出提示）。"""
    total = 0
    for path in _ledger_files_in_range(start_day, end_day):
        try:
            with path.open(encoding="utf-8") as handle:
                total += sum(1 for line in handle if line.strip())
        except OSError:
            continue
    return total


_USAGE_CSV_HEADER = (
    "时间",
    "任务",
    "Provider",
    "模型",
    "输入 Token",
    "输出 Token",
    "缓存读 Token",
    "缓存写 Token",
    "总 Token",
    "费用",
    "币种",
    "定价规则",
    "触发来源",
    "群号",
)


def iter_usage_csv_lines(*, start_day: str, end_day: str) -> Iterator[str]:
    """产出请求级明细 CSV（BOM + CRLF，逐行块产出，调用方流式返回）。"""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(_USAGE_CSV_HEADER)
    yield "\ufeff" + buffer.getvalue()
    buffer.seek(0)
    buffer.truncate(0)
    for row in iter_ledger_rows(start_day, end_day):
        prompt = max(0, int(row.get("prompt_tokens") or 0))
        completion = max(0, int(row.get("completion_tokens") or 0))
        cache_read = max(0, int(row.get("cache_read_tokens") or 0))
        cache_write = max(0, int(row.get("cache_write_tokens") or 0))
        try:
            cost = round(float(row.get("cost") or 0.0), 6)
        except (TypeError, ValueError):
            cost = 0.0
        if cost != cost or cost < 0:
            cost = 0.0
        try:
            ts = float(row.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        rule = row.get("pricing_rule")
        rule_id = str(rule.get("rule_id") or "") if isinstance(rule, dict) else ""
        writer.writerow([
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts > 0 else "",
            str(row.get("task") or ""),
            str(row.get("provider") or ""),
            str(row.get("model") or ""),
            prompt,
            completion,
            cache_read,
            cache_write,
            prompt + completion,
            cost,
            str(row.get("currency") or ""),
            rule_id,
            str(row.get("trigger_source") or ""),
            str(row.get("group_id") or ""),
        ])
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)


def trim_old_ledger_files(*, retain_days: int = _MAX_RETAIN_DAYS) -> int:
    """删除过旧账本文件；返回删除数量。"""
    root = usage_ledger_dir()
    if not root.is_dir():
        return 0
    cutoff = date.today() - timedelta(days=max(1, int(retain_days)))
    removed = 0
    for path in root.glob("*.jsonl"):
        name = path.name
        day_part = name.split(".", 1)[0][:10]
        try:
            day = date.fromisoformat(day_part)
        except ValueError:
            continue
        if day < cutoff:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed
