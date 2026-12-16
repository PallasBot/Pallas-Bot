from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.config import LlmConfig
from pallas.product.llm.memory.inject import (
    enrich_system_with_memory_context,
    is_group_shared_experience,
    memory_source_section,
)
from pallas.product.llm.memory.retrieve import filter_memory_candidates_for_scope
from pallas.product.llm.memory.scope import readable_memory_group_ids, shared_memory_group_ids
from pallas.product.sharing_groups import clear_sharing_groups_cache, create_sharing_group


@pytest.fixture(autouse=True)
def _sharing_groups_tmp_store(monkeypatch, tmp_path):
    monkeypatch.setenv("PALLAS_SHARING_GROUPS_PATH", str(tmp_path / "sharing_groups.json"))
    clear_sharing_groups_cache()
    yield
    clear_sharing_groups_cache()


def test_memory_sharing_group_scope_is_direct_and_capability_gated() -> None:
    create_sharing_group(name="AB", member_group_ids=[100, 200], capabilities={"memory": True})
    create_sharing_group(name="BC", member_group_ids=[200, 300], capabilities={"memory": True})
    create_sharing_group(name="CorpusOnly", member_group_ids=[100, 500], capabilities={"corpus": True})
    create_sharing_group(name="Disabled", member_group_ids=[100, 400], capabilities={"memory": True}, enabled=False)

    assert readable_memory_group_ids(100) == (0, 100, 200)
    assert shared_memory_group_ids(100) == (200,)
    assert readable_memory_group_ids(200) == (0, 100, 200, 300)
    assert readable_memory_group_ids(None) == (0,)
    assert shared_memory_group_ids(999) == ()


def test_memory_scope_filter_allows_group_visible_shared_members_only() -> None:
    candidates = [
        {"id": 1, "bot_id": 7, "group_id": 100, "visibility": "group", "expires_at": 0},
        {"id": 2, "bot_id": 7, "group_id": 100, "visibility": "private", "expires_at": 0},
        {"id": 3, "bot_id": 7, "group_id": 200, "visibility": "group", "expires_at": 0},
        {"id": 4, "bot_id": 7, "group_id": 200, "visibility": "private", "expires_at": 0},
        {"id": 5, "bot_id": 7, "group_id": 300, "visibility": "group", "expires_at": 0},
        {"id": 6, "bot_id": 7, "group_id": 0, "visibility": "bot_global", "expires_at": 0},
    ]

    filtered = filter_memory_candidates_for_scope(
        candidates,
        bot_id=7,
        group_id=100,
        now=100,
        shared_group_ids=(200,),
    )

    assert [item["id"] for item in filtered] == [1, 2, 3, 6]


@pytest.mark.asyncio
async def test_group_experience_defer_accepts_shared_group_and_legacy_private(monkeypatch) -> None:
    create_sharing_group(name="AB", member_group_ids=[100, 200], capabilities={"memory": True})
    cfg = LlmConfig(llm_chat_enabled=True, llm_memory_rag_enabled=True, llm_memory_rag_min_score=0)
    global_event = {
        "bot_id": 1,
        "group_id": 0,
        "visibility": "bot_global",
        "source": "auto_episode",
        "content": "Bot 全局范围的旧事件",
        "score": 80,
    }
    monkeypatch.setattr("pallas.product.llm.memory.inject.can_read_persistent_memory", lambda _cfg=None: True)
    monkeypatch.setattr(
        "pallas.product.llm.memory.inject.retrieve_memory_hits",
        AsyncMock(
            return_value=[
                {
                    "bot_id": 1,
                    "group_id": 100,
                    "visibility": "private",
                    "source": "auto_episode",
                    "content": "旧版私域群事件",
                    "score": 80,
                },
                {
                    "bot_id": 1,
                    "group_id": 200,
                    "visibility": "group",
                    "source": "auto_episode",
                    "content": "相通组事件",
                    "score": 80,
                },
                {
                    "bot_id": 1,
                    "group_id": 300,
                    "visibility": "group",
                    "source": "auto_episode",
                    "content": "非相通组事件",
                    "score": 80,
                },
                global_event,
                {"source": "teach", "content": "明确教过的规则", "score": 80, "bot_id": 1, "group_id": 100},
            ]
        ),
    )

    result = await enrich_system_with_memory_context(
        "",
        bot_id=1,
        group_id=100,
        query_text="还记得那件事吗",
        cfg=cfg,
        defer_shared_experiences=True,
        include_global_experiences=True,
    )

    assert [item["content"] for item in result.shared_experiences] == ["旧版私域群事件", "相通组事件"]
    assert [item["content"] for item in result.other_scope_experiences] == ["Bot 全局范围的旧事件"]
    assert "明确教过的规则" in result.system_prompt
    assert "旧版私域群事件" not in result.system_prompt
    assert "非相通组事件" not in result.system_prompt


def test_legacy_source_aliases_map_to_current_sections() -> None:
    assert memory_source_section("auto_ip_knowledg") == "【相关 IP 知识】"
    assert memory_source_section("auto_ip_knowledge") == "【相关 IP 知识】"
    assert memory_source_section("auto_episode_sum") == "【已确认群事件】"
    assert memory_source_section("auto_episode_summary") == "【已确认群事件】"
    assert memory_source_section("teach") == "【用户明确教导】"
    assert memory_source_section("memory_graph") == "【相关记忆图谱】"


def test_is_group_shared_experience_checks_bot_and_shared_scope() -> None:
    create_sharing_group(name="AB", member_group_ids=[100, 200], capabilities={"memory": True})
    item = {"bot_id": 1, "group_id": 200, "visibility": "group", "source": "auto_episode"}
    assert is_group_shared_experience(item, bot_id=1, group_id=100) is True
    assert is_group_shared_experience(item, bot_id=2, group_id=100) is False
    legacy_private = {"bot_id": 1, "group_id": 100, "visibility": "private", "source": "auto_episode"}
    assert is_group_shared_experience(legacy_private, bot_id=1, group_id=100) is True
