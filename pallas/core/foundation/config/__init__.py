# type: ignore
import asyncio
import os
import time
from typing import Any

from nonebot.log import logger

from pallas.core.foundation.db import (
    SingProgress,
    make_bot_config_repository,
    make_group_config_repository,
    make_user_config_repository,
)
from pallas.core.foundation.db.repository import ConfigRepository
from pallas.core.foundation.logging.throttle import log_rate_limited

KEY_JOINER = "."


class Config:
    _in_memory_cache: dict | None = None
    _repo: ConfigRepository | None = None
    _lock: asyncio.Lock | None = None

    async def _find(self, key: str) -> Any:
        document = await self._repo.get(self._document_key)
        return getattr(document, key) if document else None

    async def _find_in_memory(self, key: str) -> Any:
        async with self._lock:
            if self._document_key not in self._in_memory_cache:
                self._in_memory_cache[self._document_key] = {}
            cache = self._in_memory_cache[self._document_key]
            return cache.get(key)

    async def _update(self, key: str, value: Any) -> None:
        await self._repo.upsert_field(self._document_key, key, value)

    async def _update_in_memory(self, key: str, value: Any) -> None:
        async with self._lock:
            if self._document_key not in self._in_memory_cache:
                self._in_memory_cache[self._document_key] = {}
            cache = self._in_memory_cache[self._document_key]
            cache[key] = value

    @classmethod
    async def _update_all(cls, key: str, value: Any) -> None:
        if cls._in_memory_cache is None or cls._lock is None:
            return
        async with cls._lock:
            for document_cache in cls._in_memory_cache.values():
                for cache_key in document_cache:
                    if isinstance(cache_key, str) and cache_key.startswith(key):
                        document_cache[cache_key] = value

    def __init__(self, repo: ConfigRepository, key_id: int) -> None:
        self._document_key = key_id
        # _repo / _in_memory_cache / _lock 沿用类级挂载以兼容 _update_all
        # 以及 in-memory cache 的历史语义；每个 Config 子类一份
        self.__class__._repo = repo
        if self.__class__._in_memory_cache is None:
            self.__class__._in_memory_cache = {}
        if self.__class__._lock is None:
            self.__class__._lock = asyncio.Lock()


class BotConfig(Config):
    def __init__(self, bot_id: int, group_id: int = 0, cooldown: int = 5) -> None:
        super().__init__(repo=make_bot_config_repository(), key_id=bot_id)

        self.bot_id = bot_id
        self.group_id = group_id
        self.cooldown = cooldown

    async def security(self) -> bool:
        """
        账号是否安全
        """
        security = await self._find("security")
        return True if security else False

    async def auto_accept_friend(self) -> bool:
        """
        是否自动接受好友请求
        """
        v = await self._find("auto_accept_friend")
        return True if v else False

    async def auto_accept_group(self) -> bool:
        """
        是否自动接受入群邀请
        """
        v = await self._find("auto_accept_group")
        return True if v else False

    async def set_auto_accept_friend(self, value: bool) -> None:
        """
        设置是否自动接受好友请求
        """
        await self._update("auto_accept_friend", value)

    async def set_auto_accept_group(self, value: bool) -> None:
        """
        设置是否自动接受入群邀请
        """
        await self._update("auto_accept_group", value)

    async def is_admin_of_bot(self, user_id: int) -> bool:
        """
        是否是管理员
        """
        return await user_is_bot_admin(self.bot_id, user_id)

    async def is_cooldown(self, action_type: str) -> bool:
        """
        是否冷却完成
        """
        cd = await self._find_in_memory(f"cooldown{KEY_JOINER}{action_type}{KEY_JOINER}{self.group_id}")
        return cd + self.cooldown < time.time() if cd else True

    async def refresh_cooldown(self, action_type: str) -> None:
        """
        刷新冷却时间
        """
        await self._update_in_memory(f"cooldown{KEY_JOINER}{action_type}{KEY_JOINER}{self.group_id}", time.time())

    async def reset_cooldown(self, action_type: str) -> None:
        """
        重置冷却时间
        """
        await self._update_in_memory(f"cooldown{KEY_JOINER}{action_type}{KEY_JOINER}{self.group_id}", 0)

    async def allow_window_action(self, action_type: str, limit: int, window: float) -> bool:
        """
        时段窗口内是否允许执行；允许则记录一次，达到上限返回 False。

        用于防止短期内反复触发导致无限响应（如戳一戳）。
        """
        now = time.time()
        key = f"window{KEY_JOINER}{action_type}{KEY_JOINER}{self.group_id}"
        stamps = await self._find_in_memory(key)
        stamps = [t for t in stamps if now - t < window] if stamps else []
        if len(stamps) >= limit:
            return False
        stamps.append(now)
        await self._update_in_memory(key, stamps)
        return True

    _drink_handlers = []
    _sober_up_handlers = []

    @classmethod
    def handle_drink(cls, func):
        """
        注册喝酒回调函数
        """
        cls._drink_handlers.append(func)
        return func

    @classmethod
    def handle_sober_up(cls, func):
        """
        注册醒酒回调函数
        """
        cls._sober_up_handlers.append(func)
        return func

    async def drink(self) -> None:
        """
        喝酒功能，增加牛牛的混沌程度（bushi
        """
        value = await self.drunkenness()
        value += 1
        await self._update_in_memory(f"drunk{KEY_JOINER}{self.group_id}", value)
        for on_drink in self._drink_handlers:
            on_drink(self.bot_id, self.group_id, value)

    async def sober_up(self) -> bool:
        """
        醒酒，降低醉酒程度，返回是否完全醒酒
        """
        value = await self.drunkenness()
        value -= 1
        await self._update_in_memory(f"drunk{KEY_JOINER}{self.group_id}", value)
        if value > 0:
            return False
        for on_sober_up in self._sober_up_handlers:
            await on_sober_up(self.bot_id, self.group_id, value)
        return True

    async def fully_sober_up_now(self) -> bool:
        """
        立即醒酒
        """
        value = await self.drunkenness()
        if value <= 0:
            return False

        await self._update_in_memory(f"drunk{KEY_JOINER}{self.group_id}", 0)
        for on_sober_up in self._sober_up_handlers:
            await on_sober_up(self.bot_id, self.group_id, 0)
        return True

    async def drunkenness(self) -> int:
        """
        获取醉酒程度
        """
        value = await self._find_in_memory(f"drunk{KEY_JOINER}{self.group_id}")
        return value or 0

    @classmethod
    async def fully_sober_up(cls) -> None:
        """
        完全醒酒
        """
        await cls._update_all("drunk", 0)

    async def is_sleep(self) -> bool:
        """
        牛牛睡了么？
        """
        value = await self._find_in_memory(f"sleep{KEY_JOINER}{self.group_id}")
        return value > time.time() if value else False

    async def sleep(self, seconds: int) -> None:
        """
        牛牛睡觉
        """
        await self._update_in_memory(f"sleep{KEY_JOINER}{self.group_id}", time.time() + seconds)

    async def dream_until(self) -> float:
        """
        做梦状态结束时间戳
        """
        v = await self._find_in_memory(f"dream{KEY_JOINER}{self.group_id}")
        return float(v) if v else 0.0

    async def is_dreaming(self) -> bool:
        return await self.dream_until() > time.time()

    async def start_dream(self, duration_sec: int) -> None:
        sec = max(1, int(duration_sec))
        await self._update_in_memory(f"dream{KEY_JOINER}{self.group_id}", time.time() + sec)

    async def stop_dream(self) -> None:
        await self._update_in_memory(f"dream{KEY_JOINER}{self.group_id}", 0.0)

    async def taken_name(self) -> int | None:
        """
        返回在该群夺舍的账号
        """
        user_ids = await self._find("taken_name")
        if not user_ids:
            return None
        gid = self.group_id
        raw = user_ids.get(str(gid))
        if raw is None:
            raw = user_ids.get(gid)
        try:
            return int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    async def update_taken_name(self, user_id: int) -> None:
        """
        更新夺舍的账号（Mongo 要求 dict key 为字符串）。
        """
        user_ids = await self._find("taken_name")
        normalized: dict[str, int] = {}
        if user_ids:
            for key, value in user_ids.items():
                try:
                    normalized[str(key)] = int(value)
                except (TypeError, ValueError):
                    continue
        normalized[str(self.group_id)] = int(user_id)
        await self._update("taken_name", normalized)


async def get_bot_admins(bot_id: int) -> list[int]:
    """
    返回 BotConfig 持久化字段 admins 中的管理员 QQ 列表；无配置或为空时返回 []。
    启动期 admin_members 尚未迁移时回退到 BotConfig.admins。
    """
    from .bot_admins_cache import get_bot_admins_cached

    primary = await get_bot_admins_cached(bot_id)
    if primary:
        return primary
    # 启动窗口期尚未迁移完成，回退
    try:
        from pallas.core.foundation.db import make_admin_repository

        members = await make_admin_repository().list_members(scope="bot", bot_id=int(bot_id))
        if members:
            return sorted({int(m.user_id) for m in members})
    except Exception as e:
        log_rate_limited(logger, "warning", "config.bot_admins_fallback", "bot admins fallback load failed: {}", e)
    return primary


async def user_is_bot_admin(bot_id: int, user_id: int) -> bool:
    """
    根据 admin_members 或 BotConfig.admins 判断 user_id 是否为该 bot 账号的管理员。
    """
    if user_id in await get_bot_admins(bot_id):
        return True
    return False


async def sync_bot_admins_to_admin_members(bot_id: int, admins: list[int]) -> None:
    """把 BotConfig.admins 的最终列表同步到 admin_members（scope="bot"），并失效相关缓存。

    admin_members 是 ACL 引擎 admin_bypass 的数据真相；WebUI 直接改 BotConfig.admins
    时若不镜像，ACL 层不认新增号主。diff 出新增/删除后逐条 upsert/remove。
    查询或写入失败时抛错，让调用方感知同步未完成，避免配置与 ACL 静默不一致。
    """
    from pallas.core.foundation.db import make_admin_repository

    desired = {int(u) for u in admins if int(u) != int(bot_id)}
    admin_repo = make_admin_repository()
    current = {int(m.user_id) for m in await admin_repo.list_members(scope="bot", bot_id=int(bot_id))}
    for uid in desired - current:
        await admin_repo.upsert_member(user_id=uid, scope="bot", bot_id=int(bot_id))
    for uid in current - desired:
        await admin_repo.remove_member(user_id=uid, scope="bot", bot_id=int(bot_id))
    if desired != current:
        from pallas.api.perm import clear_acl_cache

        clear_acl_cache()


async def user_is_admin_of_any_bot(user_id: int) -> bool:
    """
    判断 user_id 是否在 admin_members（任一 scope）之中。
    """
    try:
        from pallas.core.foundation.db import make_admin_repository

        if await make_admin_repository().has_user(int(user_id)):
            return True
    except Exception as e:
        log_rate_limited(logger, "warning", "config.admin_any_bot", "admin member check failed: {}", e)
    # bootstrap 回退到现有的跨 bot 缓存（BotConfig.admins）
    from .bot_admins_cache import any_bot_admin_user_ids_cached

    try:
        return user_id in await any_bot_admin_user_ids_cached()
    except Exception as e:
        log_rate_limited(logger, "warning", "config.admin_any_bot_cache", "admin cache check failed: {}", e)
        return False


class GroupConfig(Config):
    def __init__(self, group_id: int, cooldown: int = 5) -> None:
        super().__init__(repo=make_group_config_repository(), key_id=group_id)

        self.group_id = group_id
        self.cooldown = cooldown

    async def roulette_mode(self) -> int:
        """
        获取轮盘模式

        :return: 0 踢人 1 禁言
        """
        mode = await self._find("roulette_mode")
        return mode if mode is not None else 1

    async def set_roulette_mode(self, mode: int) -> None:
        """
        设置轮盘模式

        :param mode: 0 踢人 1 禁言
        """
        await self._update("roulette_mode", mode)

    async def ban(self, operator: str | None = None, reason: str = "") -> None:
        """
        拉黑该群

        :param operator: 操作者标识（QQ 号 / webui / system:xxx），用于审计
        :param reason: 拉黑原因
        """
        await self._update("banned", True)

        if operator:
            from pallas.core.foundation.db.blacklist_audit import record_blacklist_audit

            await record_blacklist_audit(
                target_type="group",
                target_id=self.group_id,
                group_id=self.group_id,
                action="ban",
                operator=operator,
                reason=reason,
            )

    async def unban(self, operator: str | None = None, reason: str = "") -> None:
        await self._update("banned", False)

        if operator:
            from pallas.core.foundation.db.blacklist_audit import record_blacklist_audit

            await record_blacklist_audit(
                target_type="group",
                target_id=self.group_id,
                group_id=self.group_id,
                action="unban",
                operator=operator,
                reason=reason,
            )

    async def is_banned(self) -> bool:
        """
        群是否被拉黑
        """
        banned = await self._find("banned")
        return True if banned else False

    async def blocked_user_ids(self) -> list[int]:
        raw = await self._find("blocked_user_ids")
        if not raw:
            return []
        out: list[int] = []
        for x in raw:
            try:
                out.append(int(x))
            except (TypeError, ValueError):
                continue
        return sorted(set(out))

    async def set_blocked_user_ids(
        self,
        uids: list[int],
        *,
        operator: str | None = None,
        reason: str = "",
    ) -> None:
        previous = set(await self.blocked_user_ids())
        desired = {int(u) for u in uids}
        await self._update("blocked_user_ids", sorted(desired))
        if not operator:
            return

        from pallas.core.foundation.db.blacklist_audit import record_blacklist_audit

        for user_id in sorted(desired - previous):
            await record_blacklist_audit(
                target_type="group_user",
                target_id=user_id,
                group_id=self.group_id,
                action="ban",
                operator=operator,
                reason=reason,
            )
        for user_id in sorted(previous - desired):
            await record_blacklist_audit(
                target_type="group_user",
                target_id=user_id,
                group_id=self.group_id,
                action="unban",
                operator=operator,
                reason=reason,
            )

    async def add_blocked_users(
        self,
        uids: list[int],
        *,
        operator: str | None = None,
        reason: str = "",
    ) -> None:
        cur = set(await self.blocked_user_ids())
        cur.update(int(u) for u in uids)
        await self.set_blocked_user_ids(sorted(cur), operator=operator, reason=reason)

    async def remove_blocked_users(
        self,
        uids: list[int],
        *,
        operator: str | None = None,
        reason: str = "",
    ) -> None:
        rm = {int(u) for u in uids}
        await self.set_blocked_user_ids(
            [u for u in await self.blocked_user_ids() if u not in rm],
            operator=operator,
            reason=reason,
        )

    async def is_user_blocked_in_group(self, user_id: int) -> bool:
        return user_id in set(await self.blocked_user_ids())

    async def is_cooldown(self, action_type: str) -> bool:
        """
        是否冷却完成
        """
        cd = await self._find_in_memory(f"cooldown{KEY_JOINER}{action_type}")
        return cd + self.cooldown < time.time() if cd else True

    async def refresh_cooldown(self, action_type: str) -> None:
        """
        刷新冷却时间
        """
        await self._update_in_memory(f"cooldown{KEY_JOINER}{action_type}", time.time())

    async def reset_cooldown(self, action_type: str) -> None:
        """
        重置冷却时间
        """
        await self._update_in_memory(f"cooldown{KEY_JOINER}{action_type}", 0)

    async def sing_progress(self) -> SingProgress | None:
        """
        获取歌曲进度
        """
        result = await self._find("sing_progress")
        if result is None:
            return None
        if isinstance(result, dict):
            return SingProgress(**result)
        return result

    async def update_sing_progress(self, progress: SingProgress) -> None:
        """
        更新歌曲进度
        """
        await self._update("sing_progress", progress.model_dump())


class UserConfig(Config):
    def __init__(self, user_id: int) -> None:
        super().__init__(repo=make_user_config_repository(), key_id=user_id)

        self.user_id = user_id

    async def ban(self, operator: str | None = None, reason: str = "") -> None:
        """
        拉黑这个人

        :param operator: 操作者标识（QQ 号 / webui / system:xxx），用于审计
        :param reason: 拉黑原因
        """
        await self._update("banned", True)
        if operator:
            await self._update("banned_by", str(operator))
            await self._update("banned_at", int(time.time()))
            from pallas.core.foundation.db.blacklist_audit import record_blacklist_audit

            await record_blacklist_audit(
                target_type="user",
                target_id=self.user_id,
                action="ban",
                operator=operator,
                reason=reason,
            )

    async def is_banned(self) -> bool:
        """
        是否被拉黑
        """
        banned = await self._find("banned")
        return True if banned else False

    async def unban(self, operator: str | None = None, reason: str = "") -> None:
        await self._update("banned", False)
        if operator:
            await self._update("banned_by", str(operator))
            await self._update("banned_at", int(time.time()))
            from pallas.core.foundation.db.blacklist_audit import record_blacklist_audit

            await record_blacklist_audit(
                target_type="user",
                target_id=self.user_id,
                action="unban",
                operator=operator,
                reason=reason,
            )


class TaskManager:
    _tasks: dict[str, dict] = {}
    _lock: asyncio.Lock = asyncio.Lock()
    _terminal: dict[str, float] = {}

    @classmethod
    async def refresh(cls):
        from pallas.core.platform.ai_callback.task_types import MEDIA_TASK_TYPES
        from pallas.core.platform.shard.coord.ai_task_registry import ai_task_ttl_sec

        ttl = ai_task_ttl_sec()
        expired_media_ids: list[str] = []
        async with cls._lock:
            current_time = time.time()
            kept_tasks: dict[str, dict] = {}
            for task_id, task_status in cls._tasks.items():
                if task_status.get("start_time", 0) + ttl >= current_time:
                    kept_tasks[task_id] = task_status
                elif task_status.get("task_type") in MEDIA_TASK_TYPES:
                    expired_media_ids.append(task_id)
            cls._tasks = kept_tasks
            cls._terminal = {task_id: expiry for task_id, expiry in cls._terminal.items() if expiry >= current_time}
        # The local registry expiry is authoritative only when Redis is not coordinating claims.
        # Redis may still accept a callback; the observation can reconcile only on a successful claim.
        from pallas.core.platform.coord.redis_settings import coord_redis_task_required

        if expired_media_ids and not coord_redis_task_required():
            from pallas.core.platform.ai_callback.media_task_ledger import record_media_task_timed_out

            await asyncio.to_thread(record_media_task_timed_out, expired_media_ids)

    @classmethod
    def _binding(cls, task_status: dict) -> tuple[str, str, str, str, str]:
        def _s(key: str) -> str:
            value = task_status.get(key)
            return "" if value is None else str(value).strip()

        return (_s("bot_id"), _s("group_id"), _s("user_id"), _s("task_type"), _s("start_time"))

    @classmethod
    async def add_task(cls, task_id: str, task_status: dict, *, user_request: str | None = None) -> str:
        """登记任务；返回 ok / conflict / invalid。终态不复活，同绑定幂等，受保护内容变更冲突。"""
        from pallas.core.platform.shard.coord.ai_task_registry import (
            AiTaskRedisError,
            ai_task_protected_signature,
            normalize_ai_task_status,
            register_ai_task,
        )

        await cls.refresh()
        normalized = normalize_ai_task_status(task_status)
        if normalized is None:
            return "invalid"
        binding = cls._binding(normalized)
        async with cls._lock:
            if task_id in cls._terminal:
                return "conflict"
            existing = cls._tasks.get(task_id)
            if existing is not None:
                if cls._binding(existing) != binding:
                    return "conflict"
                if ai_task_protected_signature(existing) != ai_task_protected_signature(normalized):
                    return "conflict"
            else:
                cls._tasks[task_id] = normalized
        try:
            status = await asyncio.to_thread(register_ai_task, task_id, normalized)
        except AiTaskRedisError:
            async with cls._lock:
                cls._tasks.pop(task_id, None)
            raise
        if status == "conflict":
            async with cls._lock:
                cls._tasks.pop(task_id, None)
            return "conflict"
        if os.environ.get("PALLAS_BOT_ROLE", "").strip().lower() == "work":
            from pallas.core.foundation.task_body_observation import task_body_enabled
            from pallas.core.platform.ai_callback.task_registration import register_ai_task_in_bot_process

            if isinstance(user_request, str) and normalized.get("task_type") == "draw" and task_body_enabled():
                await register_ai_task_in_bot_process(task_id, normalized, user_request=user_request)
            else:
                await register_ai_task_in_bot_process(task_id, normalized)
        from pallas.core.platform.ai_callback.task_types import MEDIA_TASK_TYPES

        if normalized.get("task_type") in MEDIA_TASK_TYPES:
            from pallas.core.platform.ai_callback.media_task_ledger import record_media_task_submitted

            if user_request is not None and normalized.get("task_type") == "draw":
                await asyncio.to_thread(record_media_task_submitted, task_id, normalized, user_request=user_request)
            else:
                await asyncio.to_thread(record_media_task_submitted, task_id, normalized)
        return "ok"

    @classmethod
    async def get_task(cls, task_id: str) -> dict | None:
        await cls.refresh()
        async with cls._lock:
            if task_id in cls._terminal:
                return None
            return cls._tasks.get(task_id)

    @classmethod
    async def claim_task(cls, task_id: str) -> dict | None:
        """原子领取任务；配置要求协调时以 Redis 为唯一终态权威，不可用则报错不回退本地。"""
        from pallas.core.platform.coord.redis_settings import coord_redis_task_required
        from pallas.core.platform.shard.coord.ai_task_registry import ai_task_ttl_sec, remove_ai_task

        await cls.refresh()
        if coord_redis_task_required():
            from pallas.core.platform.shard.coord.ai_task_registry import claim_ai_task_record

            record = await asyncio.to_thread(claim_ai_task_record, task_id)
            async with cls._lock:
                cls._tasks.pop(task_id, None)
                if record is not None:
                    cls._terminal[task_id] = time.time() + ai_task_ttl_sec()
            return record
        async with cls._lock:
            if task_id in cls._terminal:
                return None
            task = cls._tasks.pop(task_id, None)
            if task is None:
                return None
            # 领取即落终态：在途期间同绑定重登记与再次领取都被拒（at-most-once）
            cls._terminal[task_id] = time.time() + ai_task_ttl_sec()
        await asyncio.to_thread(remove_ai_task, task_id)
        return task

    @classmethod
    async def remove_task(cls, task_id: str, *, failure_class: str | None = None):
        """取消任务；共享终态提交成功后才落本地终态，失败抛 AiTaskRedisError 不宣称成功。"""
        from pallas.core.platform.ai_callback.task_types import MEDIA_TASK_TYPES
        from pallas.core.platform.shard.coord.ai_task_registry import ai_task_ttl_sec, remove_ai_task

        if failure_class is not None:
            from pallas.core.platform.ai_callback.task_types import MEDIA_SUBMIT_FAILURES

            if failure_class not in MEDIA_SUBMIT_FAILURES:
                raise ValueError("invalid media submission failure")
            if os.environ.get("PALLAS_BOT_ROLE", "").strip().lower() == "work":
                from pallas.core.platform.ai_callback.task_registration import unregister_ai_task_in_bot_process

                await unregister_ai_task_in_bot_process(task_id, failure_class=failure_class)
                async with cls._lock:
                    cls._tasks.pop(task_id, None)
                    cls._terminal[task_id] = time.time() + ai_task_ttl_sec()
                return
            # A callback that has already claimed the task owns the outcome.
            task = await cls.claim_task(task_id)
            if task is not None and task.get("task_type") in MEDIA_TASK_TYPES:
                from pallas.core.platform.ai_callback.media_task_ledger import record_media_task_outcome

                await asyncio.to_thread(
                    record_media_task_outcome,
                    task_id,
                    succeeded=False,
                    task_status=task,
                    failure_class=failure_class,
                )
            return

        await cls.refresh()
        await asyncio.to_thread(remove_ai_task, task_id)
        async with cls._lock:
            already_terminal = task_id in cls._terminal
            removed = cls._tasks.pop(task_id, None)
            cls._terminal[task_id] = time.time() + ai_task_ttl_sec()
        if os.environ.get("PALLAS_BOT_ROLE", "").strip().lower() == "work":
            from pallas.core.platform.ai_callback.task_registration import unregister_ai_task_in_bot_process

            await unregister_ai_task_in_bot_process(task_id)
        if not already_terminal and (removed is None or removed.get("task_type") in MEDIA_TASK_TYPES):
            from pallas.core.platform.ai_callback.media_task_ledger import record_media_task_cancelled

            await asyncio.to_thread(record_media_task_cancelled, task_id)
