from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest


def _make_subdir_package(dest: Path, module: str = "nonebot_plugin_skland") -> None:
    """构造「子目录插件包」仓库：根目录无 __init__.py，插件包在子目录。"""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "pyproject.toml").write_text(
        f'[tool.nonebot]\nplugins = ["{module}"]\n',
        encoding="utf-8",
    )
    sub = dest / module
    sub.mkdir()
    (sub / "__init__.py").write_text("", encoding="utf-8")


def _make_nested_package(
    dest: Path,
    package_path: str = "src/plugins/nonebot_plugin_spg",
    module: str = "nonebot_plugin_spg",
) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "pyproject.toml").write_text(
        f'[tool.nonebot]\nplugins = ["{module}"]\nplugin_dirs = ["src/plugins"]\n',
        encoding="utf-8",
    )
    package = dest / package_path
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")


def _make_root_package(dest: Path) -> None:
    """构造「根目录即插件包」仓库。"""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "__init__.py").write_text("", encoding="utf-8")


def _make_no_package(dest: Path) -> None:
    """构造无插件包的仓库。"""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "README.md").write_text("", encoding="utf-8")


def _write_meta(root: Path, plugin_id: str, meta: dict) -> None:
    meta_dir = root / ".pallas-install"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / f"{plugin_id}.json").write_text(
        json.dumps(meta, ensure_ascii=False),
        encoding="utf-8",
    )


def test_find_plugin_package_returns_root_package(tmp_path: Path) -> None:
    from pallas.console.webui.community_plugin_install import find_plugin_package

    _make_root_package(tmp_path)

    assert find_plugin_package(tmp_path) == tmp_path


def test_find_plugin_package_prefers_declared_plugin_in_plugin_dirs(tmp_path: Path) -> None:
    from pallas.console.webui.community_plugin_install import find_plugin_package

    _make_nested_package(tmp_path)
    other = tmp_path / "another_plugin"
    other.mkdir()
    (other / "__init__.py").write_text("", encoding="utf-8")

    assert find_plugin_package(tmp_path) == tmp_path / "src/plugins/nonebot_plugin_spg"


def test_find_plugin_package_resolves_spg_declaration_under_src(tmp_path: Path) -> None:
    from pallas.console.webui.community_plugin_install import find_plugin_package

    (tmp_path / "pyproject.toml").write_text(
        '[tool.nonebot]\nplugins = ["nonebot_plugin_spg"]\n',
        encoding="utf-8",
    )
    package = tmp_path / "src/nonebot_plugin_spg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")

    assert find_plugin_package(tmp_path) == package


def test_find_plugin_package_uses_unique_src_fallback(tmp_path: Path) -> None:
    from pallas.console.webui.community_plugin_install import find_plugin_package

    package = tmp_path / "src/only_plugin"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")

    assert find_plugin_package(tmp_path) == package


def test_find_plugin_package_uses_unique_fallback_and_rejects_ambiguity(tmp_path: Path) -> None:
    from pallas.console.webui.community_plugin_install import find_plugin_package

    only = tmp_path / "only_plugin"
    only.mkdir()
    (only / "__init__.py").write_text("", encoding="utf-8")
    assert find_plugin_package(tmp_path) == only

    second = tmp_path / "second_plugin"
    second.mkdir()
    (second / "__init__.py").write_text("", encoding="utf-8")
    assert find_plugin_package(tmp_path) is None


def test_find_plugin_package_rejects_plugin_dir_path_escape(tmp_path: Path) -> None:
    from pallas.console.webui.community_plugin_install import find_plugin_package

    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "pyproject.toml").write_text(
        '[tool.nonebot]\nplugins = ["outside_plugin"]\nplugin_dirs = ["../outside"]\n',
        encoding="utf-8",
    )
    package = outside / "outside_plugin"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")

    assert find_plugin_package(root) is None


def test_find_plugin_package_rejects_symlink_escape(tmp_path: Path) -> None:
    from pallas.console.webui.community_plugin_install import find_plugin_package

    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "pyproject.toml").write_text(
        '[tool.nonebot]\nplugins = ["outside_plugin"]\nplugin_dirs = ["src"]\n',
        encoding="utf-8",
    )
    package = outside / "outside_plugin"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (root / "src").symlink_to(outside, target_is_directory=True)

    assert find_plugin_package(root) is None


def test_find_plugin_package_rejects_package_symlink_escape(tmp_path: Path) -> None:
    from pallas.console.webui.community_plugin_install import find_plugin_package

    root = tmp_path / "repo"
    outside = tmp_path / "outside_plugin"
    root.mkdir()
    outside.mkdir()
    (outside / "__init__.py").write_text("", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[tool.nonebot]\nplugins = ["outside_plugin"]\n',
        encoding="utf-8",
    )
    (root / "outside_plugin").symlink_to(outside, target_is_directory=True)

    assert find_plugin_package(root) is None


def test_find_plugin_package_rejects_relative_init_symlink(tmp_path: Path) -> None:
    from pallas.console.webui.community_plugin_install import find_plugin_package

    root = tmp_path / "repo"
    package = root / "src/demo"
    package.mkdir(parents=True)
    (root / "src/shared_init.py").write_text("", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[tool.nonebot]\nplugins = ["demo"]\nplugin_dirs = ["src"]\n',
        encoding="utf-8",
    )
    (package / "__init__.py").symlink_to("../shared_init.py")

    assert find_plugin_package(root) is None


def test_find_plugin_package_rejects_package_with_git_metadata(tmp_path: Path) -> None:
    from pallas.console.webui.community_plugin_install import find_plugin_package

    _make_nested_package(tmp_path)
    (tmp_path / "src/plugins/nonebot_plugin_spg/.git").mkdir()

    assert find_plugin_package(tmp_path) is None


def test_find_plugin_package_never_selects_git_directory(tmp_path: Path) -> None:
    from pallas.console.webui.community_plugin_install import find_plugin_package

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "__init__.py").write_text("", encoding="utf-8")

    assert find_plugin_package(tmp_path) is None


@pytest.mark.asyncio
async def test_install_community_plugin_promotes_subdir_package(monkeypatch, tmp_path) -> None:
    from pallas.console.webui import community_plugin_install as mod

    dest = tmp_path / "skland"

    async def fake_git(timeout_s: float, *args: str, cwd: str | None = None) -> tuple[int, str, str]:
        if args[0] == "clone":
            await asyncio.to_thread(_make_subdir_package, Path(args[-1]))
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(mod, "run_git_command", fake_git)
    monkeypatch.setattr(mod, "plugin_install_path", lambda _pid: dest)
    monkeypatch.setattr(mod, "community_plugins_root", lambda: tmp_path)
    monkeypatch.setattr(mod, "extra_plugin_dirs_ready", lambda: True)
    monkeypatch.setattr(mod, "bot_lifecycle_available", lambda: True)

    result = await mod.install_community_plugin(
        "skland",
        repository_url="https://github.com/PallasBot/pallas-plugin-skland",
    )

    assert result["installed"] is True
    assert (dest / "__init__.py").is_file()
    assert not (dest / "nonebot_plugin_skland").exists()
    meta = json.loads((tmp_path / ".pallas-install" / "skland.json").read_text(encoding="utf-8"))
    assert meta["layout"] == "subdir"
    assert meta["subdir"] == "nonebot_plugin_skland"


@pytest.mark.asyncio
async def test_install_community_plugin_promotes_nested_src_package_and_records_path(monkeypatch, tmp_path) -> None:
    from pallas.console.webui import community_plugin_install as mod

    dest = tmp_path / "spg"

    async def fake_git(timeout_s: float, *args: str, cwd: str | None = None) -> tuple[int, str, str]:
        if args[0] == "clone":
            await asyncio.to_thread(_make_nested_package, Path(args[-1]))
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(mod, "run_git_command", fake_git)
    monkeypatch.setattr(mod, "plugin_install_path", lambda _pid: dest)
    monkeypatch.setattr(mod, "community_plugins_root", lambda: tmp_path)
    monkeypatch.setattr(mod, "extra_plugin_dirs_ready", lambda: True)
    monkeypatch.setattr(mod, "bot_lifecycle_available", lambda: True)

    result = await mod.install_community_plugin(
        "spg",
        repository_url="https://github.com/example/nonebot-plugin-spg",
    )

    assert result["installed"] is True
    assert (dest / "__init__.py").is_file()
    assert not (dest / "src/plugins/nonebot_plugin_spg").exists()
    meta = json.loads((tmp_path / ".pallas-install" / "spg.json").read_text(encoding="utf-8"))
    assert meta["subdir"] == "src/plugins/nonebot_plugin_spg"


@pytest.mark.asyncio
async def test_install_community_plugin_root_package_unchanged(monkeypatch, tmp_path) -> None:
    from pallas.console.webui import community_plugin_install as mod

    dest = tmp_path / "demo"

    async def fake_git(timeout_s: float, *args: str, cwd: str | None = None) -> tuple[int, str, str]:
        if args[0] == "clone":
            await asyncio.to_thread(_make_root_package, Path(args[-1]))
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(mod, "run_git_command", fake_git)
    monkeypatch.setattr(mod, "plugin_install_path", lambda _pid: dest)
    monkeypatch.setattr(mod, "community_plugins_root", lambda: tmp_path)
    monkeypatch.setattr(mod, "extra_plugin_dirs_ready", lambda: True)
    monkeypatch.setattr(mod, "bot_lifecycle_available", lambda: True)

    result = await mod.install_community_plugin(
        "demo",
        repository_url="https://github.com/example/demo",
    )

    assert result["installed"] is True
    assert (dest / "__init__.py").is_file()
    assert not (tmp_path / ".pallas-install" / "demo.json").exists()


@pytest.mark.asyncio
async def test_install_compatibility_rejection_preserves_metadata(monkeypatch, tmp_path) -> None:
    from pallas.console.webui import community_plugin_install as mod
    from pallas.console.webui.community_plugin_install import CommunityPluginInstallError

    dest = tmp_path / "demo"
    existing_meta = {"plugin_id": "demo", "layout": "subdir", "subdir": "src/demo"}
    _write_meta(tmp_path, "demo", existing_meta)

    async def reject_incompatible_plugin(_plugin_id: str) -> str | None:
        raise CommunityPluginInstallError("插件需要更高版本的 Pallas-Bot")

    monkeypatch.setattr(mod, "plugin_install_path", lambda _pid: dest)
    monkeypatch.setattr(mod, "community_plugins_root", lambda: tmp_path)
    monkeypatch.setattr(mod, "ensure_community_plugin_compatible", reject_incompatible_plugin)

    with pytest.raises(CommunityPluginInstallError, match="需要更高版本"):
        await mod.install_community_plugin(
            "demo",
            repository_url="https://github.com/example/demo",
        )

    stored_meta = json.loads((tmp_path / ".pallas-install" / "demo.json").read_text(encoding="utf-8"))
    assert stored_meta == existing_meta
    assert not dest.exists()


@pytest.mark.asyncio
async def test_install_dependency_failure_does_not_leave_metadata(monkeypatch, tmp_path) -> None:
    from pallas.console.webui import community_plugin_install as mod
    from pallas.console.webui.community_plugin_install import CommunityPluginInstallError

    dest = tmp_path / "skland"

    async def fake_git(timeout_s: float, *args: str, cwd: str | None = None) -> tuple[int, str, str]:
        if args[0] == "clone":
            await asyncio.to_thread(_make_subdir_package, Path(args[-1]))
            return 0, "", ""
        return 0, "", ""

    async def fake_dependencies(*args, **kwargs):
        return [], ["missing-dependency"], "dependency installation failed"

    monkeypatch.setattr(mod, "run_git_command", fake_git)
    monkeypatch.setattr(mod, "install_missing_dependencies", fake_dependencies)
    monkeypatch.setattr(mod, "plugin_install_path", lambda _pid: dest)
    monkeypatch.setattr(mod, "community_plugins_root", lambda: tmp_path)

    with pytest.raises(CommunityPluginInstallError, match="依赖安装失败"):
        await mod.install_community_plugin(
            "skland",
            repository_url="https://github.com/PallasBot/pallas-plugin-skland",
        )

    assert not dest.exists()
    assert not (tmp_path / ".pallas-install" / "skland.json").exists()


@pytest.mark.asyncio
async def test_install_community_plugin_no_package_raises(monkeypatch, tmp_path) -> None:
    from pallas.console.webui import community_plugin_install as mod
    from pallas.console.webui.community_plugin_install import CommunityPluginInstallError

    dest = tmp_path / "demo"

    async def fake_git(timeout_s: float, *args: str, cwd: str | None = None) -> tuple[int, str, str]:
        if args[0] == "clone":
            await asyncio.to_thread(_make_no_package, Path(args[-1]))
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(mod, "run_git_command", fake_git)
    monkeypatch.setattr(mod, "plugin_install_path", lambda _pid: dest)
    monkeypatch.setattr(mod, "community_plugins_root", lambda: tmp_path)

    with pytest.raises(CommunityPluginInstallError, match="不是有效 NoneBot 插件包"):
        await mod.install_community_plugin(
            "demo",
            repository_url="https://github.com/example/demo",
        )
    assert not dest.exists()


@pytest.mark.asyncio
async def test_update_community_plugin_repromotes_subdir_package(monkeypatch, tmp_path) -> None:
    from pallas.console.webui import community_plugin_install as mod

    dest = tmp_path / "skland"
    # 模拟已安装的提升布局：仓库壳内子目录（reset 后状态）+ 根目录提升残留 + 元数据
    _make_subdir_package(dest)
    (dest / "__init__.py").write_text("", encoding="utf-8")
    _write_meta(tmp_path, "skland", {"layout": "subdir", "subdir": "nonebot_plugin_skland", "plugin_id": "skland"})

    calls: list[list[str]] = []

    async def fake_git(timeout_s: float, *args: str, cwd: str | None = None) -> tuple[int, str, str]:
        calls.append(list(args))
        if args[:2] == ("remote", "get-url"):
            return 0, "https://github.com/PallasBot/pallas-plugin-skland.git", ""
        if args[:1] == ("fetch",):
            return 0, "fetched", ""
        if args[:2] == ("reset", "--hard"):
            return 0, "", ""
        if args[:2] == ("clean", "-fdx"):
            # 模拟 git clean 删除提升残留（未跟踪的根目录 __init__.py）
            (dest / "__init__.py").unlink(missing_ok=True)
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(mod, "run_git_command", fake_git)
    monkeypatch.setattr(mod, "local_plugin_installed", lambda _pid: True)
    monkeypatch.setattr(mod, "plugin_install_path", lambda _pid: dest)
    monkeypatch.setattr(mod, "community_plugins_root", lambda: tmp_path)
    monkeypatch.setattr(mod, "extra_plugin_dirs_ready", lambda: True)
    monkeypatch.setattr(mod, "bot_lifecycle_available", lambda: True)

    result = await mod.update_community_plugin("skland")

    assert result["installed"] is True
    assert (dest / "__init__.py").is_file()
    assert not (dest / "nonebot_plugin_skland").exists()
    assert ["clean", "-fdx"] in calls


@pytest.mark.asyncio
async def test_update_community_plugin_rediscovers_nested_package_path(monkeypatch, tmp_path) -> None:
    from pallas.console.webui import community_plugin_install as mod

    dest = tmp_path / "spg"
    _make_nested_package(dest)
    (dest / "__init__.py").write_text("", encoding="utf-8")
    _write_meta(tmp_path, "spg", {"layout": "subdir", "subdir": "old/package/path", "plugin_id": "spg"})

    async def fake_git(timeout_s: float, *args: str, cwd: str | None = None) -> tuple[int, str, str]:
        if args[:2] == ("remote", "get-url"):
            return 0, "https://github.com/example/nonebot-plugin-spg.git", ""
        if args[:1] == ("fetch",):
            return 0, "fetched", ""
        if args[:2] == ("reset", "--hard"):
            return 0, "", ""
        if args[:2] == ("clean", "-fdx"):
            (dest / "__init__.py").unlink(missing_ok=True)
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(mod, "run_git_command", fake_git)
    monkeypatch.setattr(mod, "local_plugin_installed", lambda _pid: True)
    monkeypatch.setattr(mod, "plugin_install_path", lambda _pid: dest)
    monkeypatch.setattr(mod, "community_plugins_root", lambda: tmp_path)
    monkeypatch.setattr(mod, "extra_plugin_dirs_ready", lambda: True)
    monkeypatch.setattr(mod, "bot_lifecycle_available", lambda: True)

    result = await mod.update_community_plugin("spg")

    assert result["installed"] is True
    assert (dest / "__init__.py").is_file()
    meta = json.loads((tmp_path / ".pallas-install" / "spg.json").read_text(encoding="utf-8"))
    assert meta["subdir"] == "src/plugins/nonebot_plugin_spg"


@pytest.mark.asyncio
async def test_uninstall_community_plugin_clears_meta(monkeypatch, tmp_path) -> None:
    from pallas.console.webui import community_plugin_install as mod

    dest = tmp_path / "skland"
    dest.mkdir()
    (dest / "__init__.py").write_text("", encoding="utf-8")
    _write_meta(tmp_path, "skland", {"layout": "subdir", "subdir": "nonebot_plugin_skland"})

    monkeypatch.setattr(mod, "plugin_install_path", lambda _pid: dest)
    monkeypatch.setattr(mod, "community_plugins_root", lambda: tmp_path)

    result = await mod.uninstall_community_plugin("skland")

    assert result["installed"] is False
    assert not dest.exists()
    assert not (tmp_path / ".pallas-install" / "skland.json").exists()
