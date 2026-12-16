"""记忆图谱：从文本/Episode 用 LLM 抽取实体与边。"""

from __future__ import annotations

import asyncio
from typing import Any

from nonebot import logger

from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.inference_params import task_token_budget
from pallas.product.llm.memory.graph.entity_alias import normalize_entity_key
from pallas.product.llm.memory.graph.json_parse import parse_llm_json
from pallas.product.llm.memory.graph.scope import make_scope_key
from pallas.product.llm.memory.graph.store import (
    episode_ids_linked_to_edges,
    is_memory_graph_store_available,
    upsert_edge,
    upsert_entity,
)
from pallas.product.llm.memory.rate_limit import WriteCooldown
from pallas.product.persona.prompt_guard import sanitize_prompt_literal

_EXTRACT_SYSTEM = """你是群聊记忆抽取助手。从给定文本中提取稳定实体与关系，只输出 JSON，不要解释。

输出键名使用简写：
- entities: 实体数组，每项含 n(名称)、s(摘要≤50字)、t(标签数组，最多5个)、
  u(可选 user_id)、a(可选别名数组，最多5个)、c(置信度 0~1)
- edges: 关系数组，每项含 src(主语名)、tgt(宾语名)、f(事实描述)、
  r(关系类型短词，如 喜欢/住在/是/担任/参与，可选)、c(置信度 0~1)

规则：
1. 只依据原文明确、相对稳定的事实，禁止臆造；一次性闲聊、临时情绪、口头禅不要抽。
2. 人物、地点、话题、事件、概念均可作为实体；同一实体的简称、外文名放进 a。
3. 关系事实要简洁完整；同一主语和宾语的不同关系类型用 r 区分。
4. 不确定的内容降低 c，或直接不输出；没有值得抽取的内容输出 {"entities":[],"edges":[]}。
5. 输出示例：
{"entities":[{"n":"小明","s":"群成员","t":["人"],"u":123,"a":["Ming"],"c":0.9}],"edges":[{"src":"小明","tgt":"篮球","f":"喜欢打篮球","r":"喜欢","c":0.85}]}
"""

_BATCH_EXTRACT_SYSTEM = """你是群聊记忆抽取助手。给定 [count] 组独立文本，对每组输出一个抽取结果，
最终只输出一个严格 JSON 数组，数组长度等于 [count]，按 [0],[1],[2]… 下标顺序与输入一一对应。

每个元素与单组抽取格式相同：
- entities: 实体数组，每项含 n(名称)、s(摘要≤50字)、t(标签数组，最多5个)、
  u(可选 user_id)、a(可选别名数组，最多5个)、c(置信度 0~1)
- edges: 关系数组，每项含 src(主语名)、tgt(宾语名)、f(事实描述)、
  r(关系类型短词，如 喜欢/住在/是/担任/参与，可选)、c(置信度 0~1)

规则：
1. 只依据各自文本中的明确、相对稳定信息，禁止臆造；一次性闲聊、临时情绪不要抽。
2. 人物、地点、话题、事件、概念均可作为实体；同一实体的简称、外文名放进 a。
3. 关系事实要简洁完整；同一主语和宾语的不同关系类型用 r 区分。
4. 每组没有值得抽取的内容时输出空对象 {{"entities":[],"edges":[]}}，不要为对齐而臆造。

输出示例（2 组，下标 [0] 与 [1] 分别对应第 1、2 组）：
[{{"entities":[{{"n":"小明","s":"群成员","t":["人"],"u":123,"a":["Ming"],"c":0.9}}],"edges":[{{"src":"小明","tgt":"篮球","f":"喜欢打篮球","r":"喜欢","c":0.85}}]}},{{"entities":[],"edges":[]}}]
"""

_EXTRACT_USER = """scope={scope_key}
待抽取文本：
{text}
请输出 JSON。"""

_BATCH_EXTRACT_USER = """scope={scope_key}
待抽取文本（[下标] 与输入顺序对应）：
{items}
请按 [0],[1],[2]… 输出严格 JSON 数组。"""

_EXTRACT_EPISODE_TEXT_LIMIT = 800
_MIN_EXTRACTION_CONFIDENCE = 0.35
_BACKFILL_SCAN_PAGES = 5
# 写入后自动抽取属于后台富化而非热路径，冷却 5 分钟 + 每日预算闸控制调用量
_EXTRACT_COOLDOWN_SEC = 300

_extract_cooldown = WriteCooldown()
_last_extract_sig: dict[tuple[int, int], str] = {}
_extract_in_flight: set[tuple[int, int]] = set()


def clear_extract_state_for_tests() -> None:
    _extract_cooldown.clear()
    _last_extract_sig.clear()
    _extract_in_flight.clear()


def _extract_group_enabled(cfg: LlmConfig, group_id: int | None) -> bool:
    if not cfg.llm_memory_graph_extract_enabled or not cfg.llm_memory_graph_extract_on_write:
        return False
    allowlist = {int(item) for item in getattr(cfg, "llm_memory_graph_extract_on_write_group_ids", ()) or ()}
    if not allowlist:
        return True
    return int(group_id or 0) in allowlist


def _graph_extract_budget_ok() -> bool:
    limit = int(get_llm_config().llm_memory_graph_extract_daily_budget)
    if limit <= 0:
        return True
    from pallas.product.llm.daily_budget import used_today

    return used_today("memory_graph_extract", key="graph")["calls"] < limit


def _reserve_graph_extract_budget(count: int = 1) -> bool:
    limit = int(get_llm_config().llm_memory_graph_extract_daily_budget)
    if limit <= 0:
        return True
    from pallas.product.llm.daily_budget import reserve_today

    return reserve_today("memory_graph_extract", key="graph", count=count, limit=limit)


def _resolve_extract_task_and_model() -> tuple[str, str]:
    from pallas.product.llm.providers_store import resolve_endpoint_for_task

    cfg = get_llm_config()
    for task in ("memory_graph_extract", "llm_chat"):
        endpoint = resolve_endpoint_for_task(task)
        if endpoint is not None and endpoint.model:
            return task, endpoint.model
    return "llm_chat", str(cfg.llm_model or "").strip()


def _call_inputs_for_task() -> tuple[str, str, dict[str, Any]]:
    task, model = _resolve_extract_task_and_model()
    if not model:
        raise RuntimeError("no llm model for memory extract")
    return task, model, {"temperature": 0.2, "num_predict": task_token_budget("memory_graph_extract")}


async def _call_extract_llm(text: str, *, scope_key: str) -> str:
    from pallas.product.llm.provider_client import complete_chat_message

    task, model, options = _call_inputs_for_task()
    user = _EXTRACT_USER.format(scope_key=scope_key, text=text[:4000])
    message = await complete_chat_message(
        [
            {"role": "system", "content": _EXTRACT_SYSTEM},
            {"role": "user", "content": user},
        ],
        model=model,
        options=options,
        task=task,
    )
    return str(message.get("content") or "").strip()


async def _call_extract_batch(items: list[str], *, scope_key: str) -> str:
    from pallas.product.llm.provider_client import complete_chat_message

    task, model, options = _call_inputs_for_task()
    prompt_items = [f"[{index}] {text[:_EXTRACT_EPISODE_TEXT_LIMIT]}" for index, text in enumerate(items)]
    user = _BATCH_EXTRACT_USER.format(scope_key=scope_key, items="\n".join(prompt_items))
    message = await complete_chat_message(
        [
            {"role": "system", "content": _BATCH_EXTRACT_SYSTEM.replace("[count]", str(len(items)))},
            {"role": "user", "content": user},
        ],
        model=model,
        options={**options, "num_predict": task_token_budget("memory_graph_extract") * len(items)},
        task=task,
    )
    return str(message.get("content") or "").strip()


def _kind_from_tags(tags: list[str], user_id: int | None) -> str:
    lowered = {t.casefold() for t in tags}
    if user_id is not None or "speaker" in lowered or "人" in tags or "person" in lowered:
        return "person"
    if "地点" in tags or "place" in lowered or "location" in lowered:
        return "place"
    if "事件" in tags or "event" in lowered:
        return "event"
    return "concept"


def _parse_confidence(raw: Any) -> float:
    if raw is None:
        return 1.0
    try:
        return max(0.0, min(1.0, float(raw)))
    except (TypeError, ValueError):
        return 1.0


def _lookup_extracted_id(name: str, name_to_id: dict[str, int]) -> int:
    key = normalize_entity_key(name)
    return int(name_to_id.get(key) or 0)


async def _apply_extraction_payload(
    *,
    bot_id: int,
    group_id: int | None,
    payload: dict[str, Any],
    episode_id: str | None = None,
) -> tuple[int, int]:
    """把单组抽取结果（entities/edges）upsert 到图谱，返回 (entities_n, edges_n)。"""
    entities_raw = payload.get("entities") if isinstance(payload.get("entities"), list) else []
    edges_raw = payload.get("edges") if isinstance(payload.get("edges"), list) else []
    name_to_id: dict[str, int] = {}
    entities_n = 0
    edges_n = 0

    for item in entities_raw:
        if not isinstance(item, dict):
            continue
        confidence = _parse_confidence(item.get("c") if item.get("c") is not None else item.get("confidence"))
        if confidence < _MIN_EXTRACTION_CONFIDENCE:
            continue
        name = sanitize_prompt_literal(str(item.get("n") or item.get("name") or ""), max_len=64)
        if not name:
            continue
        summary = sanitize_prompt_literal(str(item.get("s") or item.get("summary") or ""), max_len=120) or ""
        tags_raw = item.get("t") if isinstance(item.get("t"), list) else item.get("tags")
        tags = [sanitize_prompt_literal(str(t), max_len=32) for t in (tags_raw or [])]
        tags = [t for t in tags if t][:5]
        aliases_raw = item.get("a") if isinstance(item.get("a"), list) else item.get("aliases")
        aliases: list[str] = []
        for raw_alias in aliases_raw or []:
            alias = sanitize_prompt_literal(str(raw_alias or ""), max_len=64)
            if alias and alias not in aliases and normalize_entity_key(alias) != normalize_entity_key(name):
                aliases.append(alias)
        user_id = None
        if item.get("u") is not None:
            try:
                user_id = int(item.get("u"))
            except (TypeError, ValueError):
                user_id = None
        ent = await upsert_entity(
            bot_id=bot_id,
            group_id=group_id,
            name=name,
            summary=summary,
            tags=tags,
            aliases=aliases,
            kind=_kind_from_tags(tags, user_id),
            user_id=user_id,
            source="extract",
        )
        if ent:
            entities_n += 1
            entity_id = int(ent["entity_id"])
            for key in (name, *(ent.get("aliases") or []), *aliases):
                norm = normalize_entity_key(str(key or ""))
                if norm:
                    name_to_id[norm] = entity_id

    episode_ids = [str(episode_id)] if episode_id else None
    for item in edges_raw:
        if not isinstance(item, dict):
            continue
        confidence = _parse_confidence(item.get("c") if item.get("c") is not None else item.get("confidence"))
        if confidence < _MIN_EXTRACTION_CONFIDENCE:
            continue
        src = sanitize_prompt_literal(str(item.get("src") or ""), max_len=64)
        tgt = sanitize_prompt_literal(str(item.get("tgt") or ""), max_len=64)
        fact = sanitize_prompt_literal(str(item.get("f") or item.get("fact") or ""), max_len=500)
        if not src or not tgt or not fact:
            continue
        relation_type_raw = sanitize_prompt_literal(
            str(item.get("r") or item.get("relation") or item.get("relation_type") or ""), max_len=32
        )
        src_id = _lookup_extracted_id(src, name_to_id)
        tgt_id = _lookup_extracted_id(tgt, name_to_id)
        if not src_id:
            ent = await upsert_entity(
                bot_id=bot_id,
                group_id=group_id,
                name=src,
                aliases=[src],
                source="extract",
            )
            src_id = int(ent["entity_id"]) if ent else 0
            if src_id:
                name_to_id[normalize_entity_key(src)] = src_id
                entities_n += 1
        if not tgt_id:
            ent = await upsert_entity(
                bot_id=bot_id,
                group_id=group_id,
                name=tgt,
                aliases=[tgt],
                source="extract",
            )
            tgt_id = int(ent["entity_id"]) if ent else 0
            if tgt_id:
                name_to_id[normalize_entity_key(tgt)] = tgt_id
                entities_n += 1
        if src_id <= 0 or tgt_id <= 0:
            continue
        edge = await upsert_edge(
            bot_id=bot_id,
            group_id=group_id,
            fact=fact,
            source_entity_id=src_id,
            target_entity_id=tgt_id,
            relation_type=relation_type_raw or "related_to",
            weight=confidence,
            episode_ids=episode_ids,
            source="extract",
            replace_conflicting=bool(relation_type_raw),
        )
        if edge:
            edges_n += 1

    return entities_n, edges_n


async def extract_from_text(
    *,
    bot_id: int,
    group_id: int | None,
    text: str,
    episode_id: str | None = None,
) -> dict[str, Any]:
    """对单段文本做 LLM 抽取并 upsert 实体/边。"""
    raw_text = str(text or "").strip()
    if not raw_text:
        return {"entities_upserted": 0, "edges_upserted": 0, "error": "empty text"}
    if not _reserve_graph_extract_budget():
        return {"entities_upserted": 0, "edges_upserted": 0, "error": "daily budget exhausted"}
    if not is_memory_graph_store_available():
        return {"entities_upserted": 0, "edges_upserted": 0, "error": "store unavailable"}

    scope_key = make_scope_key(bot_id=bot_id, group_id=group_id)
    try:
        raw = await _call_extract_llm(raw_text, scope_key=scope_key)
        payload = parse_llm_json(raw)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Memory graph LLM extraction failed for scope [{}]: [{}]", scope_key, exc)
        return {"entities_upserted": 0, "edges_upserted": 0, "error": str(exc)}

    if not isinstance(payload, dict):
        return {"entities_upserted": 0, "edges_upserted": 0, "raw": raw, "error": "json not object"}

    entities_n, edges_n = await _apply_extraction_payload(
        bot_id=bot_id,
        group_id=group_id,
        payload=payload,
        episode_id=episode_id,
    )
    return {"entities_upserted": entities_n, "edges_upserted": edges_n, "raw": raw}


def _extract_item_reliable(payload: Any) -> bool:
    """判断某个批量抽取项是否有效（含实体或关系，或明确空结果）。"""
    if not isinstance(payload, dict):
        return False
    entities = payload.get("entities")
    edges = payload.get("edges")
    return isinstance(entities, list) and isinstance(edges, list)


def _batch_extract_reliable(parsed: list[Any], expected: int) -> bool:
    """整批是否可靠：数量对齐且有效项过半，否则按序应用可能错位。"""
    if len(parsed) != expected or not parsed:
        return False
    ok = sum(1 for item in parsed if _extract_item_reliable(item))
    return ok >= max(1, (expected + 1) // 2)


async def extract_from_episodes(
    *,
    bot_id: int,
    group_id: int | None,
    limit: int = 20,
    offset: int = 0,
    skip_linked: bool = True,
) -> dict[str, Any]:
    """批量对历史 episodes 做抽取；默认跳过已有图谱边的记忆以支持分页回填。"""
    import time

    from pallas.product.llm.memory.graph.service import list_episodes

    if not is_memory_graph_store_available():
        return {
            "episodes": 0,
            "scanned": 0,
            "linked_skipped": 0,
            "entities_upserted": 0,
            "edges_upserted": 0,
            "error": "store unavailable",
        }

    max_n = max(1, min(int(limit), 50))
    start = max(0, int(offset))
    page_size = max(20, max_n)
    targets: list[tuple[int | None, str, str | None]] = []
    scanned = 0
    linked_skipped = 0
    cursor = start
    now = int(time.time())
    for _page in range(_BACKFILL_SCAN_PAGES):
        episodes = await list_episodes(bot_id=bot_id, group_id=group_id, limit=page_size, offset=cursor)
        if not episodes:
            break
        scanned += len(episodes)
        candidates: list[tuple[int | None, str, str | None]] = []
        for ep in episodes:
            expires_at = int(ep.get("expires_at") or 0)
            if expires_at > 0 and expires_at <= now:
                continue
            content = str(ep.get("content") or "").strip()
            if not content:
                continue
            ep_group_id = int(ep.get("group_id") or group_id or 0) or group_id
            candidates.append((ep_group_id, content, str(ep.get("id") or "") or None))
        linked = (
            await episode_ids_linked_to_edges(
                bot_id=bot_id,
                group_id=group_id,
                episode_ids=[item[2] for item in candidates if item[2]],
            )
            if skip_linked and candidates
            else set()
        )
        for candidate in candidates:
            episode_id = candidate[2]
            if skip_linked and episode_id and episode_id in linked:
                linked_skipped += 1
                continue
            targets.append(candidate)
            if len(targets) >= max_n:
                break
        if len(targets) >= max_n or len(episodes) < page_size:
            break
        cursor += len(episodes)

    total_entities = 0
    total_edges = 0
    errors: list[str] = []
    if targets:
        scope_key = make_scope_key(bot_id=bot_id, group_id=group_id)
        if not _reserve_graph_extract_budget(len(targets)):
            return {
                "episodes": len(targets),
                "scanned": scanned,
                "linked_skipped": linked_skipped,
                "entities_upserted": 0,
                "edges_upserted": 0,
                "error": "daily budget exhausted",
            }
        try:
            raw = await _call_extract_batch([t[1] for t in targets], scope_key=scope_key)
            parsed = parse_llm_json(raw)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Memory graph batch extraction failed for scope [{}]: [{}]", scope_key, exc)
            errors.append(str(exc))
            parsed = []

        if isinstance(parsed, list) and _batch_extract_reliable(parsed, len(targets)):
            for (ep_group_id, _content, episode_id), payload in zip(targets, parsed, strict=True):
                entities_n, edges_n = await _apply_extraction_payload(
                    bot_id=bot_id,
                    group_id=ep_group_id,
                    payload=payload,
                    episode_id=episode_id,
                )
                total_entities += entities_n
                total_edges += edges_n
        else:
            errors.append("batch result unreliable")

    out: dict[str, Any] = {
        "episodes": len(targets),
        "scanned": scanned,
        "linked_skipped": linked_skipped,
        "entities_upserted": total_entities,
        "edges_upserted": total_edges,
    }
    if errors:
        out["error"] = "; ".join(errors[:5])
    return out


async def maybe_extract_after_episode_write(
    *,
    bot_id: int,
    group_id: int | None,
    text: str,
    episode_id: str | None = None,
    cfg: LlmConfig | None = None,
) -> None:
    """写入 episode 后按配置可选触发抽取；带同文本去重与冷却抑制，失败仅 warning。"""
    try:
        active_cfg = cfg or get_llm_config()
        if not _extract_group_enabled(active_cfg, group_id):
            return
        raw_text = str(text or "").strip()
        if not raw_text:
            return
        key = (int(bot_id), int(group_id or 0))
        if _last_extract_sig.get(key) == raw_text:
            return
        if not _graph_extract_budget_ok():
            return
        if not _extract_cooldown.ok(key, _EXTRACT_COOLDOWN_SEC):
            return
        result = await extract_from_text(
            bot_id=bot_id,
            group_id=group_id,
            text=raw_text,
            episode_id=episode_id,
        )
        if result.get("error"):
            logger.warning(
                "Memory graph extraction on write failed for bot [{}] and group [{}]: [{}]",
                bot_id,
                group_id,
                result.get("error"),
            )
            return
        _last_extract_sig[key] = raw_text
        _extract_cooldown.mark(key)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Memory graph extraction on write failed for bot [{}] and group [{}]: [{}]", bot_id, group_id, exc
        )


def schedule_extract_after_episode_write(
    *,
    bot_id: int,
    group_id: int | None,
    text: str,
    episode_id: str | None = None,
    cfg: LlmConfig | None = None,
) -> bool:
    """后台调度写入后图谱抽取，不阻塞记忆写入/回复链路；按群灰度与冷却控制。"""
    try:
        active_cfg = cfg or get_llm_config()
        if not _extract_group_enabled(active_cfg, group_id):
            return False
        raw_text = str(text or "").strip()
        if not raw_text:
            return False
        key = (int(bot_id), int(group_id or 0))
        if _last_extract_sig.get(key) == raw_text:
            return False
        if not _graph_extract_budget_ok():
            return False
        if not _extract_cooldown.ok(key, _EXTRACT_COOLDOWN_SEC):
            return False
        if key in _extract_in_flight:
            return False
        _extract_in_flight.add(key)

        async def _run() -> None:
            try:
                await maybe_extract_after_episode_write(
                    bot_id=bot_id,
                    group_id=group_id,
                    text=raw_text,
                    episode_id=episode_id,
                    cfg=active_cfg,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Memory graph extraction on write failed for bot [{}] and group [{}]: [{}]",
                    bot_id,
                    group_id,
                    exc,
                )
            finally:
                _extract_in_flight.discard(key)

        try:
            asyncio.get_running_loop().create_task(_run(), name=f"memory_graph_extract:{key[0]}:{key[1]}")
        except RuntimeError:
            _extract_in_flight.discard(key)
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Memory graph extraction scheduling failed for bot [{}] and group [{}]: [{}]", bot_id, group_id, exc
        )
        return False
