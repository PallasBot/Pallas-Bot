from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from pallas.core.foundation.db.modules import (
        AdminMember,
        Answer,
        Ban,
        BlackList,
        Context,
        ImageCache,
        Message,
        PallasACL,
    )


@runtime_checkable
class AclDecisionLike(Protocol):
    allow: bool
    priority: int
    source: str


@dataclass(frozen=True, slots=True)
class ImageCachePrunePolicy:
    single_use_before: int
    absolute_before: int
    max_blob_bytes: int
    batch_size: int = 1000


@dataclass(frozen=True, slots=True)
class ImageCachePruneResult:
    deleted_rows: int
    deleted_blob_bytes: int
    remaining_blob_bytes: int


@runtime_checkable
class ContextRepository(Protocol):
    async def find_by_keywords(self, keywords: str) -> Context | None:
        """根据 keywords 查找 Context 文档"""
        ...

    async def context_exists_by_keywords(self, keywords: str) -> bool:
        """keywords 是否存在，避免全量加载。"""
        ...

    async def save(self, context: Context) -> None:
        """覆盖写 Context；新业务优先细粒度 API。"""
        ...

    async def insert(self, context: Context) -> None:
        """插入新的 Context 文档"""
        ...

    async def delete_expired(self, expiration: int, threshold: int) -> None:
        """删除过期且 trigger_count 低于阈值的 Context 文档"""
        ...

    async def prune_answers(self, trigger_threshold: int, expiration: int, clear_time: int) -> None:
        """清理高频或久未清理语料中过期且仅出现一次的回答，更新清理时间。"""
        ...

    async def upsert_answer(
        self,
        keywords: str,
        group_id: int,
        answer_keywords: str,
        answer_time: int,
        message: str,
        append_on_existing: bool,
    ) -> None:
        """原子 upsert Answer 并递增 Context.trigger_count；Context 须已存在。"""
        ...

    async def replace_answers(self, keywords: str, answers: list[Answer], clear_time: int) -> None:
        """替换 Context.answers 并更新 clear_time。"""
        ...

    async def append_ban(self, keywords: str, ban: Ban) -> None:
        """追加 Ban；Context 不存在则 no-op。"""
        ...

    async def find_ban_reply_target(self, group_id: int, reply_message: str) -> tuple[str, str] | None:
        """按群号与 reply 原文反查 pre/reply keywords。"""
        ...

    async def list_answers_for_group_since(
        self, group_id: int, cutoff_time: int, *, limit: int | None = None
    ) -> list[Answer]:
        """列出指定群在 cutoff_time 之后的 Answer 样本，供画像/统计使用。"""
        ...


class ContextRepositoryExistenceMixin:
    """为已有 find_by_keywords 的仓储提供 exists 默认实现。"""

    async def context_exists_by_keywords(self, keywords: str) -> bool:
        return (await self.find_by_keywords(keywords)) is not None


@runtime_checkable
class MessageRepository(Protocol):
    async def bulk_insert(self, messages: list[Message]) -> None:
        """批量插入 Message 文档"""
        ...

    async def find_recent_in_group(
        self,
        group_id: int,
        *,
        before_time: int | None = None,
        before_message_id: int | None = None,
        user_id: int | None = None,
        limit: int = 8,
    ) -> list[Message]:
        """群内近期消息，按 (time, message_id) 升序。

        ``before_message_id`` 与 ``before_time`` 构成复合边界：
        ``(time, message_id) < (before_time, before_message_id)``，
        供秒级时间游标翻页时不漏同秒消息；仅传 ``before_time`` 时
        保持 ``time < before_time`` 的历史语义。
        """
        ...

    async def find_recent_distinct_in_group(
        self,
        group_id: int,
        *,
        before_time: int | None = None,
        before_message_id: int | None = None,
        since_time: int | None = None,
        user_id: int | None = None,
        limit: int = 128,
    ) -> list[Message]:
        """按消息 ID 去重，返回时间升序的近期群消息。"""
        ...

    async def find_by_message_ids(self, group_id: int, message_ids: list[int]) -> list[Message]:
        """按群内 message_id 集合查消息（用于解析被引用/回复的消息内容）。"""
        ...

    async def list_group_messages_after(
        self,
        group_id: int,
        *,
        after_time: int,
        after_message_id: int | None = None,
        limit: int = 2000,
    ) -> list[Message]:
        """群内 (time, message_id) 复合边界之后的消息，升序。

        ``(time, message_id) > (after_time, after_message_id)``；仅传
        ``after_time`` 时为 ``time > after_time``。供游标式增量扫描消费。
        """
        ...

    async def list_recent_group_ids_for_bot(
        self,
        bot_id: int,
        *,
        since_time: int,
        limit: int = 128,
    ) -> list[int]:
        """since_time 后有发言的群号列表。"""
        ...

    async def list_recent_bot_ids_for_group(
        self,
        group_id: int,
        *,
        since_time: int,
        limit: int = 32,
    ) -> list[int]:
        """since_time 后有发言的 bot 列表。"""
        ...


@runtime_checkable
class BlackListRepository(Protocol):
    async def find_all(self) -> list[BlackList]:
        """获取所有 BlackList 文档"""
        ...

    async def upsert_answers(self, group_id: int, answers: list[str]) -> None:
        """更新或插入指定群的 answers 黑名单"""
        ...

    async def upsert_answers_reserve(self, group_id: int, answers: list[str]) -> None:
        """更新或插入指定群的 answers_reserve 候选黑名单"""
        ...

    async def upsert_many_blacklist(self, entries: list[BlackList]) -> None:
        """一次事务批量 upsert 多群黑名单（answers + answers_reserve）。"""
        ...


@runtime_checkable
class ConfigRepository(Protocol):
    """
    通用配置 Repository。
    供 BotConfig / GroupConfig / UserConfig / help plugin_manager 使用。
    """

    async def get(self, key_id: int, *, ignore_cache: bool = False) -> Any | None:
        """根据主键 id 获取配置文档，返回 None 表示不存在。"""
        ...

    async def list_all(self) -> list[Any]:
        """列出全部配置文档，供启动预热等低频批处理使用。"""
        ...

    async def get_or_create(self, key_id: int, **defaults: Any) -> tuple[Any, bool]:
        """
        获取配置文档，若不存在则用 defaults 创建新文档。
        返回 (document, created)。
        """
        ...

    async def upsert_field(self, key_id: int, field: str, value: Any) -> None:
        """
        更新/插入指定主键文档的单个字段。不存在则新建文档。
        不做 diff，直接 $set。
        """
        ...

    async def upsert_fields(self, key_id: int, fields: dict[str, Any]) -> None:
        """
        批量更新/插入多个字段，一次原子 $set。不存在则新建文档。
        """
        ...

    async def invalidate_cache(self) -> None:
        """
        失效 Repository 级缓存。
        默认实现为空。
        """
        ...


@runtime_checkable
class StickerLibraryRepository(Protocol):
    async def get(self, content_hash: str) -> dict[str, Any] | None: ...

    async def list_all(self) -> list[dict[str, Any]]: ...

    async def upsert(self, record: dict[str, Any]) -> dict[str, Any]: ...

    async def update_label(self, content_hash: str, label_json: dict[str, Any] | None) -> bool: ...

    async def mark_used(
        self,
        content_hash: str,
        *,
        group_id: int = 0,
        user_id: int = 0,
        now: int = 0,
    ) -> bool: ...

    async def remove(self, content_hash: str) -> bool: ...

    async def count(self) -> int: ...


@runtime_checkable
class ImageCacheRepository(Protocol):
    async def content_hashes_by_cq_codes(self, cq_codes: list[str]) -> dict[str, str]: ...

    async def find_by_cq_code(self, cq_code: str) -> ImageCache | None:
        """根据 CQ code 查找图片缓存"""
        ...

    async def find_by_content_hash(self, content_hash: str) -> ImageCache | None: ...

    async def find_by_url(self, url: str) -> ImageCache | None:
        """按 URL 在完整 CQ 字符串中查找图片缓存。

        ``url`` 需已用 ``html.escape(url, quote=False)`` 转义，以匹配存储的
        ``cq_code``（内部 URL 是 HTML entity 形态）。返回最近一条带 blob 的缓存。
        """
        ...

    async def bind_content_hash(self, cq_code: str, content_hash: str) -> None: ...

    async def find_latest_with_blob(self) -> ImageCache | None:
        """查找最近一条带图片二进制内容的缓存。"""
        ...

    async def find_recent_with_blob(self, limit: int) -> list[ImageCache]:
        """查找最近的多条带图片二进制内容的缓存。"""
        ...

    async def insert(self, cache: ImageCache) -> None:
        """插入新的图片缓存"""
        ...

    async def save(self, cache: ImageCache) -> None:
        """保存/更新图片缓存"""
        ...

    async def touch(self, cq_code: str, *, date: int) -> None:
        """原子累加引用并刷新日期，不重写图片二进制。"""
        ...

    async def delete_old(self, before_date: int) -> None:
        """按 date 删除早于指定日期的记录"""
        ...

    async def delete_low_ref(self, ref_threshold: int) -> None:
        """删除 ref_times 低于阈值的记录"""
        ...

    async def prune(self, policy: ImageCachePrunePolicy) -> ImageCachePruneResult:
        """按保留期与逻辑字节上限分批清理缓存。"""
        ...


@runtime_checkable
class AdminRepository(Protocol):
    """管理员身份表：判断「谁是管理员」用，权限细节由 ACL 表表达。"""

    async def is_admin(self, user_id: int, *, bot_id: int | None = None) -> bool:
        """scope=all 时跨 bot 全平台；scope=bot 且 bot_id 匹配时本地；其他场景返回 False。"""
        ...

    async def upsert_member(
        self,
        *,
        user_id: int,
        scope: str,
        bot_id: int | None = None,
        note: str | None = None,
    ) -> AdminMember:
        """新增或更新一个 AdminMember 行，返回最新文档。"""
        ...

    async def remove_member(
        self,
        *,
        user_id: int,
        scope: str,
        bot_id: int | None = None,
    ) -> int:
        """删除匹配行，返回被删除的行数。"""
        ...

    async def delete_member(self, member_id: Any) -> int:
        """按主键直接删除。Mongo 后端须接受 str(ObjectId)。"""
        ...

    async def list_members(
        self,
        *,
        scope: str | None = None,
        bot_id: int | None = None,
    ) -> list[AdminMember]:
        """按 scope/bot_id 过滤列出成员。"""
        ...

    async def has_user(self, user_id: int) -> bool:
        """任一 scope 下是否存在该 user_id 的 AdminMember 行。"""
        ...

    async def list_admin_user_ids(self, *, bot_id: int | None) -> list[int]:
        """只查 (bot_id 或 scope=all) 的 user_id 列表，给 acl_admin_bypass 做库侧过滤用。"""
        ...


@runtime_checkable
class AclRepository(Protocol):
    """ACL 规则表：负责 ACL 规则的 CRUD。"""

    async def list_rules(
        self,
        *,
        action: str | None = None,
        target: str | None = None,
        role: str | None = None,
        subject: str | None = None,
    ) -> list[PallasACL]:
        """按可选过滤列出规则。"""
        ...

    async def list_all(self) -> list[PallasACL]: ...

    async def list_matching_rules(
        self,
        *,
        action: str,
        target: str | None = None,
    ) -> list[PallasACL]:
        """按 action 必填、target 可选（target 在表里允许 "*" 通配）下推到库侧过滤，
        主要给 ACL 引擎 fast-path 使用。返回的规则仍需引擎层做 role/subject 二级匹配。
        """
        ...

    async def upsert_rule(
        self,
        *,
        role: str,
        subject: str | None,
        action: str,
        target_scope: str,
        target: str,
        effect: str,
        priority: int,
        source: str,
    ) -> PallasACL:
        """按 (role, subject, action, target_scope, target) 唯一键 upsert。"""
        ...

    async def delete_rule(self, rule_id: Any) -> int:
        """按主键删除；Mongo 端 ``rule_id`` 是 ``str(ObjectId)``。"""
        ...

    async def delete_by_signature(
        self,
        *,
        role: str,
        subject: str | None,
        action: str,
        target_scope: str,
        target: str,
    ) -> int:
        """按唯一键删除，返回被删行数。用于 unban 等动作。"""
        ...

    async def list_group_block_targets(self) -> set[str]:
        """返回 ``target='group:<gid>'`` 的 target 集合，用于 ban_gate stale 清理。"""
        ...

    async def has_run_step(self, step: str) -> bool:
        """SchemaMigration 步骤幂等登记。"""
        ...

    async def mark_run_step(self, step: str) -> None:
        """登记一个 schema_migration 步骤，幂等。"""
        ...
