import asyncio
import operator
import random
import time

from nonebot import logger, on_message, on_notice
from nonebot.adapters import Bot, Event
from nonebot.adapters.onebot.v11 import GroupMessageEvent, NoticeEvent
from nonebot.exception import ActionFailed
from nonebot.rule import Rule
from nonebot.typing import T_State
from nonebot_plugin_alconna import message_reaction
from nonebot_plugin_apscheduler import scheduler

from pallas.api.logging import format_plugin_event
from pallas.core.foundation.logging.bridge import format_business_event
from pallas.product.llm.sender_identity import is_peer_bot

from .config import get_repeater_config

EMOJI_IDS = (
    4,
    5,
    8,
    9,
    10,
    12,
    14,
    16,
    21,
    23,
    24,
    25,
    26,
    27,
    28,
    29,
    30,
    32,
    33,
    34,
    38,
    39,
    41,
    42,
    43,
    49,
    53,
    60,
    63,
    66,
    74,
    75,
    76,
    78,
    79,
    85,
    89,
    96,
    97,
    98,
    99,
    100,
    101,
    102,
    103,
    104,
    106,
    109,
    111,
    116,
    118,
    120,
    122,
    123,
    124,
    125,
    129,
    144,
    147,
    171,
    173,
    174,
    175,
    176,
    179,
    180,
    181,
    182,
    183,
    201,
    203,
    212,
    214,
    219,
    222,
    227,
    232,
    240,
    243,
    246,
    262,
    264,
    265,
    266,
    267,
    268,
    269,
    270,
    271,
    272,
    273,
    278,
    281,
    282,
    284,
    285,
    287,
    289,
    290,
    293,
    294,
    297,
    298,
    299,
    305,
    306,
    307,
    314,
    315,
    318,
    319,
    320,
    322,
    324,
    326,
    9728,
    9749,
    9786,
    10024,
    10060,
    10068,
    127801,
    127817,
    127822,
    127827,
    127836,
    127838,
    127847,
    127866,
    127867,
    127881,
    128027,
    128046,
    128051,
    128053,
    128074,
    128076,
    128077,
    128079,
    128089,
    128102,
    128104,
    128147,
    128157,
    128164,
    128166,
    128168,
    128170,
    128235,
    128293,
    128513,
    128514,
    128516,
    128522,
    128524,
    128527,
    128530,
    128531,
    128532,
    128536,
    128538,
    128540,
    128541,
    128557,
    128560,
    128563,
)  # 官方文档就这么多


def get_random_emoji() -> str:
    emoji = str(random.choice(EMOJI_IDS))
    _maybe_register_emoji_fit(emoji)
    return emoji


def _maybe_register_emoji_fit(emoji_code: str) -> None:
    try:
        from pallas.product.llm.config import get_llm_config
        from pallas.product.llm.sticker_fit import StickerFitStore, upsert_sticker_candidate

        if not bool(get_llm_config().llm_sticker_fit_enabled):
            return
        store = StickerFitStore()
        upsert_sticker_candidate(
            store,
            sticker_id=f"face:{emoji_code}",
            tags=[str(emoji_code), "reaction"],
            persona_fit=True,
        )
    except Exception:
        logger.debug("Sticker fit registration skipped for emoji [{}]", emoji_code)


def _maybe_feedback_emoji_fit(emoji_code: str, *, score: int) -> None:
    try:
        from pallas.product.llm.config import get_llm_config
        from pallas.product.llm.sticker_fit import StickerFitStore, record_sticker_feedback

        if not bool(get_llm_config().llm_sticker_fit_enabled):
            return
        record_sticker_feedback(StickerFitStore(), sticker_id=f"face:{emoji_code}", score=score)
    except Exception:
        logger.debug("Sticker fit feedback skipped for emoji [{}]", emoji_code)


sent_reactions: dict[str, dict[int, float]] = {}
_auto_reaction_tasks: dict[tuple[str, int], asyncio.Task[None]] = {}
last_cleanup_time = 0
plugin_config = get_repeater_config()
AUTO_REACTION_TIMEOUT_S = 3.0
AUTO_REACTION_MAX_PENDING = 64


def should_trigger_reaction() -> bool:
    return random.random() < plugin_config.reaction_probability


def has_sent_reaction(bot_id: str, message_id: int) -> bool:
    if bot_id not in sent_reactions:
        sent_reactions[bot_id] = {}
    return message_id in sent_reactions[bot_id]


SENT_REACTIONS_MAX_SIZE = 10000


def mark_reaction_sent(bot_id: str, message_id: int):
    if bot_id not in sent_reactions:
        sent_reactions[bot_id] = {}
    sent_reactions[bot_id][message_id] = time.time()
    if len(sent_reactions[bot_id]) > SENT_REACTIONS_MAX_SIZE:
        sorted_items = sorted(sent_reactions[bot_id].items(), key=operator.itemgetter(1))
        sent_reactions[bot_id] = dict(sorted_items[len(sorted_items) // 2 :])


async def onebot_app_name(bot: Bot) -> str:
    """协议端 ``get_version_info.app_name``；失败返回空串。"""
    try:
        info = await bot.get_version_info()  # type: ignore[attr-defined]
    except Exception:
        return ""
    if not isinstance(info, dict):
        return ""
    return str(info.get("app_name") or "").strip()


async def send_msg_emoji_like(bot: Bot, message_id: int, emoji_code: str, *, delete: bool = False) -> None:
    """NapCat / SnowLuma 等支持的 ``set_msg_emoji_like``。"""
    await bot.call_api(  # type: ignore[attr-defined]
        "set_msg_emoji_like",
        message_id=int(message_id),
        emoji_id=str(emoji_code),
        set=not delete,
    )


async def send_reaction(bot: Bot, event: Event, emoji_code: str) -> None:
    bot_id = str(bot.self_id)
    message_id = event.message_id  # type: ignore[attr-defined]
    group_id = getattr(event, "group_id", "unknown")

    if has_sent_reaction(bot_id, message_id):
        logger.debug(format_business_event("表情回应", "已跳过", bot=bot_id, group=group_id, message_id=message_id))
        return

    mark_reaction_sent(bot_id, message_id)
    try:
        # Uniseg 仅识别 NapCat/LLOneBot/Lagrange/ws-plugin；SnowLuma 会 WARNING 且不发送。
        app_name = await onebot_app_name(bot)
        if app_name in {"SnowLuma", "NapCat.Onebot", "LLOneBot"}:
            await send_msg_emoji_like(bot, int(message_id), emoji_code)
        else:
            await message_reaction(emoji_code, str(message_id), event, bot, delete=False)
        _maybe_feedback_emoji_fit(emoji_code, score=3)
        logger.info(
            format_plugin_event(
                "reaction",
                f"Bot [{bot_id}] reacted to message [{message_id}] in group [{group_id}] with emoji [{emoji_code}]",
            )
        )
    except asyncio.CancelledError:
        sent_reactions.get(bot_id, {}).pop(message_id, None)
        raise
    except ActionFailed as e:
        sent_reactions.get(bot_id, {}).pop(message_id, None)
        logger.debug(
            format_business_event(
                "表情回应",
                "发送失败",
                bot=bot_id,
                group=group_id,
                message_id=message_id,
                emoji=emoji_code,
                error=type(e).__name__,
            ),
            exc_info=True,
        )
        raise
    except Exception as e:
        sent_reactions.get(bot_id, {}).pop(message_id, None)
        logger.debug(
            format_business_event(
                "表情回应",
                "发送失败",
                bot=bot_id,
                group=group_id,
                message_id=message_id,
                emoji=emoji_code,
                error=type(e).__name__,
            ),
            exc_info=True,
        )
        raise


async def run_auto_reaction_send(
    bot: Bot,
    event: Event,
    emoji_code: str,
    *,
    timeout_s: float = AUTO_REACTION_TIMEOUT_S,
) -> None:
    bot_id = str(bot.self_id)
    message_id = event.message_id  # type: ignore[attr-defined]
    try:
        await asyncio.wait_for(send_reaction(bot, event, emoji_code), timeout=timeout_s)
    except TimeoutError:
        logger.debug(
            format_business_event(
                "表情回应",
                "已超时",
                bot=bot_id,
                group=getattr(event, "group_id", "unknown"),
                message_id=message_id,
                timeout=timeout_s,
            )
        )
    except Exception:
        pass


def dispatch_auto_reaction_send(bot: Bot, event: Event, emoji_code: str) -> bool:
    key = (str(bot.self_id), event.message_id)  # type: ignore[attr-defined]
    if key in _auto_reaction_tasks or has_sent_reaction(*key):
        return False
    if len(_auto_reaction_tasks) >= AUTO_REACTION_MAX_PENDING:
        logger.debug(
            format_business_event(
                "自动表情回应",
                "已跳过",
                bot=bot.self_id,
                group=getattr(event, "group_id", "unknown"),
                message_id=getattr(event, "message_id", "unknown"),
                pending=len(_auto_reaction_tasks),
                limit=AUTO_REACTION_MAX_PENDING,
            )
        )
        return False

    task = asyncio.create_task(
        run_auto_reaction_send(bot, event, emoji_code),
        name=f"repeater_auto_reaction_{bot.self_id}_{event.message_id}",  # type: ignore[attr-defined]
    )
    _auto_reaction_tasks[key] = task
    task.add_done_callback(lambda _: _auto_reaction_tasks.pop(key, None))
    return True


async def reaction_enabled(bot: Bot, event: Event, state: T_State) -> bool:
    return plugin_config.enable_reaction


# TODO: 预留的子功能开关工厂函数，待集成使用
async def subfeature_enabled(flag_name: str):
    async def _enabled_check(bot: Bot, event: Event, state: T_State) -> bool:
        return getattr(plugin_config, flag_name, True)

    return _enabled_check


reaction_msg = on_message(
    rule=Rule(reaction_enabled) & Rule(lambda bot, event, state: random.random() < plugin_config.reaction_probability),
    priority=16,
)


@reaction_msg.handle()
async def handle_reaction(bot: Bot, event: GroupMessageEvent):
    """对所有消息，满足概率回应表情"""
    if not plugin_config.enable_probability_reaction:
        logger.debug(
            "[Reaction] Probability reaction is disabled",
            extra={"bot_id": str(bot.self_id)},
        )
        return

    emoji_code = get_random_emoji()

    try:
        await send_reaction(bot, event, emoji_code)
    except ActionFailed:
        pass


async def has_face(bot: Bot, event: GroupMessageEvent, state: T_State) -> bool:
    return any(seg.type == "face" for seg in event.message)


reaction_msg_with_face = on_message(
    rule=Rule(reaction_enabled) & Rule(has_face),
    priority=15,
)


@reaction_msg_with_face.handle()
async def handle_reaction_with_face(bot: Bot, event: GroupMessageEvent):
    """对话里带表情的回应"""
    if not plugin_config.enable_face_reaction:
        logger.debug("[Reaction] Face reaction is disabled", extra={"bot_id": str(bot.self_id)})
        return

    emoji_code = get_random_emoji()

    try:
        await send_reaction(bot, event, emoji_code)
    except ActionFailed:
        pass


def _check_reaction_event(event: NoticeEvent) -> bool:
    if event.notice_type == "reaction" and getattr(event, "sub_type", None) == "add":
        operator_id = getattr(event, "operator_id", None)
    elif event.notice_type == "group_msg_emoji_like":
        operator_id = getattr(event, "user_id", None)
    else:
        return False
    return str(operator_id) != str(event.self_id) and not is_peer_bot(operator_id)


def reaction_code(event: NoticeEvent) -> str:
    likes = getattr(event, "likes", None)
    if isinstance(likes, list) and likes:
        code = likes[0].get("emoji_id") if isinstance(likes[0], dict) else None
    else:
        code = getattr(event, "code", None)
    return str(code).strip() if type(code) in (str, int) else ""


def accepts_reaction(event: NoticeEvent) -> bool:
    message_id = getattr(event, "message_id", None)
    bot_id = str(event.self_id)
    return (
        plugin_config.enable_auto_reply_on_reaction
        and message_id is not None
        and message_id not in sent_reactions.get(bot_id, {})
        and (bot_id, message_id) not in _auto_reaction_tasks
        and bool(reaction_code(event))
        and _check_reaction_event(event)
    )


auto_reaction_add = on_notice(
    rule=Rule(_check_reaction_event),
)
auto_reaction_add.__pallas_notice_types__ = ("reaction", "group_msg_emoji_like")
auto_reaction_add.__pallas_event_prefilter__ = staticmethod(accepts_reaction)


@auto_reaction_add.handle()
async def handle_auto_reaction(bot: Bot, event: NoticeEvent, state: T_State):
    """跟着别人回应"""
    bot_id = str(bot.self_id)
    if not plugin_config.enable_auto_reply_on_reaction:
        logger.debug(f"[Reaction] Bot {bot_id} auto reply on reaction is disabled")
        return
    message_id = event.message_id  # type: ignore[attr-defined]
    emoji_code = reaction_code(event)

    if not emoji_code:
        logger.debug(f"[Reaction] No valid emoji found in event for message {message_id}")
        return
    reply_emoji = str(emoji_code) if plugin_config.reply_with_same_emoji else get_random_emoji()

    if has_sent_reaction(bot_id, message_id):
        logger.debug(
            format_business_event(
                "表情回应",
                "已跳过",
                bot=bot_id,
                group=event.group_id,  # type: ignore[attr-defined]
                message_id=message_id,
            )
        )
        return

    logger.debug(
        f"[Reaction] Bot {bot_id} dispatching auto reply emoji {reply_emoji} "
        f"for message {message_id} in group {event.group_id}"  # type: ignore[attr-defined]
    )
    dispatch_auto_reaction_send(bot, event, reply_emoji)


@scheduler.scheduled_job("cron", hour=1)
def cleanup_expired_records():
    global last_cleanup_time
    current_time = time.time()

    for bot_id in list(sent_reactions.keys()):
        sent_reactions[bot_id] = {
            msg_id: timestamp for msg_id, timestamp in sent_reactions[bot_id].items() if current_time - timestamp < 3600
        }
        if not sent_reactions[bot_id]:
            del sent_reactions[bot_id]

    last_cleanup_time = current_time
    logger.debug(
        f"[Reaction] Cleanup completed. Total reactions cached: {sum(len(r) for r in sent_reactions.values())}"
    )
