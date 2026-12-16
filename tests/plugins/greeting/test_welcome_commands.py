from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.adapters.onebot.v11 import (
    GroupMessageEvent,
    Message,
    MessageSegment,
    PrivateMessageEvent,
)

from packages.greeting import commands


class RejectError(Exception):
    pass


def private_event(message: Message) -> PrivateMessageEvent:
    return PrivateMessageEvent(
        time=1,
        self_id=10001,
        post_type="message",
        message_type="private",
        sub_type="friend",
        message_id=1,
        user_id=20001,
        message=message,
        raw_message="",
        font=0,
        sender={"user_id": 20001},
    )


def group_event(message: Message, *, group_id: int = 30001) -> GroupMessageEvent:
    return GroupMessageEvent(
        time=1,
        self_id=10001,
        post_type="message",
        message_type="group",
        sub_type="normal",
        message_id=1,
        user_id=20001,
        message=message,
        raw_message="",
        font=0,
        sender={"user_id": 20001, "role": "admin"},
        group_id=group_id,
    )


@pytest.mark.asyncio
async def test_friend_image_download_failure_preserves_existing_welcome(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_welcome = tmp_path / "friend_welcome.txt"
    old_welcome.write_text("keep this welcome", encoding="utf-8")
    reject = AsyncMock(side_effect=RejectError)
    monkeypatch.setattr(commands, "bot_dir", lambda _bot_id: tmp_path)
    monkeypatch.setattr(commands, "download_image", AsyncMock(side_effect=RuntimeError("private failure detail")))
    monkeypatch.setattr(commands.set_friend_welcome, "reject", reject)

    message = Message([
        MessageSegment.text("new welcome"),
        MessageSegment("image", {"url": "https://example.com/welcome.png"}),
    ])
    with pytest.raises(RejectError):
        await commands.handle_friend_welcome_message(MagicMock(), private_event(message), {"bot_id": 10001})

    assert old_welcome.read_text(encoding="utf-8") == "keep this welcome"
    rejection_text = reject.await_args.args[0]
    assert "图片下载失败" in rejection_text
    assert "private failure detail" not in rejection_text


@pytest.mark.asyncio
async def test_group_welcome_saves_text_and_downloaded_image(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    old_text = tmp_path / "group_welcome.txt"
    old_text.write_text("old welcome", encoding="utf-8")
    (tmp_path / "group_welcome.jpg").write_bytes(b"old image")
    monkeypatch.setattr(commands, "group_welcome_dir", lambda _bot_id, _group_id: tmp_path)
    monkeypatch.setattr(commands, "user_is_group_admin_or_owner", AsyncMock(return_value=True))
    monkeypatch.setattr(commands, "download_image", AsyncMock(return_value=(b"new image", ".png")))
    finish = AsyncMock()
    monkeypatch.setattr(commands.set_group_welcome, "finish", finish)

    message = Message([
        MessageSegment.text("new welcome"),
        MessageSegment("image", {"url": "https://example.com/welcome.png"}),
    ])
    await commands.handle_group_welcome_message(MagicMock(), group_event(message), {"bot_id": 10001, "group_id": 30001})

    assert old_text.read_text(encoding="utf-8") == "new welcome"
    assert not (tmp_path / "group_welcome.jpg").exists()
    assert (tmp_path / "group_welcome.png").read_bytes() == b"new image"
    finish.assert_awaited_once()


@pytest.mark.asyncio
async def test_group_image_download_failure_preserves_existing_welcome(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_welcome = tmp_path / "group_welcome.txt"
    old_welcome.write_text("keep this welcome", encoding="utf-8")
    old_image = tmp_path / "group_welcome.jpg"
    old_image.write_bytes(b"keep this image")
    reject = AsyncMock(side_effect=RejectError)
    monkeypatch.setattr(commands, "group_welcome_dir", lambda _bot_id, _group_id: tmp_path)
    monkeypatch.setattr(commands, "user_is_group_admin_or_owner", AsyncMock(return_value=True))
    monkeypatch.setattr(commands, "download_image", AsyncMock(side_effect=RuntimeError("private failure detail")))
    monkeypatch.setattr(commands.set_group_welcome, "reject", reject)

    message = Message([
        MessageSegment.text("new welcome"),
        MessageSegment("image", {"url": "https://example.com/welcome.png"}),
    ])
    with pytest.raises(RejectError):
        await commands.handle_group_welcome_message(
            MagicMock(), group_event(message), {"bot_id": 10001, "group_id": 30001}
        )

    assert old_welcome.read_text(encoding="utf-8") == "keep this welcome"
    assert old_image.read_bytes() == b"keep this image"
    rejection_text = reject.await_args.args[0]
    assert "图片下载失败" in rejection_text
    assert "private failure detail" not in rejection_text


@pytest.mark.asyncio
async def test_friend_welcome_cancel_does_not_change_existing_file(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    old_welcome = tmp_path / "friend_welcome.txt"
    old_welcome.write_text("keep this welcome", encoding="utf-8")
    finish = AsyncMock()
    monkeypatch.setattr(commands, "bot_dir", lambda _bot_id: tmp_path)
    monkeypatch.setattr(commands.set_friend_welcome, "finish", finish)

    await commands.handle_friend_welcome_message(
        MagicMock(),
        private_event(Message("  CaNcEl \n")),
        {"bot_id": 10001},
    )

    finish.assert_awaited_once_with("已取消设置好友欢迎。")
    assert old_welcome.read_text(encoding="utf-8") == "keep this welcome"


@pytest.mark.asyncio
async def test_group_welcome_cancel_checks_permission_first(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    old_welcome = tmp_path / "group_welcome.txt"
    old_welcome.write_text("keep this welcome", encoding="utf-8")
    monkeypatch.setattr(commands, "user_is_group_admin_or_owner", AsyncMock(return_value=False))
    finish = AsyncMock()
    monkeypatch.setattr(commands.set_group_welcome, "finish", finish)
    monkeypatch.setattr(
        commands,
        "group_welcome_dir",
        lambda *_args: (_ for _ in ()).throw(AssertionError("cancel must not write welcome files")),
    )

    await commands.handle_group_welcome_message(
        MagicMock(),
        group_event(Message("退出")),
        {"bot_id": 10001, "group_id": 30001},
    )

    finish.assert_awaited_once_with("只有群主或群管理员可以设置本群欢迎")
    assert old_welcome.read_text(encoding="utf-8") == "keep this welcome"


@pytest.mark.asyncio
async def test_group_welcome_cancel_does_not_change_existing_file(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    old_welcome = tmp_path / "group_welcome.txt"
    old_welcome.write_text("keep this welcome", encoding="utf-8")
    monkeypatch.setattr(commands, "user_is_group_admin_or_owner", AsyncMock(return_value=True))
    finish = AsyncMock()
    monkeypatch.setattr(commands.set_group_welcome, "finish", finish)
    monkeypatch.setattr(commands, "group_welcome_dir", lambda _bot_id, _group_id: tmp_path)

    await commands.handle_group_welcome_message(
        MagicMock(),
        group_event(Message(" 退出 \n")),
        {"bot_id": 10001, "group_id": 30001},
    )

    finish.assert_awaited_once_with("已取消设置本群入群欢迎。")
    assert old_welcome.read_text(encoding="utf-8") == "keep this welcome"
