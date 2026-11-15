from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path, PurePosixPath

import pytest

from pallas.console.cli import maibot_aux, maibot_dashboard
from pallas.product.agent_bridge import native_compat
from pallas.product.agent_bridge.config import MaiBotBridgeConfig


def _make_instance(root: Path, *, port: int = 8000) -> Path:
    (root / "config").mkdir(parents=True)
    (root / "bot.py").write_text("", encoding="utf-8")
    for name, text in (("EULA.md", "EULA"), ("PRIVACY.md", "Privacy")):
        (root / name).write_text(text, encoding="utf-8")
        confirmation = "eula.confirmed" if name == "EULA.md" else "privacy.confirmed"
        digest = hashlib.md5(text.encode("utf-8")).hexdigest()
        (root / confirmation).write_text(digest, encoding="utf-8")
    (root / "config" / "bot_config.toml").write_text(
        f'[maim_message]\nws_server_host = "127.0.0.1"\nws_server_port = {port}\nauth_token = "bridge-token"\n',
        encoding="utf-8",
    )
    (root / "config" / "model_config.toml").write_text("[models]\n", encoding="utf-8")
    return root


def _bridge(*, url: str = "ws://127.0.0.1:8000/ws", token: str = "bridge-token") -> MaiBotBridgeConfig:
    return MaiBotBridgeConfig(
        enabled=True,
        url=url,
        bot_id=10001,
        group_ids=frozenset({700001}),
        platform="pallas-qq",
        token=token,
    )


def _static_problems(root: Path, bridge: MaiBotBridgeConfig | None = None) -> list[str]:
    config = maibot_aux.ManagedMaiBotConfig(enabled=True, instance_dir=root, python=Path(sys.executable))
    problems, _ = maibot_aux._validate_static_instance(config, bridge or _bridge())
    return problems


def _copy_pin_sources(source_root: Path, instance: Path) -> None:
    manifest = maibot_dashboard._manifest()
    relative_paths = {
        "bot.py",
        "EULA.md",
        "PRIVACY.md",
        "dashboard/package.json",
        "dashboard/package-lock.json",
        *(spec.relative_path for spec in native_compat.PATCHES),
        *(item["path"] for item in manifest["files"] if item["sha256_before"] is not None),
    }
    for relative in sorted(relative_paths):
        source = source_root.joinpath(*PurePosixPath(relative).parts)
        if source.is_symlink() or not source.is_file():
            pytest.fail(f"fixed-pin source file missing or unsafe: {relative}")
        destination = instance.joinpath(*PurePosixPath(relative).parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(source.read_bytes())


def _write_synthetic_preflight_inputs(instance: Path) -> None:
    config_dir = instance / "config"
    config_dir.mkdir()
    (config_dir / "bot_config.toml").write_text(
        '[maim_message]\nws_server_host = "127.0.0.1"\nws_server_port = 8000\nauth_token = "bridge-token"\n',
        encoding="utf-8",
    )
    (config_dir / "model_config.toml").write_text("[models]\n", encoding="utf-8")
    for document, confirmation in (("EULA.md", "eula.confirmed"), ("PRIVACY.md", "privacy.confirmed")):
        text = (instance / document).read_text(encoding="utf-8")
        digest = hashlib.md5(text.encode("utf-8")).hexdigest()
        (instance / confirmation).write_text(digest, encoding="utf-8")


def _write_synthetic_dashboard_dist(instance: Path) -> None:
    """Create contract-valid test artifacts; this is not an actual dashboard build."""
    manifest = maibot_dashboard._manifest()
    dist = instance / "dashboard" / "dist"
    assets = dist / "assets"
    fonts = dist / "fonts"
    assets.mkdir(parents=True)
    fonts.mkdir()
    (dist / "index.html").write_text(f'<html><base href="{maibot_dashboard.BASE_PATH}"></html>', encoding="utf-8")
    (assets / "app.js").write_bytes(b"synthetic JavaScript artifact")
    (assets / "app.css").write_bytes(b"synthetic CSS artifact")
    (dist / "maimai.ico").write_bytes(b"synthetic icon")
    for name in manifest["proxy_contract"]["font_files"]:
        (fonts / name).write_bytes(b"synthetic font artifact")
    marker = maibot_dashboard._build_marker(manifest, dist)
    (dist / maibot_dashboard.BUILD_MARKER_NAME).write_text(json.dumps(marker, sort_keys=True), encoding="utf-8")


def _prepare_dashboard_dist(instance: Path) -> None:
    source_value = os.environ.get("PALLAS_MAIBOT_DASHBOARD_DIST")
    if not source_value:
        _write_synthetic_dashboard_dist(instance)
        return
    source = Path(source_value).expanduser()
    if source.is_symlink() or not source.is_dir():
        pytest.fail("PALLAS_MAIBOT_DASHBOARD_DIST must name a real build directory")
    dist = instance / "dashboard" / "dist"
    shutil.copytree(source, dist, symlinks=True)
    marker_path = dist / maibot_dashboard.BUILD_MARKER_NAME
    if marker_path.exists() or marker_path.is_symlink():
        pytest.fail("real dashboard build must not contain a Pallas marker")
    marker = maibot_dashboard._build_marker(maibot_dashboard._manifest(), dist)
    marker_path.write_text(json.dumps(marker, sort_keys=True), encoding="utf-8")


def test_static_preflight_runs_real_native_and_dashboard_guards(tmp_path: Path):
    instance = _make_instance(tmp_path / "instance")
    for spec in native_compat.PATCHES:
        source = instance / spec.relative_path
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"external edit")

    problems = _static_problems(instance)

    assert any("兼容补丁缺失或无效" in problem for problem in problems)
    assert any("子路径前端缺失或校验失败" in problem for problem in problems)
    assert not any("配置不是有效 TOML" in problem or "协议" in problem for problem in problems)


@pytest.mark.parametrize(
    ("marker", "expected"),
    [
        (None, None),
        ({"pin": maibot_aux.MANAGED_INSTALL_PIN, "state": "complete", "dependency_hash": "a" * 64}, None),
        ({"pin": maibot_aux.MANAGED_INSTALL_PIN, "state": "complete", "dependency_hash": "bad"}, "安装标记无效"),
        ({"pin": maibot_aux.MANAGED_INSTALL_PIN, "state": "incomplete", "dependency_hash": "a" * 64}, "安装未完成"),
    ],
)
def test_static_preflight_checks_install_marker(tmp_path: Path, marker: dict | None, expected: str | None):
    instance = _make_instance(tmp_path / "instance")
    marker_path = instance / maibot_aux.MANAGED_INSTALL_MARKER
    if marker is not None:
        marker_path.write_text(json.dumps(marker), encoding="utf-8")

    problems = _static_problems(instance)

    marker_problems = [problem for problem in problems if "安装标记" in problem or "安装未完成" in problem]
    if expected is None:
        assert marker_problems == []
    else:
        assert any(expected in problem for problem in marker_problems), problems


def test_static_preflight_rejects_symlink_install_marker(tmp_path: Path):
    instance = _make_instance(tmp_path / "instance")
    marker_path = instance / maibot_aux.MANAGED_INSTALL_MARKER
    marker_target = tmp_path / "install-marker.json"
    marker_target.write_text("{}", encoding="utf-8")
    marker_path.symlink_to(marker_target)

    problems = _static_problems(instance)

    assert any("安装标记是符号链接" in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("document", "confirmation", "changed", "expected"),
    [
        ("EULA.md", "eula.confirmed", False, "未确认协议"),
        ("PRIVACY.md", "privacy.confirmed", False, "未确认协议"),
        ("EULA.md", "eula.confirmed", True, "协议已变更"),
        ("PRIVACY.md", "privacy.confirmed", True, "协议已变更"),
    ],
)
def test_static_preflight_checks_both_protocol_confirmations(
    tmp_path: Path,
    document: str,
    confirmation: str,
    changed: bool,
    expected: str,
):
    instance = _make_instance(tmp_path / "instance")
    if changed:
        (instance / document).write_text("updated protocol", encoding="utf-8")
    else:
        (instance / confirmation).unlink()

    problems = _static_problems(instance)

    assert any(expected in problem for problem in problems), problems


def test_static_preflight_checks_synthetic_config_and_bridge(tmp_path: Path):
    instance = _make_instance(tmp_path / "instance")

    valid_problems = _static_problems(instance)
    assert not any(
        "桥地址" in problem or "ws_server_port" in problem or "认证 token" in problem for problem in valid_problems
    )

    mismatched = _static_problems(instance, _bridge(url="ws://127.0.0.1:8001/ws", token="different"))
    assert any("端口" in problem and "不一致" in problem for problem in mismatched), mismatched
    assert any("认证 token" in problem for problem in mismatched), mismatched


def test_static_preflight_rejects_invalid_synthetic_config(tmp_path: Path):
    instance = _make_instance(tmp_path / "instance")
    (instance / "config" / "bot_config.toml").write_text("invalid = [", encoding="utf-8")

    problems = _static_problems(instance)

    assert any("配置不是有效 TOML" in problem for problem in problems), problems


def test_opt_in_fixed_pin_static_preflight(tmp_path: Path):
    source_value = os.environ.get("PALLAS_MAIBOT_PIN_SOURCE")
    if not source_value:
        pytest.skip("set PALLAS_MAIBOT_PIN_SOURCE to a MaiBot source tree at the fixed pin")
    source_root = Path(source_value).expanduser()
    if not source_root.is_dir():
        pytest.fail("PALLAS_MAIBOT_PIN_SOURCE must name an existing source directory")

    instance = tmp_path / "maibot-instance"
    instance.mkdir()
    _copy_pin_sources(source_root, instance)
    _write_synthetic_preflight_inputs(instance)

    assert native_compat.apply_native_compat(instance) == "patched"
    assert maibot_dashboard.apply_dashboard_compat(instance) == "patched"
    _prepare_dashboard_dist(instance)

    assert _static_problems(instance) == []
