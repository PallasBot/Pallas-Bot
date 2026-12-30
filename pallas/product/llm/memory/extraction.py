"""人物与作品知识提取共用的准入、调用和结果去重。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nonebot import logger

from pallas.product.llm.daily_budget import reserve_today, used_today
from pallas.product.llm.inference_params import task_token_budget
from pallas.product.llm.memory import auto_state
from pallas.product.llm.memory.rate_limit import memory_llm_sem
from pallas.product.llm.provider_client import LlmProviderError, complete_chat_message
from pallas.product.llm.provider_client.client import task_quota_paused
from pallas.product.llm.task_metrics import llm_task_metrics_snapshot, record_bot_llm_task

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pallas.product.llm.config import LlmConfig


def extraction_stats(task: str) -> dict[str, int | float]:
    row = llm_task_metrics_snapshot()["by_task"].get(task, {})
    results = {k: row.get(f"extract_{k}", 0) for k in ("success", "empty", "failed", "filtered")}
    total = sum(results.values())
    return {
        **results,
        "prefilter": row.get("extract_prefilter", 0),
        "duplicate": row.get("extract_duplicate", 0),
        "success_rate": results["success"] / total if total else 0.0,
        "empty_rate": results["empty"] / total if total else 0.0,
    }


def empty_result(raw: str) -> bool:
    try:
        parsed = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE))
    except ValueError:
        return False
    return parsed == [] or parsed == {"facts": []}


@dataclass(frozen=True)
class Extraction:
    task: str
    scope: tuple[int, ...]
    cooldown: int
    limit: int

    @property
    def key(self) -> str:
        return ":".join(map(str, self.scope))

    def ready(self) -> bool:
        if self.limit and used_today(self.task)["calls"] >= self.limit:
            return False
        return auto_state.extraction_ready(self.task, self.key, self.cooldown)

    async def run(
        self, cfg: LlmConfig, prompt: str, transcript: str, apply: Callable[[str], Awaitable[tuple[int, bool]]]
    ) -> int:
        if not transcript:
            record_bot_llm_task(self.task, "extract_prefilter")
            return 0
        signature = hashlib.sha256(transcript.encode()).hexdigest()
        async with memory_llm_sem():
            if task_quota_paused(self.task, cfg):
                return 0
            if not await asyncio.to_thread(
                auto_state.reserve_extraction, self.task, self.key, signature, self.cooldown, self.limit
            ):
                return 0
            outcome = "failed"
            try:
                raw = await self.request(cfg, prompt, transcript)
                if not raw:
                    return 0
                if empty_result(raw):
                    outcome = "empty"
                    return 0
                saved, extracted = await apply(raw)
                outcome = "success" if extracted else "filtered"
                return saved
            finally:
                record_bot_llm_task(self.task, f"extract_{outcome}")
                remember = signature if outcome in ("success", "empty") else None
                await asyncio.to_thread(auto_state.finish_extraction, self.task, self.key, remember)

    async def request(self, cfg: LlmConfig, prompt: str, transcript: str) -> str:
        budget = task_token_budget("memory_extract")

        async def generate(instruction: str, tokens: int) -> str:
            message = await complete_chat_message(
                [{"role": "system", "content": instruction}, {"role": "user", "content": transcript}],
                model="",
                options={"temperature": 0.3 if self.task == "memory_person_facts" else 0, "max_tokens": tokens},
                task=self.task,
                cfg=cfg,
                telemetry_context={"group_id": str(self.scope[1])},
            )
            return str(message.get("content") or "").strip()

        try:
            try:
                return await generate(prompt, budget)
            except LlmProviderError as exc:
                if (
                    exc.status == 429
                    or exc.failure_class != "incomplete_token_limit"
                    or task_quota_paused(self.task, cfg)
                ):
                    raise
                if not await asyncio.to_thread(reserve_today, self.task, limit=self.limit):
                    raise
                return await generate(prompt + "\n最多保留一条证据最充分的事实，保持原 JSON 格式。", budget * 2)
        except Exception as exc:
            logger.warning("Memory extraction [{}] failed in group [{}]: [{}]", self.task, self.scope[1], exc)
            return ""
