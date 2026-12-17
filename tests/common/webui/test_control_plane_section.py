from __future__ import annotations

import json

import pytest

from pallas.console.webui.control_plane_section import (
    CONTROL_PLANE_SECTION_ID,
    apply_control_plane_patch,
    control_plane_payload,
)


def test_control_plane_payload_exposes_low_risk_fields(monkeypatch):
    def repo_env_value(key: str) -> str | None:
        return "redis://local-only" if key == "REDIS_URL" else None

    monkeypatch.setattr(
        "pallas.product.control_plane.webui_config.repair_misplaced_federate_redis_env",
        lambda: False,
    )
    monkeypatch.setattr("pallas.product.control_plane.webui_config.repo_env_raw_value", repo_env_value)
    monkeypatch.setattr("pallas.console.webui.control_plane_section.repo_env_raw_value", repo_env_value)
    data = control_plane_payload()
    assert data["plugin"] == CONTROL_PLANE_SECTION_ID
    names = {f["name"] for f in data["fields"]}
    assert "claim_ttl_sec" in names
    assert "ingress_bypass_unified" in names
    assert "prefer_local_owner" in names
    assert "deployment_name" in names
    claim = next(f for f in data["fields"] if f["name"] == "claim_ttl_sec")
    assert claim["kind"] == "number"
    bypass = next(f for f in data["fields"] if f["name"] == "ingress_bypass_unified")
    assert bypass["kind"] == "bool"
    prefer = next(f for f in data["fields"] if f["name"] == "prefer_local_owner")
    assert prefer["kind"] == "bool"
    coord_redis = next(f for f in data["fields"] if f["name"] == "coord_redis_url")
    assert "REDIS_URL 不会自动用于多机协同" in coord_redis["description"]
    assert "中心自动下发" in coord_redis["description"]
    pool_group = next(g for g in data["field_groups"] if g["id"] == "pool")
    redis_group = next(g for g in data["field_groups"] if g["id"] == "redis")
    assert "ingress_bypass_unified" in pool_group["field_names"]
    assert "prefer_local_owner" in pool_group["field_names"]
    assert "deployment_name" in pool_group["field_names"]
    assert "claim_ttl_sec" in redis_group["field_names"]
    assert redis_group.get("advanced") is True


def test_apply_control_plane_patch_writes_low_risk_fields(monkeypatch, tmp_path):
    from pallas.core.foundation.config import repo_settings as rs

    webui = tmp_path / "data" / "pallas_config" / "webui.json"
    webui.parent.mkdir(parents=True, exist_ok=True)
    webui.write_text(json.dumps({"env": {}}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr("pallas.product.control_plane.webui_config.repo_env_raw_value", lambda _key: None)
    monkeypatch.setattr("pallas.console.webui.control_plane_section.repo_env_raw_value", lambda _key: None)

    async def refresh(**_kwargs):
        return None

    monkeypatch.setattr(
        "pallas.product.control_plane.bootstrap_client.refresh_control_plane_bootstrap",
        refresh,
    )
    out = apply_control_plane_patch({
        "claim_ttl_sec": 7200,
        "ingress_bypass_unified": True,
        "prefer_local_owner": True,
        "deployment_name": "部署 A",
    })
    assert out["fields"]
    assert out["application"]["saved"] is True
    assert out["application"]["runtime_status"] == "unknown"
    raw = webui.read_text(encoding="utf-8")
    assert "PALLAS_FEDERATE_CLAIM_TTL_SEC" in raw
    assert "PALLAS_FEDERATE_INGRESS_BYPASS_UNIFIED" in raw
    assert "PALLAS_FEDERATE_PREFER_LOCAL_OWNER" in raw
    assert "PALLAS_FEDERATE_DEPLOYMENT_NAME" in raw


def test_control_plane_reload_failure_keeps_saved_status(monkeypatch, tmp_path):
    from pallas.core.foundation.config import repo_settings as rs

    webui = tmp_path / "data" / "pallas_config" / "webui.json"
    webui.parent.mkdir(parents=True, exist_ok=True)
    webui.write_text(json.dumps({"env": {}}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr("pallas.product.control_plane.webui_config.repo_env_raw_value", lambda _key: None)
    monkeypatch.setattr("pallas.console.webui.control_plane_section.repo_env_raw_value", lambda _key: None)

    async def fail_refresh(**_kwargs):
        raise RuntimeError("failure details are not returned to clients")

    monkeypatch.setattr(
        "pallas.product.control_plane.bootstrap_client.refresh_control_plane_bootstrap",
        fail_refresh,
    )
    out = apply_control_plane_patch({"claim_ttl_sec": 7200})

    assert out["application"]["saved"] is True
    assert out["application"]["runtime_status"] == "reload_failed"
    assert webui.exists()


def test_control_plane_input_error_is_marked_before_write(monkeypatch) -> None:
    from pallas.console.webui.env_sections import WebuiConfigInputError

    monkeypatch.setattr("pallas.product.control_plane.webui_config.repo_env_raw_value", lambda _key: None)
    monkeypatch.setattr("pallas.console.webui.control_plane_section.repo_env_raw_value", lambda _key: None)
    monkeypatch.setattr(
        "pallas.console.webui.control_plane_section.upsert_repo_settings_items",
        lambda *_args: pytest.fail("invalid input must fail before persistence"),
    )

    with pytest.raises(WebuiConfigInputError, match="配置输入无效，请检查字段格式"):
        apply_control_plane_patch({"enabled": "invalid"})
