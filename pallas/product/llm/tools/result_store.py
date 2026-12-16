"""保存被压缩的工具结果并提供原文回查与图片引用关联。"""

from __future__ import annotations

import heapq
import html
import json
import re
import time
from array import array
from dataclasses import dataclass, field
from itertools import count
from threading import Lock
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

MAX_INLINE_RESULT_CHARS = 4000
DEFAULT_READ_RESULT_CHARS = 2000
MAX_READ_RESULT_CHARS = 8000
RESULT_TTL_SEC = 3600.0
MAX_RESULTS_PER_OWNER = 20
MAX_STORED_RESULTS = 1024
MAX_RESULT_BYTES = 256 * 1024
MAX_STORED_RESULT_BYTES = 16 * 1024 * 1024
MAX_IMAGES_PER_RESULT = 32
MAX_TOOL_RESULT_PREVIEW_CHARS = 1200
MAX_TOOL_RESULT_PREVIEW_INTENT_CHARS = 512
MAX_TOOL_RESULT_PREVIEW_SOURCE_CHARS = 64 * 1024
MAX_TOOL_RESULT_PREVIEW_NODES = 4096
TOOLS_READ_RESULT_NAME = "tools.read_result"
TOOLS_SEND_RESULT_IMAGE_NAME = "tools.send_result_image"

_lock = Lock()
_results: dict[tuple[tuple[int, int, int], str], StoredToolResult] = {}
_owner_results: dict[tuple[int, int, int], list[str]] = {}
_result_sequence = count(1)
_stored_result_bytes = 0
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
_PREVIEW_SPLIT_RE = re.compile(r"[\r\n]+|(?<=[。！？])|(?<=[.!?])(?=\s)")
_PREVIEW_ATOM_RE = re.compile(
    r"https?://[^\s<>\"'，。！？；]+|"
    r"(?<![\w])[A-Za-z0-9]+(?:[-_:][A-Za-z0-9]+)+(?![\w])|"
    r"(?<![\w])\d+(?:[.,]\d+)*(?:%|(?=[^\w]|$))(?![\w])",
    re.IGNORECASE,
)


@dataclass(slots=True)
class StoredToolResult:
    result_id: str
    tool_name: str
    owner: tuple[int, int, int]
    text: str
    image_refs: list[dict[str, str]]
    updated_at: float
    original_chars: int
    size_bytes: int
    omitted_images: int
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
    return _store_serialized(owner, name, serialize_tool_result(result), extract_image_urls(result), now=now)


def _store_serialized(
    owner: tuple[int, int, int], name: str, text: str, urls: list[str], *, now: float | None = None
) -> StoredToolResult:
    global _stored_result_bytes
    ts = time.monotonic() if now is None else float(now)
    original_chars = len(text)
    raw = text.encode("utf-8", errors="replace")
    # Reserve a small part of the entry budget for image references, even when text is long.
    name = name[:256]
    name_size = len(name.encode("utf-8", errors="replace"))
    budget = max(0, MAX_RESULT_BYTES - name_size)
    image_budget = budget // 4
    chosen: list[str] = []
    image_bytes = 0
    for url in urls:
        size = len(url.encode("utf-8", errors="replace"))
        if len(chosen) == MAX_IMAGES_PER_RESULT:
            break
        if image_bytes + size <= image_budget:
            chosen.append(url)
            image_bytes += size
    text_limit = budget - image_bytes
    stored_text = text if len(raw) <= text_limit else raw[:text_limit].decode("utf-8", errors="ignore")
    size_bytes = len(stored_text.encode("utf-8", errors="replace")) + image_bytes + name_size
    with _lock:
        for key, record in tuple(_results.items()):
            if ts - record.updated_at > RESULT_TTL_SEC:
                _drop_result_locked(*key)
        result_id = f"r{next(_result_sequence)}"
        refs = [{"image_id": f"{result_id}.img{index}", "url": url} for index, url in enumerate(chosen, start=1)]
        record = StoredToolResult(
            result_id=result_id,
            tool_name=name,
            owner=owner,
            text=stored_text,
            image_refs=refs,
            updated_at=ts,
            original_chars=original_chars,
            size_bytes=size_bytes,
            omitted_images=len(urls) - len(chosen),
        )
        while _owner_results.get(owner) and len(_owner_results[owner]) >= MAX_RESULTS_PER_OWNER:
            _drop_result_locked(owner, _owner_results[owner][0])
        while _results and (
            len(_results) >= MAX_STORED_RESULTS or _stored_result_bytes + size_bytes > MAX_STORED_RESULT_BYTES
        ):
            _drop_result_locked(*next(iter(_results)))
        if size_bytes <= MAX_STORED_RESULT_BYTES:
            _results[(owner, result_id)] = record
            _owner_results.setdefault(owner, []).append(result_id)
            _stored_result_bytes += size_bytes
        return record


def _drop_result_locked(owner: tuple[int, int, int], result_id: str) -> None:
    global _stored_result_bytes
    dropped = _results.pop((owner, result_id), None)
    if dropped is not None:
        _stored_result_bytes -= dropped.size_bytes
    ids = _owner_results.get(owner)
    if ids and result_id in ids:
        ids.remove(result_id)
        if not ids:
            _owner_results.pop(owner, None)


def prune_owner_locked(owner: tuple[int, int, int], now: float) -> None:
    for result_id in tuple(_owner_results.get(owner, [])):
        record = _results[(owner, result_id)]
        if now - record.updated_at > RESULT_TTL_SEC:
            _drop_result_locked(owner, result_id)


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
        # Case folding may expand one source character into several characters (e.g. ß → ss).
        source_indices = None
        if len(lowered) != total:
            source_indices = array("I")
            for index, char in enumerate(text):
                source_indices.extend([index] * len(char.casefold()))
        matches: list[dict[str, Any]] = []
        matched_count = 0
        used = 0
        cursor = 0
        while True:
            found = lowered.find(needle_folded, cursor)
            if found < 0:
                break
            cursor = found + len(needle_folded)
            pos = found if source_indices is None else source_indices[found]
            end_pos = cursor if source_indices is None else source_indices[cursor - 1] + 1
            matched_count += 1
            if len(matches) >= 12 or used >= limit:
                continue
            available = limit - used
            start = max(0, pos - min(80, max(0, available - (end_pos - pos)) // 2))
            end = min(total, end_pos + 80, start + available)
            snippet = text[start:end]
            matches.append({"offset": pos, "text": snippet})
            used += len(snippet)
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
                **_truncation_info(record),
                "omitted_matches": matched_count - len(matches),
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
            **_truncation_info(record),
            "next_offset": end if end < total else None,
            "has_more": end < total,
        },
    }


def _truncation_info(record: StoredToolResult) -> dict[str, Any]:
    if len(record.text) < record.original_chars:
        return {"stored_truncated": True, "original_chars": record.original_chars}
    return {}


def _intent_terms(user_intent: str) -> tuple[str, ...]:
    user_intent = user_intent[:MAX_TOOL_RESULT_PREVIEW_INTENT_CHARS].casefold()
    terms: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        term = term.strip()
        if len(term) > 1 and term not in seen:
            seen.add(term)
            terms.append(term)

    for match in re.finditer(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*", user_intent):
        add(match.group())
    for match in re.finditer(r"[\u3400-\u9fff]+", user_intent):
        run = match.group()
        if len(run) <= 16:
            add(run)
        for width in (2, 3):
            for index in range(max(0, len(run) - width + 1)):
                add(run[index : index + width])
    return tuple(terms[:128])


def _preview_fragments(text: str, terms: tuple[str, ...]) -> Iterator[tuple[int, str]]:
    start = 0
    for boundary in _PREVIEW_SPLIT_RE.finditer(text):
        end = boundary.start()
        raw_piece = text[start:end]
        leading = len(raw_piece) - len(raw_piece.lstrip())
        piece = raw_piece.strip()
        piece_start = start + leading
        start = boundary.end()
        if piece:
            yield from _preview_piece_fragments(piece, piece_start, terms)
    raw_piece = text[start:]
    leading = len(raw_piece) - len(raw_piece.lstrip())
    piece = raw_piece.strip()
    if piece:
        yield from _preview_piece_fragments(piece, start + leading, terms)


def _preview_piece_fragments(
    piece: str,
    start: int,
    terms: tuple[str, ...],
) -> Iterator[tuple[int, str]]:
    if len(piece) <= MAX_TOOL_RESULT_PREVIEW_CHARS:
        yield start, piece
        return

    lowered = piece.casefold()
    positions: set[int] = set()
    if terms:
        for term in terms:
            for position in (lowered.find(term), lowered.rfind(term)):
                if position >= 0:
                    positions.add(position)
    if not positions:
        limit = max(1, MAX_TOOL_RESULT_PREVIEW_CHARS - 80)
        end = min(len(piece), limit)
        for atom in _PREVIEW_ATOM_RE.finditer(piece):
            if atom.start() >= end:
                break
            if atom.start() < end < atom.end():
                end = atom.start()
                break
        prefix = piece[:end].rstrip()
        if end < len(piece) and len(prefix) < MAX_TOOL_RESULT_PREVIEW_CHARS:
            prefix += "…"
        if prefix:
            yield start, prefix
        return

    atoms = tuple(_PREVIEW_ATOM_RE.finditer(piece))
    for position in sorted(positions):
        left = max(0, position - 100)
        right = min(len(piece), position + 180)
        for atom in atoms:
            if atom.start() < left < atom.end():
                left = atom.start()
            if atom.start() < right < atom.end():
                right = atom.end()
        snippet = piece[left:right].strip()
        if len(snippet) <= MAX_TOOL_RESULT_PREVIEW_CHARS - 80:
            if left:
                snippet = "…" + snippet
            if right < len(piece):
                snippet += "…"
            yield start + left, snippet


def _tool_result_preview(result: Any, user_intent: str) -> str:
    intent = str(user_intent or "")
    if len(intent) > MAX_TOOL_RESULT_PREVIEW_INTENT_CHARS:
        head = MAX_TOOL_RESULT_PREVIEW_INTENT_CHARS // 2
        tail = MAX_TOOL_RESULT_PREVIEW_INTENT_CHARS - head - 1
        intent = f"{intent[:head]} {intent[-tail:]}" if tail else intent[:head]
    terms = _intent_terms(intent)
    relevant: list[tuple[int, int, str]] = []
    fallback_first: list[str] = []
    fallback_last: list[str] = []
    sequence = 0
    visited_nodes = 0
    inspected_chars = 0

    def add_candidate(path: str, text: str) -> None:
        nonlocal sequence
        for _offset, fragment in _preview_fragments(text, terms):
            label = path[-64:]
            rendered = f"{label}: {fragment}" if label else fragment
            if len(rendered) > MAX_TOOL_RESULT_PREVIEW_CHARS:
                continue
            sequence += 1
            folded = fragment.casefold()
            score = sum(term in folded for term in terms)
            if score:
                if any(candidate[2] == rendered for candidate in relevant):
                    continue
                candidate = (score, sequence, rendered)
                if len(relevant) < 64:
                    heapq.heappush(relevant, candidate)
                elif candidate[:2] > relevant[0][:2]:
                    heapq.heapreplace(relevant, candidate)
            else:
                if rendered not in fallback_first and len(fallback_first) < 4:
                    fallback_first.append(rendered)
                if rendered not in fallback_last:
                    fallback_last.append(rendered)
                if len(fallback_last) > 4:
                    fallback_last.pop(0)

    def walk(node: Any, path: str = "") -> None:
        nonlocal inspected_chars, visited_nodes
        if visited_nodes >= MAX_TOOL_RESULT_PREVIEW_NODES or inspected_chars >= MAX_TOOL_RESULT_PREVIEW_SOURCE_CHARS:
            return
        visited_nodes += 1
        if isinstance(node, dict):
            for key, value in node.items():
                if (
                    visited_nodes >= MAX_TOOL_RESULT_PREVIEW_NODES
                    or inspected_chars >= MAX_TOOL_RESULT_PREVIEW_SOURCE_CHARS
                ):
                    break
                child = f"{path}.{key}" if path else str(key)
                walk(value, child)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                if (
                    visited_nodes >= MAX_TOOL_RESULT_PREVIEW_NODES
                    or inspected_chars >= MAX_TOOL_RESULT_PREVIEW_SOURCE_CHARS
                ):
                    break
                walk(value, f"{path}[{index}]")
        elif isinstance(node, str):
            remaining = MAX_TOOL_RESULT_PREVIEW_SOURCE_CHARS - inspected_chars
            if len(node) <= remaining:
                add_candidate(path, node)
                inspected_chars += len(node)
            else:
                half = remaining // 2
                if half:
                    add_candidate(path, node[:half])
                    add_candidate(path, node[-(remaining - half) :])
                inspected_chars = MAX_TOOL_RESULT_PREVIEW_SOURCE_CHARS
        elif isinstance(node, (int, float)) and not isinstance(node, bool):
            value = str(node)
            remaining = MAX_TOOL_RESULT_PREVIEW_SOURCE_CHARS - inspected_chars
            add_candidate(path, value[:remaining])
            inspected_chars += min(len(value), remaining)

    walk(result)
    if relevant:
        ranked = sorted(relevant, reverse=True)
    else:
        ranked = [(0, index, text) for index, text in enumerate(dict.fromkeys(fallback_first + fallback_last))]
    chosen: list[tuple[int, str]] = []
    used = 0
    for _score, index, text in ranked:
        extra = len(text) + (2 if chosen else 0)
        if used + extra > MAX_TOOL_RESULT_PREVIEW_CHARS:
            continue
        chosen.append((index, text))
        used += extra
    chosen.sort()
    return "\n\n".join(text for _index, text in chosen) or "（未提取到完整片段；请通过 result_id 回查原文。）"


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
    *,
    user_intent: str = "",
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
    record = _store_serialized(scope, name, text, image_urls)
    ok = bool(result.get("ok", True)) if isinstance(result, dict) else True
    error = str(result.get("error") or "").strip() if isinstance(result, dict) else ""
    if len(text) > MAX_INLINE_RESULT_CHARS:
        preview = _tool_result_preview(result, user_intent)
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
    display.update(_truncation_info(record))
    if record.omitted_images:
        display["omitted_images"] = record.omitted_images
    if record.image_refs:
        display["image_refs"] = [{"image_id": ref["image_id"]} for ref in record.image_refs]
        display["image_hint"] = (
            f"结果包含图片引用；需要发送给用户时调用 {TOOLS_SEND_RESULT_IMAGE_NAME}，"
            "传入 result_id 和 image_id；无法投递时如实说明，不要用占位符冒充已发送。"
        )
    return display, record


def clear_tool_results_for_tests() -> None:
    global _result_sequence, _stored_result_bytes
    with _lock:
        _results.clear()
        _owner_results.clear()
        _result_sequence = count(1)
        _stored_result_bytes = 0
