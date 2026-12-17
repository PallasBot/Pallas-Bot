from __future__ import annotations

from collections import Counter

from pallas.product.llm.webui_config import LlmWebuiConfig
from pallas.product.llm.webui_ui import (
    FIELD_DEPENDENCIES,
    INTERNAL_FIELD_NAMES,
    MEDIA_FIELD_NAMES,
    PANELS,
    PRESETS,
    STRATEGY_GROUPS,
    TOOLS_PANEL_FIELD_NAMES,
    field_surface_map,
    llm_ui_payload,
)


def test_llm_ui_surfaces_cover_every_field_exactly_once() -> None:
    fields = set(LlmWebuiConfig.model_fields)
    surfaces = field_surface_map()
    assert set(surfaces) == fields

    counts: Counter[str] = Counter()
    for group in STRATEGY_GROUPS:
        counts.update(group["field_names"])
    for panel in PANELS:
        if panel["master_field"]:
            counts[panel["master_field"]] += 1
        counts.update(panel["field_names"])
    counts.update(MEDIA_FIELD_NAMES)
    counts.update(TOOLS_PANEL_FIELD_NAMES)
    counts.update(INTERNAL_FIELD_NAMES)
    duplicates = {name: count for name, count in counts.items() if count > 1}
    assert not duplicates
    assert set(counts) == fields


def test_llm_ui_payload_marks_hidden_and_dependencies() -> None:
    payload = llm_ui_payload()
    fields = set(LlmWebuiConfig.model_fields)
    hidden = set(payload["hidden_fields"])
    strategy = {name for group in payload["strategy_groups"] for name in group["field_names"]}
    assert hidden.isdisjoint(strategy)
    assert hidden | strategy == fields

    for dep in FIELD_DEPENDENCIES:
        assert dep["field"] in fields
        assert dep["effect"] in {"disable", "hide"}
        for key, expected in dep["depends_on"].items():
            assert key in fields
            assert expected in {"true", "false"}


def test_llm_ui_presets_reference_known_fields() -> None:
    fields = set(LlmWebuiConfig.model_fields)
    assert PRESETS
    for preset in PRESETS:
        assert preset["label"]
        assert preset["values"]
        for key, value in preset["values"].items():
            assert key in fields
            assert isinstance(value, str)
