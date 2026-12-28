"""Tests for BanManager class extracted from Chat.

This test file focuses on testing the BanManager class methods independently.
"""

from collections import defaultdict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.mark.asyncio
async def test_ban_with_reply_dict():
    """
    Test BanManager.ban() with reply_dict parameter.
    Verify that ban is applied via context_repo.append_ban.
    """
    from packages.repeater.ban_manager import BanManager

    group_id = 10001
    bot_id = 20001
    reply_dict = defaultdict(lambda: defaultdict(list))
    reply_dict[group_id][bot_id] = [
        {
            "time": 100,
            "pre_raw_message": "test input",
            "pre_keywords": "test_input_key",
            "reply": "test output",
            "reply_keywords": "test_output_key",
        }
    ]

    BanManager._blacklist_answer.clear()
    BanManager._blacklist_answer_reserve.clear()

    try:
        with patch(
            "packages.repeater.ban_manager.context_repo.append_ban",
            new_callable=AsyncMock,
        ) as mock_append:
            result = await BanManager.ban(group_id, bot_id, "test output", "test reason", reply_dict)

        assert result is True
        assert mock_append.call_count == 1
        pre_kw, ban_obj = mock_append.call_args.args
        assert pre_kw == "test_input_key"
        assert ban_obj.keywords == "test_output_key"
        assert ban_obj.group_id == group_id
        assert ban_obj.reason == "test reason"
        assert "test_output_key" in BanManager._blacklist_answer_reserve[group_id]
    finally:
        BanManager._blacklist_answer.clear()
        BanManager._blacklist_answer_reserve.clear()


@pytest.mark.asyncio
async def test_find_ban_keywords_aggregation():
    """
    Test BanManager.find_ban_keywords() aggregates group-specific and global bans.
    Verify that it correctly combines blacklist from multiple sources.
    """
    from packages.repeater.ban_manager import BanManager
    from pallas.core.foundation.db import Ban

    group_id = 10002

    # Clean state
    BanManager._blacklist_answer.clear()
    BanManager._blacklist_answer_reserve.clear()

    try:
        # Setup blacklist data
        BanManager._blacklist_answer[BanManager.BLACKLIST_FLAG] = {"global_ban_1", "global_ban_2"}
        BanManager._blacklist_answer[group_id] = {"group_ban_1", "group_ban_2"}

        # Create a Context with cross-group bans
        mock_context = MagicMock()
        mock_context.ban = [
            Ban(keywords="context_ban_1", group_id=group_id, reason="test", time=1000),
            Ban(keywords="context_ban_2", group_id=99999, reason="test", time=1001),  # different group
            Ban(keywords="context_ban_2", group_id=88888, reason="test", time=1002),  # same keyword, another group
        ]

        # Call find_ban_keywords
        result = await BanManager.find_ban_keywords(context=mock_context, group_id=group_id)

        # Verify result
        assert "global_ban_1" in result
        assert "global_ban_2" in result
        assert "group_ban_1" in result
        assert "group_ban_2" in result
        assert "context_ban_1" in result
        assert "context_ban_2" in result  # Should be included due to cross-group threshold

        print("✓ BanManager.find_ban_keywords() correctly aggregates bans from multiple sources")
    finally:
        # Cleanup
        BanManager._blacklist_answer.clear()
        BanManager._blacklist_answer_reserve.clear()


@pytest.mark.asyncio
async def test_find_ban_keywords_no_context():
    """
    Test BanManager.find_ban_keywords() with None context.
    Should only return global and group-specific bans.
    """
    from packages.repeater.ban_manager import BanManager

    group_id = 10003

    # Clean state
    BanManager._blacklist_answer.clear()

    try:
        # Setup blacklist data
        BanManager._blacklist_answer[BanManager.BLACKLIST_FLAG] = {"global_ban"}
        BanManager._blacklist_answer[group_id] = {"group_ban"}

        # Call with None context
        result = await BanManager.find_ban_keywords(context=None, group_id=group_id)

        # Verify result
        assert "global_ban" in result
        assert "group_ban" in result
        assert len(result) == 2

        print("✓ BanManager.find_ban_keywords() works correctly with None context")
    finally:
        # Cleanup
        BanManager._blacklist_answer.clear()


@pytest.mark.asyncio
async def test_update_global_blacklist():
    """
    Test BanManager.update_global_blacklist() creates global bans when threshold is met.
    Verify that keywords banned in multiple groups become global bans.
    """
    from packages.repeater.ban_manager import BanManager

    # Clean state
    BanManager._blacklist_answer.clear()
    BanManager._blacklist_answer_reserve.clear()

    try:
        # Setup: Multiple groups with same banned keyword
        BanManager._blacklist_answer[10001] = {"shared_ban", "unique_ban_1"}
        BanManager._blacklist_answer[10002] = {"shared_ban", "unique_ban_2"}

        # Mock _select_blacklist to do nothing (we're testing the aggregation logic)
        with patch.object(BanManager, "_select_blacklist", new_callable=AsyncMock):
            await BanManager.update_global_blacklist()

        # Verify global blacklist was updated
        assert "shared_ban" in BanManager._blacklist_answer[BanManager.BLACKLIST_FLAG]
        assert "unique_ban_1" not in BanManager._blacklist_answer[BanManager.BLACKLIST_FLAG]
        assert "unique_ban_2" not in BanManager._blacklist_answer[BanManager.BLACKLIST_FLAG]

        print("✓ BanManager.update_global_blacklist() correctly creates global bans at threshold")
    finally:
        # Cleanup
        BanManager._blacklist_answer.clear()
        BanManager._blacklist_answer_reserve.clear()


@pytest.mark.asyncio
async def test_ban_second_offense():
    """
    Test that second ban offense moves keyword from reserve to active blacklist.
    """
    from packages.repeater.ban_manager import BanManager

    group_id = 10004
    bot_id = 20004
    reply_dict = defaultdict(lambda: defaultdict(list))
    reply_dict[group_id][bot_id] = [
        {
            "time": 100,
            "pre_raw_message": "test",
            "pre_keywords": "test_key",
            "reply": "bad_reply",
            "reply_keywords": "bad_keywords",
        }
    ]

    # Clean state
    BanManager._blacklist_answer.clear()
    BanManager._blacklist_answer_reserve.clear()

    try:
        with patch(
            "packages.repeater.ban_manager.context_repo.append_ban",
            new_callable=AsyncMock,
        ):
            await BanManager.ban(group_id, bot_id, "bad_reply", "first offense", reply_dict)

        assert "bad_keywords" in BanManager._blacklist_answer_reserve[group_id]
        assert "bad_keywords" not in BanManager._blacklist_answer[group_id]

        reply_dict[group_id][bot_id].append({
            "time": 200,
            "pre_raw_message": "test2",
            "pre_keywords": "test_key2",
            "reply": "bad_reply_again",
            "reply_keywords": "bad_keywords",  # same keywords
        })

        with patch(
            "packages.repeater.ban_manager.context_repo.append_ban",
            new_callable=AsyncMock,
        ):
            await BanManager.ban(group_id, bot_id, "bad_reply_again", "second offense", reply_dict)

        assert "bad_keywords" in BanManager._blacklist_answer[group_id]
    finally:
        # Cleanup
        BanManager._blacklist_answer.clear()
        BanManager._blacklist_answer_reserve.clear()


@pytest.mark.asyncio
async def test_ban_falls_back_when_reply_cache_missing():
    from packages.repeater.ban_manager import BanManager

    group_id = 733291779
    bot_id = 2927116873
    reply_dict = defaultdict(lambda: defaultdict(list))

    BanManager._blacklist_answer.clear()
    BanManager._blacklist_answer_reserve.clear()

    try:
        with (
            patch.object(
                BanManager,
                "find_ban_reply_fallback",
                new=AsyncMock(
                    return_value={
                        "pre_keywords": "leave_notice_pre_kw",
                        "reply_keywords": "leave_notice_reply_kw",
                    }
                ),
            ) as mock_fallback,
            patch(
                "packages.repeater.ban_manager.context_repo.append_ban",
                new_callable=AsyncMock,
            ) as mock_append,
        ):
            result = await BanManager.ban(
                group_id,
                bot_id,
                "群友耀.原星(1101088091)退群了!",
                "3023094357",
                reply_dict,
            )

        assert result is True
        mock_fallback.assert_awaited_once_with(group_id, "群友耀.原星(1101088091)退群了!")
        pre_kw, ban_obj = mock_append.call_args.args
        assert pre_kw == "leave_notice_pre_kw"
        assert ban_obj.keywords == "leave_notice_reply_kw"
        assert "leave_notice_reply_kw" in BanManager._blacklist_answer_reserve[group_id]
    finally:
        BanManager._blacklist_answer.clear()
        BanManager._blacklist_answer_reserve.clear()


@pytest.mark.asyncio
async def test_select_blacklist():
    """
    Test BanManager._select_blacklist() loads data from database.
    """
    from packages.repeater.ban_manager import BanManager

    # Clean state
    BanManager._blacklist_answer.clear()
    BanManager._blacklist_answer_reserve.clear()

    try:
        # Mock database data
        mock_blacklist_items = [
            MagicMock(group_id=10001, answers=["ban1", "ban2"], answers_reserve=["reserve1"]),
            MagicMock(group_id=10002, answers=["ban3"], answers_reserve=["reserve2", "reserve3"]),
        ]

        with patch(
            "packages.repeater.ban_manager.blacklist_repo.find_all",
            new_callable=AsyncMock,
            return_value=mock_blacklist_items,
        ):
            await BanManager._select_blacklist()

        # Verify data was loaded
        assert "ban1" in BanManager._blacklist_answer[10001]
        assert "ban2" in BanManager._blacklist_answer[10001]
        assert "reserve1" in BanManager._blacklist_answer_reserve[10001]
        assert "ban3" in BanManager._blacklist_answer[10002]
        assert "reserve2" in BanManager._blacklist_answer_reserve[10002]
        assert "reserve3" in BanManager._blacklist_answer_reserve[10002]

        print("✓ BanManager._select_blacklist() correctly loads database data")
    finally:
        # Cleanup
        BanManager._blacklist_answer.clear()
        BanManager._blacklist_answer_reserve.clear()


def test_image_ban_matches_delivery_or_file_only():
    from packages.repeater.ban_manager import BanManager

    first = {"reply": "[CQ:image,file=ABC.jpg,url=old]", "message_id": -4}
    last = {"reply": "[CQ:image,file=other.jpg]", "message_id": 5}
    history = {2: {1: [first, last]}}
    assert BanManager.find_ban_reply(2, 1, "[CQ:image,url=new,file=abc.jpg]", history) is first
    assert BanManager.find_ban_reply(2, 1, "[CQ:image,file=unknown.jpg]", history) is None
    assert BanManager.find_ban_reply(2, 1, last["reply"], history, -4) is first
    mixed = {"reply": "说明[CQ:image,file=ABC.jpg,url=old][CQ:face,id=1]"}
    history[2][1].append(mixed)
    image = "[CQ:image,file=abc.jpg]"
    assert BanManager.find_ban_reply(2, 1, image, history) is first
    assert BanManager.find_ban_reply(2, 1, f" 说明{image}[CQ:face,id=1]", history) is mixed
    assert BanManager.find_ban_reply(2, 1, f"其他{image}[CQ:face,id=1]", history) is None
    assert BanManager.find_ban_reply(2, 1, f"说明{image}[CQ:face,id=2]", history) is None


@pytest.mark.asyncio
async def test_conflicting_delivery_id_blocks_database_text_match():
    from packages.repeater.ban_manager import BanManager

    history = {2: {1: [{"reply": "好的", "message_id": 7}]}}
    with patch.object(BanManager, "find_ban_reply_fallback", new_callable=AsyncMock) as fallback:
        fallback.return_value = None
        assert not await BanManager.ban(2, 1, "好的", "admin", history, 8)
        fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_ban_searches_other_bot_reply_cache():
    from packages.repeater.ban_manager import BanManager

    group_id = 90002
    primary_bot = 80002
    other_bot = 80003
    reply_dict = defaultdict(lambda: defaultdict(list))
    reply_dict[group_id][other_bot] = [
        {
            "time": 100,
            "pre_raw_message": "trigger",
            "pre_keywords": "trigger_kw",
            "reply": "bad line",
            "reply_keywords": "bad_kw",
        }
    ]

    BanManager._blacklist_answer.clear()
    BanManager._blacklist_answer_reserve.clear()

    try:
        with patch(
            "packages.repeater.ban_manager.context_repo.append_ban",
            new_callable=AsyncMock,
        ) as mock_append:
            result = await BanManager.ban(group_id, primary_bot, "bad line", "test", reply_dict)

        assert result is True
        assert mock_append.call_count == 1
        pre_kw, ban_obj = mock_append.call_args.args
        assert pre_kw == "trigger_kw"
        assert ban_obj.keywords == "bad_kw"
    finally:
        BanManager._blacklist_answer.clear()
        BanManager._blacklist_answer_reserve.clear()
