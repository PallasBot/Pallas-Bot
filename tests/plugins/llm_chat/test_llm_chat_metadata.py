from nonebot.adapters.onebot.v11 import Message, PrivateMessageEvent

from packages.llm_chat import __plugin_meta__


def test_llm_status_menu_is_superuser_only_help():
    menu = __plugin_meta__.extra.get("menu_data") or []
    status_item = next(item for item in menu if item.get("command_permission") == "llm_chat.status")
    assert status_item.get("help_audience") == "superuser"


def test_llm_sticker_test_menu_is_superuser_only_help():
    menu = __plugin_meta__.extra.get("menu_data") or []
    items = [item for item in menu if item.get("command_permission") == "llm_chat.sticker_test"]

    assert [item.get("trigger_condition") for item in items] == ["牛牛测试缓存表情", "牛牛测试LLM表情 + 待匹配文本"]
    assert all(item.get("help_audience") == "superuser" for item in items)


def test_llm_chat_plugin_is_user_facing_help():
    audience = str(__plugin_meta__.extra.get("help_audience") or "user").strip().lower()
    assert audience not in {"superuser", "maintainer"}


def test_user_menu_items_cover_chat_clear_and_drunk():
    menu = __plugin_meta__.extra.get("menu_data") or []
    user_items = [
        item
        for item in menu
        if str(item.get("help_audience") or "user").strip().lower() not in {"superuser", "maintainer"}
    ]
    funcs = {item.get("func") for item in user_items}
    assert "智能对话" in funcs
    assert "酒后聊天" in funcs
    assert "清空和牛牛的记录" in funcs
    assert "LLM 状态" not in funcs
    assert "换模型" not in funcs
    assert "卸模型" not in funcs


def test_clear_memory_knowledge_scope_is_per_user_and_current_turn():
    sources = __plugin_meta__.extra["knowledge_sources"]
    content = next(
        chunk["content"] for source in sources for chunk in source["chunks"] if chunk["title"] == "清空本轮记录"
    )

    assert "清空你与本群牛牛的这一轮对话记录" in content


def test_drunk_chat_menu_item_present():
    menu = __plugin_meta__.extra.get("menu_data") or []
    drunk = next(item for item in menu if item.get("func") == "酒后聊天")
    assert drunk.get("command_permission") == "llm_chat.chat"
    assert "醉酒" in str(drunk.get("trigger_condition") or "")


def test_llm_chat_rule_rejects_private_message(monkeypatch):
    from packages.llm_chat.chat_message import llm_chat_rule

    monkeypatch.setattr("packages.llm_chat.chat_message.is_llm_chat_service_enabled", lambda: True)
    event = PrivateMessageEvent(
        time=1,
        self_id=11,
        post_type="message",
        message_type="private",
        sub_type="friend",
        message_id=1,
        user_id=22,
        message=Message("牛牛"),
        raw_message="牛牛",
        font=0,
        sender={"user_id": 22},
        to_me=True,
    )

    assert llm_chat_rule(event) is False
