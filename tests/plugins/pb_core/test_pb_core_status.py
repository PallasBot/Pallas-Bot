from packages.pb_core.status import _format_uptime, format_runtime_status_text


def test_format_runtime_status_text_includes_version_line(monkeypatch):
    monkeypatch.setattr("packages.pb_core.status.platform.system", lambda: "Linux")
    monkeypatch.setattr(
        "packages.pb_core.status.platform.freedesktop_os_release", lambda: {"NAME": "Ubuntu"}
    )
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
    monkeypatch.setattr("packages.pb_core.status.platform.system", lambda: "Linux")

    def missing_release():
        raise OSError("unavailable")

    monkeypatch.setattr("packages.pb_core.status.platform.freedesktop_os_release", missing_release)
    monkeypatch.setattr("packages.pb_core.status.platform.machine", lambda: "x86_64")
    assert "系统：Linux_x64" in format_runtime_status_text()


def test_format_uptime():
    assert _format_uptime(65) == "1分5秒"
    assert _format_uptime(3661) == "1小时1分1秒"
