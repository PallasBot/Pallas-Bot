import ast
import json
import sys
from types import SimpleNamespace

import pytest

from pallas.console.webui.community_plugin_author import validate_index_file
from tools.community_plugin_author import main


def run_cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["community_plugin_author.py", *map(str, args)])
    return main()


@pytest.fixture
def manifest(tmp_path):
    path = tmp_path / "commands.json"
    path.write_text(
        json.dumps([
            {"id": "demo.show", "label": "查看", "permission": "everyone", "scene": "私聊", "exact": "查看状态"},
            {
                "id": "demo.set",
                "label": "修改",
                "permission": "staff",
                "scene": "群内",
                "prefix": "修改状态",
                "usage": "修改状态 <值>",
            },
        ])
    )
    return path


def test_metadata_preview_routes_and_permissions(monkeypatch, manifest, capsys):
    from pallas.core.platform.ingress import route_index

    assert run_cli(monkeypatch, "metadata", manifest) == 0
    draft = json.loads(capsys.readouterr().out)
    extra = draft["extra"]
    assert [row["default"] for row in extra["command_permissions"]] == ["everyone", "staff"]
    assert [row["command_permission"] for row in extra["menu_data"]] == ["demo.show", "demo.set"]
    assert extra["menu_data"][1]["trigger_condition"] == "修改状态 <值>"
    assert "查看状态" in draft["usage"]
    plugin = SimpleNamespace(module_name="demo", metadata=SimpleNamespace(extra=extra))
    monkeypatch.setattr(route_index, "get_loaded_plugins", lambda: [plugin])
    snapshot = route_index.build_route_index()
    assert snapshot.exact_to_modules["查看状态"] == {"demo"}
    assert snapshot.prefix_to_modules["修改状态"] == {"demo"}
    assert "demo" not in snapshot.always_run_modules | snapshot.passive_modules


@pytest.mark.parametrize(
    "change",
    [
        {"permission": ""},
        {"permission": "member"},
        {"prefix": "重复"},
        {"id": "demo.set"},
        {"scene": "自动"},
        {"exact": ""},
    ],
)
def test_metadata_invalid_input_does_not_write(tmp_path, monkeypatch, manifest, change):
    rows = json.loads(manifest.read_text())
    rows[0].update(change)
    manifest.write_text(json.dumps(rows))
    init = tmp_path / "__init__.py"
    before = "PLUGIN_ID = 'demo'\n__plugin_meta__ = PluginMetadata(name='demo')"
    init.write_text(before)
    assert run_cli(monkeypatch, "metadata", manifest, "--apply", tmp_path) == 1
    assert init.read_text() == before


def test_apply_adds_missing_extra_and_preserves_existing_usage(tmp_path, monkeypatch, manifest):
    init = tmp_path / "__init__.py"
    init.write_text("PLUGIN_ID = 'demo'\n__plugin_meta__ = PluginMetadata(name='演示', usage='原有说明')\n")
    assert run_cli(monkeypatch, "metadata", manifest, "--apply", tmp_path) == 0
    call = ast.parse(init.read_text()).body[-1].value
    fields = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords}
    assert fields["usage"] == "原有说明"
    assert fields["extra"]["exact_plaintexts"] == ["查看状态"]


def test_apply_rejects_wrong_plugin_id(tmp_path, monkeypatch, manifest):
    init = tmp_path / "__init__.py"
    source = "PLUGIN_ID = 'other'\n__plugin_meta__ = PluginMetadata(name='演示')\n"
    init.write_text(source)
    assert run_cli(monkeypatch, "metadata", manifest, "--apply", tmp_path) == 1
    assert init.read_text() == source


def test_src_author_workflow_without_imports(tmp_path, monkeypatch, manifest, capsys):
    package = tmp_path / "src/demo"
    package.mkdir(parents=True)
    (package / "assets").mkdir()
    (package / "assets/icon.png").touch()
    init = package / "__init__.py"
    init.write_text(
        "raise RuntimeError('never import')\n"
        "__plugin_meta__ = PluginMetadata(name='演示', description='示例。', extra={'author': '作者'})  # 保留\n"
    )
    (tmp_path / "pyproject.toml").write_text('[project]\nversion="1.2.3"\n[tool.nonebot]\nplugins=["demo"]\n')
    assert run_cli(monkeypatch, "metadata", manifest, "--apply", tmp_path) == 0
    applied = init.read_text()
    assert "# 保留" in applied
    assert "'author': '作者'" in applied
    ast.parse(applied)
    assert run_cli(monkeypatch, "check", tmp_path) == 0
    assert run_cli(monkeypatch, "metadata", manifest, "--apply", tmp_path) == 1
    assert init.read_text() == applied
    capsys.readouterr()

    index = tmp_path / "index.json"
    index.write_text('{"version":1,"plugins":[],"description":"保留"}')
    args = (
        "index-entry",
        tmp_path,
        "-r",
        "https://github.com/you/demo.git",
        "--ref",
        "v1.2.3",
        "--min-pallas-version",
        "4.4.0",
        "--add-to",
        index,
    )
    assert run_cli(monkeypatch, *args) == 0
    entry = json.loads(capsys.readouterr().out)
    assert entry["id"] == "demo"
    assert entry["name"] == "演示"
    assert entry["icon"] == "https://raw.githubusercontent.com/you/demo/v1.2.3/src/demo/assets/icon.png"
    assert entry["version"] == "1.2.3"
    assert entry["ref"] == "v1.2.3"
    assert entry["min_pallas_version"] == "4.4.0"
    meta, plugins, _ = validate_index_file(index)
    assert meta["updated_at"]
    assert meta["description"] == "保留"
    assert len(plugins) == 1
    before = index.read_bytes()
    assert run_cli(monkeypatch, *args) == 1
    assert index.read_bytes() == before


@pytest.mark.parametrize("extra", ["**extras", "extra=dynamic()", "extra={**dynamic()}", "extra={'menu_data': []}"])
def test_refuse_dynamic_or_existing_extra(tmp_path, monkeypatch, manifest, extra):
    init = tmp_path / "__init__.py"
    before = f"PLUGIN_ID = 'demo'\n__plugin_meta__ = PluginMetadata(name='demo', {extra})\n"
    init.write_text(before)
    assert run_cli(monkeypatch, "metadata", manifest, "--apply", tmp_path) == 1
    assert init.read_text() == before


def test_index_version_and_minimum_rejected_before_writing(tmp_path, monkeypatch):
    index = tmp_path / "index.json"
    index.write_text('{"version":1,"plugins":[]}')
    base = ("index-entry", "-r", "https://github.com/you/demo.git")
    for args in [
        ("--min-pallas-version", "not-version"),
        ("--version", "oops"),
        ("--version", "1.2.3", "--ref", "v1.2.4"),
    ]:
        assert run_cli(monkeypatch, *base, *args) == 1
    assert run_cli(monkeypatch, *base, "--add-to", index) == 1
    assert index.read_text() == '{"version":1,"plugins":[]}'
    index.write_text(
        '{"version":1,"plugins":[{"id":"demo","repository":"https://github.com/you/demo","min_pallas_version":"oops"}]}'
    )
    with pytest.raises(ValueError, match="min_pallas_version"):
        validate_index_file(index)


def test_index_metadata_version_fallback_and_l1_gate(tmp_path, monkeypatch, capsys):
    root = tmp_path / "demo"
    root.mkdir()
    (root / "__init__.py").write_text("__plugin_meta__ = PluginMetadata(name='演示', extra={'version':'0.2.1'})")
    index = tmp_path / "index.json"
    index.write_text('{"version":1,"plugins":[]}')
    args = ("index-entry", root, "-r", "https://github.com/you/demo.git")
    assert run_cli(monkeypatch, *args) == 0
    draft = json.loads(capsys.readouterr().out)
    assert draft["version"] == "0.2.1"
    assert "icon" not in draft
    assert run_cli(monkeypatch, *args, "--version", "0.2.2") == 1
    assert run_cli(monkeypatch, *args, "--add-to", index) == 1
    assert "L1" in capsys.readouterr().err
    assert index.read_text() == '{"version":1,"plugins":[]}'
