from __future__ import annotations

import asyncio

from pallas.product.llm.tools.bootstrap import reset_llm_tools_bootstrap_for_tests
from pallas.product.llm.tools.declare import llm_command_tool_row
from pallas.product.llm.tools.discovery import register_discovery_tools, search_tools
from pallas.product.llm.tools.metadata import parse_llm_command_tool_decl
from pallas.product.llm.tools.plugin_bootstrap import build_command_tool_spec
from pallas.product.llm.tools.preview import preview_tool_intent
from pallas.product.llm.tools.registry import (
    LlmToolSpec,
    clear_tool_registry,
    list_registered_tools,
    register_tool,
)


def test_preview_tool_intent_structure_sing(monkeypatch) -> None:
    reset_llm_tools_bootstrap_for_tests()
    monkeypatch.setattr(
        "pallas.product.llm.tools.registry.get_llm_config",
        lambda: type(
            "Cfg",
            (),
            {
                "llm_tools_enabled": True,
                "llm_tools_selective": True,
                "llm_tools_blacklist": [],
                "llm_tools_desc_max_len": 200,
            },
        )(),
    )
    monkeypatch.setattr(
        "pallas.product.llm.tools.registry.get_arknights_kb_config",
        lambda: type("Kb", (), {"arknights_kb_enabled": True, "prts_corpus_enabled": True})(),
    )
    clear_tool_registry()
    register_tool(
        build_command_tool_spec(
            parse_llm_command_tool_decl(
                llm_command_tool_row(
                    name="sing.request_song",
                    command_id="sing.request_song",
                    description="点歌",
                    parameters={
                        "type": "object",
                        "properties": {"song": {"type": "string"}},
                        "required": ["song"],
                    },
                    command_template="牛牛点歌 {song}",
                    hints=["点歌"],
                )
            ),
            plugin_name="sing",
            plugin_title="唱歌",
        )
    )
    preview = preview_tool_intent("放首铁花飞")
    assert "sing" in preview["domains"]
    assert "sing" in preview["structure_domains"]
    assert "sing.request_song" in preview["schema_tools"]


def test_search_tools_all_scope_includes_visible() -> None:
    reset_llm_tools_bootstrap_for_tests()
    clear_tool_registry()
    register_tool(
        build_command_tool_spec(
            parse_llm_command_tool_decl(
                llm_command_tool_row(
                    name="draw.image",
                    command_id="draw.draw",
                    description="画画",
                    parameters={"type": "object", "properties": {}},
                    command_template="牛牛画画 测试",
                    hints=["画画", "来张图"],
                )
            ),
            plugin_name="draw",
            plugin_title="画画",
        )
    )
    deferred_only = search_tools("画画", visibility="deferred")
    assert deferred_only == []
    all_hits = search_tools("画画", visibility=None)
    assert all_hits
    assert all_hits[0]["name"] == "draw.image"


def test_search_tools_token_overlap_matches_cjk_description() -> None:
    reset_llm_tools_bootstrap_for_tests()
    clear_tool_registry()
    register_tool(
        LlmToolSpec(
            name="demo.operator",
            description="按干员中文名查询基础信息、档案摘录。",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=lambda args, ctx=None: {"ok": True},
        )
    )
    hits = search_tools("明日方舟 干员档案 设定资料", visibility=None)
    assert "demo.operator" in [item["name"] for item in hits]
    assert search_tools("群聊回复相关工具", visibility=None) == []


def test_tools_find_empty_result_does_not_encourage_retry() -> None:
    reset_llm_tools_bootstrap_for_tests()
    clear_tool_registry()
    register_discovery_tools()
    spec = next(item for item in list_registered_tools() if item.name == "tools.find")
    result = asyncio.run(spec.handler({"query": "不存在的工具"}, None))
    assert result["matches"] == []
    assert "不要反复" in result["hint"]
