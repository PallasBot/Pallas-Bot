from packages.pb_core.status import _format_uptime, format_runtime_status_text


async def test_update_tool_only_prompts_actual_superuser(monkeypatch):
    from unittest.mock import AsyncMock

    from pallas.product.llm.tools import bot_update
    from pallas.product.llm.tools.context import ToolInvokeContext
    from pallas.product.llm.tools.contracts import tool_result_delivered

    bot = AsyncMock()
    monkeypatch.setattr(bot_update, "runtime_superuser_ids", lambda: [42])
    monkeypatch.setattr(bot_update, "_bot_for", AsyncMock(return_value=bot))
    assert not (await bot_update.handle_bot_info({"action": "version"}, ToolInvokeContext(1, 2, 3)))["ok"]
    assert (await bot_update.handle_bot_info({"action": "version"}, ToolInvokeContext(1, 2, 42)))["ok"]
    invoke = bot_update.handle_bot_update
    assert not (await invoke({"action": "bot"}, ToolInvokeContext(1, 2, 3)))["ok"]
    assert not (await invoke({"action": "plugins"}, ToolInvokeContext(1, 2, 42)))["ok"]
    bot.send_private_msg.assert_not_awaited()
    result = await invoke({"action": "all"}, ToolInvokeContext(1, 2, 42))
    assert result["result"]["confirmation_required"]
    assert tool_result_delivered(result)
    assert bot.send_private_msg.await_args.kwargs["user_id"] == 42


async def test_chat_update_blocks_dirty_tree_and_overlapping_requests(monkeypatch, tmp_path):
    from functools import partial
    from unittest.mock import AsyncMock

    from packages.pb_core import restart_notify, update
    from pallas.console.webui import update_manager

    monkeypatch.setattr(update_manager, "pb_webui_data_dir", lambda: tmp_path)

    run = partial(update.apply_update_action, user_id=42, bot_id=1)

    monkeypatch.setattr(restart_notify, "restart_notify_path", lambda: tmp_path / "pending.json")
    apply = AsyncMock(return_value={"result": "applied", "restart_scheduled": True})
    monkeypatch.setattr(update, "_apply_bot", apply)
    monkeypatch.setattr(update, "_apply_webui", apply)
    monkeypatch.setattr(update, "bot_tree_dirty", lambda: True)
    assert update.parse_update_action("/更新牛牛") == "bot"
    assert update.parse_update_action("更新牛牛吗") is None
    await run("both")
    apply.assert_not_awaited()
    monkeypatch.setattr(update, "bot_tree_dirty", lambda: False)

    async def overlap():
        await run("bot")
        return {"result": "up_to_date"}

    monkeypatch.setattr(update, "_apply_webui", overlap)
    await run("both")
    apply.assert_awaited_once()
    pending = restart_notify.load_restart_notify_pending()
    assert (pending.user_id, pending.bot_id, pending.mode) == (42, 1, "update")
    events = []
    monkeypatch.setattr(
        "pallas.console.cli.bot_process.schedule_bot_restart", lambda **kw: events.append("restart") or True
    )
    monkeypatch.setattr(update, "_apply_plugins", AsyncMock(return_value={"result": "applied"}))
    monkeypatch.setattr(update, "_apply_bot", AsyncMock(return_value={"result": "failed", "error": "stash conflict"}))
    assert "stash conflict" in await run("all")
    assert not events
    await run("plugins")
    assert events == ["restart"]


def test_format_runtime_status_text_includes_version_line(monkeypatch):
    monkeypatch.setattr("packages.pb_core.status.running_in_docker", lambda: False)
    monkeypatch.setattr("packages.pb_core.status.platform.system", lambda: "Linux")
    monkeypatch.setattr("packages.pb_core.status.platform.freedesktop_os_release", lambda: {"NAME": "Ubuntu"})
    monkeypatch.setattr("packages.pb_core.status.platform.machine", lambda: "aarch64")
    text = format_runtime_status_text(self_id="123456")
    assert text.startswith("【牛牛状态】")
    assert "本机 QQ：123456" in text
    assert "运行时长：" in text
    assert "系统：Ubuntu_ARM64" in text
    assert "运行模式：" not in text
    assert "本进程已连接牛牛" not in text
    assert "编排脚本检测" not in text


def test_format_runtime_status_without_os_release(monkeypatch):
    monkeypatch.setattr("packages.pb_core.status.running_in_docker", lambda: False)
    monkeypatch.setattr("packages.pb_core.status.platform.system", lambda: "Linux")

    def missing_release():
        raise OSError("unavailable")

    monkeypatch.setattr("packages.pb_core.status.platform.freedesktop_os_release", missing_release)
    monkeypatch.setattr("packages.pb_core.status.platform.machine", lambda: "x86_64")
    assert "系统：Linux_x64" in format_runtime_status_text()


def test_format_runtime_status_in_docker(monkeypatch, tmp_path):
    marker = tmp_path / ".dockerenv"
    marker.touch()
    monkeypatch.setattr("packages.pb_core.status.Path", lambda path: marker)
    monkeypatch.setattr("packages.pb_core.status.platform.system", lambda: "Linux")
    monkeypatch.setattr("packages.pb_core.status.platform.machine", lambda: "x86_64")
    assert "系统：Docker_x64" in format_runtime_status_text()


def test_format_runtime_status_on_windows(monkeypatch):
    monkeypatch.setattr("packages.pb_core.status.running_in_docker", lambda: False)
    monkeypatch.setattr("packages.pb_core.status.platform.system", lambda: "Windows")
    monkeypatch.setattr("packages.pb_core.status.platform.machine", lambda: "x86_64")
    assert "系统：Windows_x64" in format_runtime_status_text()


def test_format_runtime_status_text_shortens_git_describe_version(monkeypatch):
    monkeypatch.setattr("packages.pb_core.status.platform.system", lambda: "Linux")
    monkeypatch.setattr("packages.pb_core.status.platform.freedesktop_os_release", lambda: {"NAME": "Ubuntu"})
    monkeypatch.setattr("packages.pb_core.status.platform.machine", lambda: "x86_64")
    monkeypatch.setattr(
        "packages.pb_core.status.get_pallas_bot_version_for_reporting",
        lambda: "v4.5.0-117-g2c2e889c-dirty",
    )
    monkeypatch.setattr(
        "packages.pb_core.status.get_bot_current_version",
        lambda: {"tag": "", "commit": "2c2e889c"},
    )
    text = format_runtime_status_text(self_id="123456")
    assert "版本：v4.5.0\n" in text
    assert "Git：2c2e889c（dirty）" in text
    assert "g2c2e889c" not in text


def test_format_uptime():
    assert _format_uptime(65) == "1分5秒"
    assert _format_uptime(3661) == "1小时1分1秒"
