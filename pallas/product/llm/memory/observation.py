"""Group-scoped evidence for automatic memory candidates."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from contextlib import contextmanager
from typing import Any

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.product.jargon import contains_jargon
from pallas.product.llm.memory.ops import _data_dir
from pallas.product.llm.secret_guard import redact_secrets

Scope = tuple[int, int]
Row = dict[str, Any]
NOISE = re.compile(r"https?://|!\[|\[CQ:|UP主[:：]|播放[:：]|^\s*[\[{].*\"(?:app|meta)\"", re.IGNORECASE)


def key(text: str) -> str:
    text = text.partition("（关键词：")[0].replace("使用", "用")
    text = re.sub(r"^(喜爱|喜欢玩|爱玩)(?=游戏《)", "喜欢", text)
    text = text.replace("讨厌", "不喜欢").replace("不再喜欢", "不喜欢")
    return re.sub(r"[\s。‘’“”'\"]", "", text.casefold())


def clean(turns):
    seen = set()
    result = []
    for turn in turns:
        if turn.role != "user" or not turn.user_id or NOISE.search(turn.content):
            continue
        label = key(turn.content)
        if label and label not in seen:
            seen.add(label)
            result.append(turn)
    return result


def numbered(turns):
    speakers = {}
    lines = []
    for i, turn in enumerate(turns, 1):
        speaker = speakers.setdefault(turn.user_id, len(speakers) + 1)
        lines.append(f"[{i}] 群友{speaker}：{json.dumps(turn.content.strip()[:240], ensure_ascii=False)}")
    return "\n".join(lines)


def citations(turns, indices) -> list[Row]:
    if not isinstance(indices, list) or any(type(i) is not int or not 1 <= i <= len(turns) for i in indices):
        return []
    selected = [turns[i - 1] for i in dict.fromkeys(indices)]
    return [{"user": t.user_id, "text": t.content.strip()[:240], "time": int(t.created_at)} for t in selected]


def maintain(rows: list[Row], now: int) -> bool:
    changed = False
    for row in rows:
        age = now - row["updated"]
        if row["status"] == "publishing" and age > 900:
            row.update(status=row["previous"], version=row["version"] + 1)
            changed = True
        if age > 30 * 86400 and row["status"] != "forgotten":
            row.update(status="forgotten", content="", evidence=[], version=row["version"] + 1)
            changed = True
    return changed


@contextmanager
def ledger(scope: Scope, *, write: bool = True):
    bot, group = scope
    path = _data_dir() / "observations" / str(bot) / f"{group}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with interprocess_file_lock(path.with_suffix(".lock")):
        rows = json.loads(path.read_text("utf-8")) if path.exists() else []
        changed = maintain(rows, int(time.time()))
        yield rows
        if write or changed:
            atomic_write_text(path, json.dumps(rows, ensure_ascii=False))


def records(scope: Scope) -> list[Row]:
    with ledger(scope, write=False) as rows:
        return [r for r in reversed(rows) if r["status"] != "forgotten"]


def classify(group: int, user: int, content: str, *, event: bool = False) -> str:
    if re.search("黑话|在本群指|群内叫作|群里叫|是指|代称", content):
        return "jargon"
    if re.search("玩梗|戏称|外号|绰号|调侃|二创", content):
        return "joke"
    if (
        not event or re.search("叫作|叫做|意思|指的是|称呼|简称|俗称|别称|外号|也叫|绰号", content)
    ) and contains_jargon(group, content):
        return "jargon"
    if re.search("据说|可能|猜测", content) or (not user and re.search("群友|群内|群聊", content)):
        return "group"
    return "person" if user else "ip"


def digest(text: str) -> str:
    return hashlib.sha256(key(text).encode()).hexdigest()


def redact(scope: Scope, user: int, content: str = "") -> None:
    if not content and not (_data_dir() / "observations" / str(scope[0]) / f"{scope[1]}.json").exists():
        return
    with ledger(scope) as rows:
        matched = False
        for row in rows:
            if row["user"] == user and (not content or digest(content) in row["keys"]):
                matched = True
                row.update(status="forgotten", content="", evidence=[], version=row["version"] + 1)
        if content and not matched:
            rows.append({
                "id": uuid.uuid4().hex,
                "user": user,
                "keys": [digest(content)],
                "content": "",
                "status": "forgotten",
                "updated": int(time.time()),
                "version": 1,
            })


def clear_group_observations(bot: int, group: int | None):
    root = _data_dir() / "observations" / str(bot)
    groups = [group] if group is not None else [int(p.stem) for p in root.glob("*.json") if p.stem.isdecimal()]
    for gid in groups:
        redact((bot, gid), 0)


def opposite_key(content: str) -> str:
    label = key(content)
    return label.replace("不喜欢", "喜欢", 1) if "不喜欢" in label else label.replace("喜欢", "不喜欢", 1)


def observe(scope: Scope, user: int, content: str, evidence: list[Row], *, existing=()) -> Row | None:
    if not evidence or not key(content) or NOISE.search(content):
        return None
    if redact_secrets("\n".join([content, *(e["text"] for e in evidence)]))[1]:
        return None
    kind = classify(scope[1], user, content)
    if kind in ("jargon", "joke"):
        return None
    now = int(time.time())
    fingerprint = digest(content)
    with ledger(scope) as rows:
        related = [r for r in rows if r["user"] == user]
        row = next((r for r in related if fingerprint in r["keys"]), None)
        if row and row["status"] not in ("pending", "conflict"):
            return None
        if not row:
            opposite = opposite_key(content)
            conflict = next((r for r in related if key(r["content"]) == opposite), None)
            if conflict and conflict["status"] == "pending":
                conflict.update(status="conflict", version=conflict["version"] + 1)
            row = {
                "id": uuid.uuid4().hex,
                "keys": [fingerprint],
                "kind": kind,
                "user": user,
                "content": content,
                "created": now,
                "evidence": [],
                "status": "conflict" if conflict or opposite in {key(s) for s in existing} else "pending",
                "conflict": conflict["id"] if conflict else "",
                "version": 0,
            }
            rows.append(row)
            if conflict and conflict["status"] == "conflict":
                conflict["conflict"] = row["id"]
        seen = {key(e["text"]) for e in row["evidence"]}
        for item in evidence:
            label = key(item["text"])
            if label not in seen and len(row["evidence"]) < 12:
                row["evidence"].append(item)
                seen.add(label)
        row.update(
            updated=now, count=len(seen), confidence=min(0.85, 0.35 + 0.15 * len(seen)), version=row["version"] + 1
        )
        return row


def change(scope: Scope, request: Row) -> Row:
    with ledger(scope) as rows:
        item = next((r for r in rows if r["id"] == request["id"]), None)
        if not item or item["version"] != request["version"] or item["status"] not in ("pending", "conflict"):
            raise ValueError("记录已变更，请刷新")
        action = request["action"]
        if action == "forget":
            item.update(status="forgotten", evidence=[], content="")
        elif action == "merge":
            target = next((r for r in rows if r["id"] == request["target"]), None)
            if (
                not target
                or target is item
                or target["user"] != item["user"]
                or target["kind"] != item["kind"]
                or target["status"] != "pending"
            ):
                raise ValueError("请选择同类、同一对象的待确认记录")
            target["keys"].extend(item["keys"])
            evidence = {key(e["text"]): e for e in target["evidence"] + item["evidence"]}
            target["evidence"] = list(evidence.values())[:12]
            target.update(
                count=len(target["evidence"]),
                version=target["version"] + 1,
                updated=int(time.time()),
                confidence=min(0.85, 0.35 + 0.15 * len(target["evidence"])),
            )
            rows.remove(item)
        else:
            content = request.get("content", "").strip() or item["content"]
            if redact_secrets(content)[1]:
                raise ValueError("内容包含敏感信息")
            if item["kind"] not in ("person", "ip") or classify(scope[1], item["user"], content) != item["kind"]:
                raise ValueError("群内说法不能确认成作品知识")
            if item["user"] and len(content) > 240:
                raise ValueError("人物偏好最多 240 字")
            if any(r is not item and r["user"] == item["user"] and digest(content) in r["keys"] for r in rows):
                raise ValueError("更正内容与已有记录重复")
            item.update(status="publishing", previous=item["status"])
        item.update(version=item["version"] + 1, updated=int(time.time()))
        return item


def finish(scope: Scope, item: Row, content: str, success: bool):
    with ledger(scope) as rows:
        row = next(r for r in rows if r["id"] == item["id"])
        if row["version"] != item["version"]:
            return
        row["status"] = "accepted" if success else row["previous"]
        if success:
            row["content"] = content
            row["keys"].append(digest(content))
        row["version"] += 1


async def review(scope: Scope, request: Row):
    from pallas.product.llm.memory.person_facts import save_person_fact_unless_corrected
    from pallas.product.llm.memory.store import save_memory_entry

    item = await asyncio.to_thread(change, scope, request)
    from pallas.product.llm.memory.timeline import record_memory_event

    action = str(request.get("action") or "")
    if item["status"] != "publishing":
        event_action = {"forget": "forgotten", "merge": "merged"}.get(action)
        if event_action:
            record_memory_event(
                bot_id=scope[0],
                group_id=scope[1],
                category="observation",
                action=event_action,
                title=str(item.get("content") or "")[:160],
                summary=f"{item.get('kind', '')} · 用户 {item.get('user', 0)} · 证据 {item.get('count', 0)} 条",
                metadata={"observation_id": item.get("id"), "target": request.get("target") or ""},
            )
        return
    content = request.get("content", "").strip() or item["content"]
    ok = False
    try:
        if item["user"]:
            from pallas.product.llm.memory.person_facts import list_person_facts

            active = await asyncio.to_thread(
                list_person_facts, bot_id=scope[0], group_id=scope[1], user_id=item["user"], limit=500
            )
            if any(key(f.content) == opposite_key(content) and key(f.content) != key(content) for f in active):
                raise ValueError("请先更正人物档案中相反的偏好")
            result = await asyncio.to_thread(
                save_person_fact_unless_corrected,
                bot_id=scope[0],
                group_id=scope[1],
                user_id=item["user"],
                content=content,
                source="conversation",
                confidence=item["confidence"],
                scope="group",
            )
            ok = result is not None
        else:
            ok = await save_memory_entry(*scope, content, source="auto_ip_knowledge", confidence=item["confidence"])
        if not ok:
            raise ValueError("写入失败或内容已被纠正")
    finally:
        await asyncio.to_thread(finish, scope, item, content, ok)
        record_memory_event(
            bot_id=scope[0],
            group_id=scope[1],
            category="observation",
            action="accepted" if ok else "write_failed",
            title=content[:160],
            summary=f"用户 {item.get('user', 0)} · 证据 {item.get('count', 0)} 条",
            metadata={"observation_id": item.get("id"), "kind": item.get("kind")},
        )
