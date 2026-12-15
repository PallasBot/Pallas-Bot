"""保存被压缩的工具结果并提供原文回查与图片引用关联。"""

from __future__ import annotations

import html
import json
import re
import time
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

MAX_INLINE_RESULT_CHARS = 4000
DEFAULT_READ_RESULT_CHARS = 2000
MAX_READ_RESULT_CHARS = 8000
RESULT_TTL_SEC = 600.0
MAX_RESULTS_PER_OWNER = 8
MAX_STORED_RESULTS = 1024
TOOLS_READ_RESULT_NAME = "tools.read_result"
TOOLS_SEND_RESULT_IMAGE_NAME = "tools.send_result_image"

_lock = Lock()
_results: dict[tuple[tuple[int, int, int], str], StoredToolResult] = {}
_owner_results: dict[tuple[int, int, int], list[str]] = {}
_result_sequences: dict[tuple[int, int, int], int] = {}
_IMAGE_KEYS = frozenset({
    "image",
    "images",
    "image_url",
    "image_urls",
    "image_ref",
    "image_refs",
    "image_attachments",
})
_CQ_IMAGE_RE = re.compile(r"\[CQ:image,([^\]]+)\]")
_IMAGE_VALUE_KEYS = ("url", "image_url", "file", "src")


@dataclass(slots=True)
class StoredToolResult:
    result_id: str
    tool_name: str
    owner: tuple[int, int, int]
    text: str
    image_refs: list[dict[str, str]]
    updated_at: float
    sent_images: set[str] = field(default_factory=set)
    in_progress_images: set[str] = field(default_factory=set)
    uncertain_images: set[str] = field(default_factory=set)


def chat_scope(bot_id: int, group_id: int | None, user_id: int) -> tuple[int, int, int] | None:
    if isinstance(bot_id, bool) or not isinstance(bot_id, int) or bot_id <= 0:
        return None
    if group_id is not None and (isinstance(group_id, bool) or not isinstance(group_id, int) or group_id < 0):
        return None
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        return None
    return bot_id, 0 if group_id is None else group_id, user_id


def chat_scope_for_context(context: Any) -> tuple[int, int, int] | None:
    if context is None:
        return None
    return chat_scope(
        getattr(context, "bot_id", None),
        getattr(context, "group_id", None),
        getattr(context, "user_id", None),
    )


def serialize_tool_result(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False, default=str, separators=(",", ":"))


def extract_image_urls(result: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        url = str(value or "").strip()
        if not url.startswith(("http://", "https://")) or url in seen:
            return
        seen.add(url)
        urls.append(url)

    def collect(value: Any) -> None:
        if isinstance(value, str):
            if "[CQ:image," in value:
                for match in _CQ_IMAGE_RE.finditer(value):
                    attrs = {}
                    for item in match.group(1).split(","):
                        if "=" not in item:
                            continue
                        key, raw = item.split("=", 1)
                        attrs[key.strip()] = html.unescape(raw.strip())
                    add(attrs.get("url") or attrs.get("file") or "")
            elif value.strip().startswith(("http://", "https://")):
                add(value)
            return
        if isinstance(value, dict):
            for key in _IMAGE_VALUE_KEYS:
                item = value.get(key)
                if isinstance(item, str):
                    add(item)
                elif isinstance(item, dict):
                    add(str(item.get("url") or ""))
            for item in value.values():
                if isinstance(item, (dict, list)):
                    collect(item)
            return
        if isinstance(value, list):
            for item in value:
                collect(item)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if str(node.get("type") or "").strip().lower() == "image":
                collect(node)
            for key, value in node.items():
                if str(key).lower() in _IMAGE_KEYS:
                    collect(value)
                elif isinstance(value, (dict, list)):
                    walk(value)
                elif isinstance(value, str) and "[CQ:image," in value:
                    collect(value)
            return
        if isinstance(node, list):
            for item in node:
                walk(item)

    walk(result)
    return urls


def store_tool_result(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    tool_name: str,
    result: dict[str, Any],
    *,
    now: float | None = None,
) -> StoredToolResult | None:
    owner = chat_scope(bot_id, group_id, user_id)
    name = str(tool_name or "").strip()
    if owner is None or not name:
        return None
    ts = time.monotonic() if now is None else float(now)
    text = serialize_tool_result(result)
    urls = extract_image_urls(result)
    with _lock:
        prune_owner_locked(owner, ts)
        seq = _result_sequences.get(owner, 0) + 1
        result_id = f"r{seq}"
        refs = [{"image_id": f"{result_id}.img{index}", "url": url} for index, url in enumerate(urls, start=1)]
        record = StoredToolResult(
            result_id=result_id,
            tool_name=name,
            owner=owner,
            text=text,
            image_refs=refs,
            updated_at=ts,
        )
        _result_sequences[owner] = seq
        ids = _owner_results.setdefault(owner, [])
        ids.append(result_id)
        _results[(owner, result_id)] = record
        while len(ids) > MAX_RESULTS_PER_OWNER:
            old_id = ids.pop(0)
            _results.pop((owner, old_id), None)
        if len(_results) > MAX_STORED_RESULTS:
            oldest = sorted(_results, key=lambda item: _results[item].updated_at)
            for old_owner, old_id in oldest[: len(_results) - MAX_STORED_RESULTS]:
                _results.pop((old_owner, old_id), None)
                owner_ids = _owner_results.get(old_owner)
                if owner_ids and old_id in owner_ids:
                    owner_ids.remove(old_id)
                    if not owner_ids:
                        _owner_results.pop(old_owner, None)
        return record


def prune_owner_locked(owner: tuple[int, int, int], now: float) -> None:
    ids = _owner_results.get(owner, [])
    keep: list[str] = []
    for result_id in ids:
        record = _results.get((owner, result_id))
        if record is not None and now - record.updated_at <= RESULT_TTL_SEC:
            keep.append(result_id)
        else:
            _results.pop((owner, result_id), None)
    if keep:
        _owner_results[owner] = keep
    else:
        _owner_results.pop(owner, None)


def stored_tool_result(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    result_id: str,
    *,
    now: float | None = None,
) -> StoredToolResult | None:
    owner = chat_scope(bot_id, group_id, user_id)
    rid = str(result_id or "").strip()
    if owner is None or not rid:
        return None
    ts = time.monotonic() if now is None else float(now)
    with _lock:
        prune_owner_locked(owner, ts)
        return _results.get((owner, rid))


def stored_tool_result_summaries(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    *,
    limit: int = 3,
    now: float | None = None,
) -> list[dict[str, Any]]:
    owner = chat_scope(bot_id, group_id, user_id)
    if owner is None:
        return []
    ts = time.monotonic() if now is None else float(now)
    with _lock:
        prune_owner_locked(owner, ts)
        ids = list(_owner_results.get(owner, []))
        rows: list[dict[str, Any]] = []
        for result_id in reversed(ids[-max(1, limit) :]):
            record = _results.get((owner, result_id))
            if record is None:
                continue
            rows.append({
                "result_id": record.result_id,
                "tool": record.tool_name,
                "chars": len(record.text),
                "image_ids": [ref["image_id"] for ref in record.image_refs],
            })
        return rows


def result_recall_tool_names(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    *,
    now: float | None = None,
) -> frozenset[str]:
    owner = chat_scope(bot_id, group_id, user_id)
    if owner is None:
        return frozenset()
    ts = time.monotonic() if now is None else float(now)
    with _lock:
        prune_owner_locked(owner, ts)
        records = [_results[(owner, rid)] for rid in _owner_results.get(owner, []) if (owner, rid) in _results]
        if not records:
            return frozenset()
        names = {TOOLS_READ_RESULT_NAME}
        if any(record.image_refs for record in records):
            names.add(TOOLS_SEND_RESULT_IMAGE_NAME)
        return frozenset(names)


def read_stored_tool_result(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    result_id: str,
    *,
    keyword: str = "",
    offset: int = 0,
    max_chars: int = DEFAULT_READ_RESULT_CHARS,
    now: float | None = None,
) -> dict[str, Any]:
    record = stored_tool_result(bot_id, group_id, user_id, result_id, now=now)
    if record is None:
        return {"ok": False, "error": "result_not_found", "result": None}
    text = record.text
    total = len(text)
    limit = max(100, min(int(max_chars), MAX_READ_RESULT_CHARS))
    needle = str(keyword or "").strip()
    if needle:
        lowered = text.casefold()
        needle_folded = needle.casefold()
        positions: list[int] = []
        cursor = 0
        while True:
            found = lowered.find(needle_folded, cursor)
            if found < 0:
                break
            positions.append(found)
            cursor = found + max(1, len(needle_folded))
        matches: list[dict[str, Any]] = []
        used = 0
        for pos in positions:
            start = max(0, pos - 80)
            end = min(total, pos + len(needle) + 80)
            snippet = text[start:end]
            if matches and used + len(snippet) > limit:
                break
            matches.append({"offset": pos, "text": snippet[:limit]})
            used += len(snippet)
            if len(matches) >= 12 or used >= limit:
                break
        return {
            "ok": True,
            "error": "",
            "result": {
                "result_id": record.result_id,
                "tool": record.tool_name,
                "keyword": needle,
                "found": bool(matches),
                "matches": matches,
                "total_chars": total,
                "omitted_matches": max(0, len(positions) - len(matches)),
            },
        }
    start = max(0, min(int(offset or 0), total))
    end = min(total, start + limit)
    return {
        "ok": True,
        "error": "",
        "result": {
            "result_id": record.result_id,
            "tool": record.tool_name,
            "text": text[start:end],
            "offset": start,
            "total_chars": total,
            "next_offset": end if end < total else None,
            "has_more": end < total,
        },
    }


def claim_result_image_delivery(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    result_id: str,
    image_id: str = "",
    *,
    now: float | None = None,
) -> tuple[str, dict[str, str] | None]:
    owner = chat_scope(bot_id, group_id, user_id)
    rid = str(result_id or "").strip()
    if owner is None or not rid:
        return "not_found", None
    ts = time.monotonic() if now is None else float(now)
    with _lock:
        prune_owner_locked(owner, ts)
        record = _results.get((owner, rid))
        if record is None:
            return "not_found", None
        ref = resolve_image_ref(record, image_id)
        if ref is None:
            return "not_found", None
        if ref["image_id"] in record.sent_images:
            return "already", dict(ref)
        if ref["image_id"] in record.uncertain_images:
            return "uncertain", dict(ref)
        if ref["image_id"] in record.in_progress_images:
            return "in_progress", dict(ref)
        record.in_progress_images.add(ref["image_id"])
        return "claimed", dict(ref)


def resolve_image_ref(record: StoredToolResult, image_id: str) -> dict[str, str] | None:
    wanted = str(image_id or "").strip()
    if not record.image_refs:
        return None
    if not wanted:
        return record.image_refs[0]
    for ref in record.image_refs:
        if ref["image_id"] == wanted:
            return ref
    return None


def finish_result_image_delivery(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    result_id: str,
    image_id: str,
    *,
    success: bool | None,
) -> bool:
    owner = chat_scope(bot_id, group_id, user_id)
    if owner is None:
        return False
    with _lock:
        record = _results.get((owner, str(result_id or "").strip()))
        if record is None:
            return False
        record.in_progress_images.discard(image_id)
        if success is None:
            record.uncertain_images.add(image_id)
        elif success:
            record.sent_images.add(image_id)
        return True


def prepare_tool_result_context(
    context: Any,
    tool_name: str,
    result: dict[str, Any],
) -> tuple[dict[str, Any], StoredToolResult | None]:
    name = str(tool_name or "").strip()
    if context is None or name in {TOOLS_READ_RESULT_NAME, TOOLS_SEND_RESULT_IMAGE_NAME}:
        return result, None
    scope = chat_scope_for_context(context)
    if scope is None:
        return result, None
    text = serialize_tool_result(result)
    image_urls = extract_image_urls(result)
    if len(text) <= MAX_INLINE_RESULT_CHARS and not image_urls:
        return result, None
    record = store_tool_result(*scope, name, result)
    if record is None:
        return result, None
    ok = bool(result.get("ok", True)) if isinstance(result, dict) else True
    error = str(result.get("error") or "").strip() if isinstance(result, dict) else ""
    if len(text) > MAX_INLINE_RESULT_CHARS:
        preview = text[:1200].rstrip()
        if len(text) > 1200:
            preview += "…"
        display: dict[str, Any] = {
            "ok": ok,
            "error": error,
            "result_id": record.result_id,
            "tool": name,
            "truncated": True,
            "original_chars": len(text),
            "preview": preview,
            "recall_hint": (
                f"原始结果已压缩保存；需要未展示的细节时调用 {TOOLS_READ_RESULT_NAME}，"
                "传入 result_id，可按 keyword 或 offset/max_chars 回查原文；不要凭记忆补全。"
            ),
        }
    else:
        display = dict(result)
        display["result_id"] = record.result_id
    if record.image_refs:
        display["image_refs"] = [{"image_id": ref["image_id"]} for ref in record.image_refs]
        display["image_hint"] = (
            f"结果包含图片引用；需要发送给用户时调用 {TOOLS_SEND_RESULT_IMAGE_NAME}，"
            "传入 result_id 和 image_id；无法投递时如实说明，不要用占位符冒充已发送。"
        )
    return display, record


def clear_tool_results_for_tests() -> None:
    with _lock:
        _results.clear()
        _owner_results.clear()
        _result_sequences.clear()
