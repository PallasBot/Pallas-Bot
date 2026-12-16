from packages.pb_core.status import _format_uptime, format_runtime_status_text


def test_format_runtime_status_text_includes_version_line():
    text = format_runtime_status_text(self_id="123456")
    assert text.startswith("【牛牛状态】")
    assert "本机 QQ：123456" in text
    assert "运行时长：" in text
    assert "运行模式：单进程统一运行时" in text
    assert "本进程已连接牛牛" not in text


def test_format_runtime_status_text_uses_user_facing_runtime_labels(monkeypatch):
    monkeypatch.setattr("packages.pb_core.status.unified_bot_running", lambda: False)
    monkeypatch.setattr("packages.pb_core.status.bot_lifecycle_available", lambda: True)

    text = format_runtime_status_text()

    assert "运行模式：单进程统一运行时" in text
    assert "编排脚本检测：未运行（当前为前台或自定义守护）" in text


def test_format_uptime():
    assert _format_uptime(65) == "1分5秒"
    assert _format_uptime(3661) == "1小时1分1秒"
