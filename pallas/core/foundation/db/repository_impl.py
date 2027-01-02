"""MongoDB 版 Repository 协议接口实现"""

from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING, Any

from pymongo.errors import BulkWriteError, DuplicateKeyError

from pallas.core.foundation.db.blob_store import (
    blob_sha256,
    delete_image_blob,
    image_blob_rel_path,
    read_image_blob_at,
    write_image_blob,
)
from pallas.core.foundation.db.modules import (
    AdminMember,
    Answer,
    Ban,
    BlackList,
    Context,
    ImageCache,
    Message,
    PallasACL,
    SchemaMigration,
    StickerLabel,
    StickerLibraryItem,
    UserStickerStat,
)
from pallas.core.shared.utils.invalidate_cache import clear_model_cache

if TYPE_CHECKING:
    from beanie import Document

    from pallas.core.foundation.db.repository import ImageCachePrunePolicy, ImageCachePruneResult


class MongoContextRepository:
    """MongoDB 版 ContextRepository 实现"""

    async def context_exists_by_keywords(self, keywords: str) -> bool:
        coll = Context.get_pymongo_collection()
        doc = await coll.find_one({"keywords": keywords}, projection={"_id": 1})
        return doc is not None

    async def find_by_keywords(self, keywords: str) -> Context | None:
        return await Context.find_one(Context.keywords == keywords)

    async def save(self, context: Context) -> None:
        await context.save()

    async def insert(self, context: Context) -> None:
        await context.insert()

    async def delete_expired(self, expiration: int, threshold: int) -> None:
        await Context.find(
            Context.time < expiration,
            Context.trigger_count < threshold,
        ).delete()

    async def prune_answers(self, trigger_threshold: int, expiration: int, clear_time: int) -> None:
        await Context.get_pymongo_collection().update_many(
            {"$or": [{"count": {"$gt": trigger_threshold}}, {"clear_time": {"$lt": expiration}}]},
            {
                "$pull": {"answers": {"count": {"$lte": 1}, "time": {"$lte": expiration}}},
                "$set": {"clear_time": clear_time},
            },
        )

    async def upsert_answer(
        self,
        keywords: str,
        group_id: int,
        answer_keywords: str,
        answer_time: int,
        message: str,
        append_on_existing: bool,
    ) -> None:
        from pallas.product.llm.corpus_contamination import reject_corpus_learn_message

        if reject_corpus_learn_message(message, source="mongo_upsert_answer"):
            return
        collection = Context.get_pymongo_collection()

        increment_filter: dict[str, Any] = {
            "keywords": keywords,
            "answers": {"$elemMatch": {"group_id": group_id, "keywords": answer_keywords}},
        }
        increment_update: dict[str, Any] = {
            "$inc": {"answers.$.count": 1, "count": 1},
            "$set": {"answers.$.time": answer_time, "time": answer_time},
        }
        if append_on_existing:
            increment_update["$push"] = {"answers.$.messages": message}

        result = await collection.update_one(increment_filter, increment_update)
        if result.matched_count:
            return

        new_answer = Answer(
            keywords=answer_keywords,
            group_id=group_id,
            count=1,
            time=answer_time,
            messages=[message],
        ).model_dump(by_alias=True)

        push_result = await collection.update_one(
            {
                "keywords": keywords,
                "answers": {
                    "$not": {"$elemMatch": {"group_id": group_id, "keywords": answer_keywords}},
                },
            },
            {
                "$push": {"answers": new_answer},
                "$inc": {"count": 1},
                "$set": {"time": answer_time},
            },
        )
        if push_result.matched_count:
            return

        # 并发下被其他 writer 抢先 push，此处 answer 已存在 —— 回退为 increment
        await collection.update_one(increment_filter, increment_update)

    async def replace_answers(self, keywords: str, answers: list[Answer], clear_time: int) -> None:
        collection = Context.get_pymongo_collection()
        serialized = [a.model_dump(by_alias=True) for a in answers]
        await collection.update_one(
            {"keywords": keywords},
            {"$set": {"answers": serialized, "clear_time": clear_time}},
        )

    async def append_ban(self, keywords: str, ban: Ban) -> None:
        collection = Context.get_pymongo_collection()
        await collection.update_one(
            {"keywords": keywords},
            {"$push": {"ban": ban.model_dump(by_alias=True)}},
        )

    async def find_ban_reply_target(self, group_id: int, reply_message: str) -> tuple[str, str] | None:
        collection = Context.get_pymongo_collection()
        pipeline = [
            {"$match": {"answers": {"$elemMatch": {"group_id": int(group_id), "messages": str(reply_message)}}}},
            {"$unwind": "$answers"},
            {"$match": {"answers.group_id": int(group_id), "answers.messages": str(reply_message)}},
            {"$sort": {"answers.time": -1}},
            {"$limit": 1},
            {"$project": {"_id": 0, "keywords": 1, "reply_keywords": "$answers.keywords"}},
        ]
        docs = await collection.aggregate(pipeline).to_list(length=1)
        if not docs:
            return None
        doc = docs[0]
        return str(doc.get("keywords") or ""), str(doc.get("reply_keywords") or "")

    async def list_answers_for_group_since(
        self, group_id: int, cutoff_time: int, *, limit: int | None = None
    ) -> list[Answer]:
        gid = int(group_id)
        cutoff = int(cutoff_time)
        if limit is not None and limit > 0:
            cap = int(limit)
            collection = Context.get_pymongo_collection()
            pipeline = [
                {"$match": {"answers": {"$elemMatch": {"group_id": gid, "time": {"$gte": cutoff}}}}},
                {"$unwind": "$answers"},
                {"$match": {"answers.group_id": gid, "answers.time": {"$gte": cutoff}}},
                {"$sort": {"answers.time": -1}},
                {"$limit": cap},
                {"$replaceRoot": {"newRoot": "$answers"}},
            ]
            docs = await collection.aggregate(pipeline).to_list(length=cap)
            return [Answer.model_validate(doc) for doc in docs]
        contexts = await Context.find({"answers.group_id": gid}).to_list()
        out: list[Answer] = []
        for context in contexts:
            out.extend(
                answer for answer in context.answers if int(answer.group_id) == gid and int(answer.time) >= cutoff
            )
        return out


class MongoMessageRepository:
    """MongoDB 版 MessageRepository 实现"""

    async def find_recent_in_group(
        self,
        group_id: int,
        *,
        before_time: int | None = None,
        before_message_id: int | None = None,
        user_id: int | None = None,
        limit: int = 8,
    ) -> list[Message]:
        cap = max(1, min(int(limit), 32))
        query: dict = {"group_id": int(group_id)}
        if before_time is not None:
            if before_message_id is not None:
                query["$or"] = [
                    {"time": {"$lt": int(before_time)}},
                    {"time": int(before_time), "message_id": {"$lt": int(before_message_id)}},
                ]
            else:
                query["time"] = {"$lt": int(before_time)}
        if user_id is not None:
            query["user_id"] = int(user_id)
        docs = await Message.find(query).sort("-time", "-message_id").limit(cap).to_list()
        docs.reverse()
        return docs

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
        cap = max(1, min(int(limit), 256))
        query: dict = {"group_id": int(group_id)}
        if before_time is not None:
            if before_message_id is not None:
                query["$or"] = [
                    {"time": {"$lt": int(before_time)}},
                    {"time": int(before_time), "message_id": {"$lt": int(before_message_id)}},
                ]
            else:
                query["time"] = {"$lt": int(before_time)}
        if since_time is not None:
            query.setdefault("time", {})["$gte"] = int(since_time)
        if user_id is not None:
            query["user_id"] = int(user_id)
        pipeline = [
            {"$match": query},
            {"$sort": {"time": -1, "message_id": -1, "_id": -1}},
            {
                "$group": {
                    "_id": {"$ifNull": ["$message_id", "$_id"]},
                    "document": {"$first": "$$ROOT"},
                }
            },
            {"$replaceRoot": {"newRoot": "$document"}},
            {"$sort": {"time": -1, "message_id": -1, "_id": -1}},
            {"$limit": cap},
        ]
        docs = await Message.aggregate(pipeline).to_list()
        return [Message.model_validate(doc) for doc in reversed(docs)]

    async def find_by_message_ids(self, group_id: int, message_ids: list[int]) -> list[Message]:
        # 注意 QQ 新版 message_id 可能是负数，isdigit() 不认负号会误过滤，导致引用图查不到。
        ids = {int(item) for item in message_ids if str(item or "").strip().lstrip("-").isdigit() and item is not None}
        if not ids:
            return []
        docs = (
            await Message
            .find({"group_id": int(group_id), "message_id": {"$in": list(ids)}})
            .sort("-time")
            .limit(len(ids))
            .to_list()
        )
        return docs

    async def list_recent_group_ids_for_bot(
        self,
        bot_id: int,
        *,
        since_time: int,
        limit: int = 128,
    ) -> list[int]:
        cap = max(1, min(int(limit), 512))
        pipeline = [
            {"$match": {"bot_id": int(bot_id), "time": {"$gte": int(since_time)}}},
            {"$group": {"_id": "$group_id"}},
            {"$sort": {"_id": 1}},
            {"$limit": cap},
        ]
        rows = await Message.aggregate(pipeline).to_list()
        return [int(row["_id"]) for row in rows]

    async def list_recent_bot_ids_for_group(
        self,
        group_id: int,
        *,
        since_time: int,
        limit: int = 32,
    ) -> list[int]:
        cap = max(1, min(int(limit), 128))
        pipeline = [
            {"$match": {"group_id": int(group_id), "time": {"$gte": int(since_time)}}},
            {"$group": {"_id": "$bot_id"}},
            {"$sort": {"_id": 1}},
            {"$limit": cap},
        ]
        rows = await Message.aggregate(pipeline).to_list()
        return [int(row["_id"]) for row in rows]

    async def list_group_messages_after(
        self,
        group_id: int,
        *,
        after_time: int,
        after_message_id: int | None = None,
        limit: int = 2000,
    ) -> list[Message]:
        cap = max(1, min(int(limit), 4096))
        query: dict = {"group_id": int(group_id)}
        if after_message_id is None:
            query["time"] = {"$gt": int(after_time)}
        else:
            query["$or"] = [
                {"time": {"$gt": int(after_time)}},
                {"time": int(after_time), "message_id": {"$gt": int(after_message_id)}},
            ]
        return await Message.find(query).sort("time", "message_id").limit(cap).to_list()

    async def bulk_insert(self, messages: list[Message]) -> None:
        if not messages:
            return
        try:
            await Message.insert_many(messages, ordered=False)
        except BulkWriteError as exc:
            # 唯一锚点 (group_id, bot_id, message_id) 冲突视为幂等重放，其余照常抛出
            write_errors = exc.details.get("writeErrors", [])
            dup_errors = [
                e
                for e in write_errors
                if e.get("code") in (11000, 11001) or "duplicate key" in str(e.get("errmsg", ""))
            ]
            if not dup_errors or len(dup_errors) != len(write_errors):
                raise


class MongoBlackListRepository:
    """MongoDB 版 BlackListRepository 实现"""

    async def find_all(self) -> list[BlackList]:
        return await BlackList.find_all().to_list()

    async def upsert_answers(self, group_id: int, answers: list[str]) -> None:
        await BlackList.find_one(BlackList.group_id == group_id).upsert(  # type: ignore[misc]
            {"$set": {"answers": answers}},
            on_insert=BlackList(group_id=group_id, answers=answers),
        )

    async def upsert_answers_reserve(self, group_id: int, answers: list[str]) -> None:
        await BlackList.find_one(BlackList.group_id == group_id).upsert(  # type: ignore[misc]
            {"$set": {"answers_reserve": answers}},
            on_insert=BlackList(group_id=group_id, answers_reserve=answers),
        )

    async def upsert_many_blacklist(self, entries: list[BlackList]) -> None:
        """批量 upsert 多群黑名单，避免 shutdown 收尾时逐群串行往返。"""
        if not entries:
            return
        from pymongo import UpdateOne

        ops = [
            UpdateOne(
                {"group_id": e.group_id},
                {"$set": {"answers": list(e.answers), "answers_reserve": list(e.answers_reserve)}},
                upsert=True,
            )
            for e in entries
        ]
        await BlackList.get_pymongo_collection().bulk_write(ops, ordered=False)


class MongoConfigRepository:
    """
    MongoDB 版 ConfigRepository 实现。

    用法：
        MongoConfigRepository(BotConfigModule, "account")
        MongoConfigRepository(GroupConfigModule, "group_id")
        MongoConfigRepository(UserConfigModule, "user_id")
    """

    def __init__(self, module_class: type[Document], primary_key: str) -> None:
        self._module_class = module_class
        self._primary_key = primary_key

    async def get(self, key_id: int, *, ignore_cache: bool = False) -> Any | None:
        # Beanie: ignore_cache 仅对 use_cache=True 的 Settings 生效，其余为 no-op
        return await self._module_class.find_one(
            {self._primary_key: key_id},
            ignore_cache=ignore_cache,
        )

    async def list_all(self) -> list[Any]:
        return await self._module_class.find_all().to_list()

    async def get_or_create(self, key_id: int, **defaults: Any) -> tuple[Any, bool]:
        existing = await self._module_class.find_one({self._primary_key: key_id})
        if existing is not None:
            return existing, False
        try:
            new_doc = self._module_class(**{self._primary_key: key_id, **defaults})
            await new_doc.insert()
            return new_doc, True
        except Exception:
            doc = await self._module_class.find_one({self._primary_key: key_id})
            return doc, False

    async def upsert_field(self, key_id: int, field: str, value: Any) -> None:
        collection = self._module_class.get_pymongo_collection()
        await collection.update_one(
            {self._primary_key: key_id},
            {"$set": {field: value}},
            upsert=True,
        )
        clear_model_cache(self._module_class)

    async def upsert_fields(self, key_id: int, fields: dict[str, Any]) -> None:
        """批量原子 $set 多个字段"""
        if not fields:
            return
        collection = self._module_class.get_pymongo_collection()
        await collection.update_one(
            {self._primary_key: key_id},
            {"$set": fields},
            upsert=True,
        )
        clear_model_cache(self._module_class)

    async def invalidate_cache(self) -> None:
        clear_model_cache(self._module_class)


def image_cache_persist_blob(cache: ImageCache) -> None:
    """blob_data 有值时写文件并改为文件元数据，不再落 Mongo Binary。"""
    data = cache.blob_data
    if not data:
        return
    content_hash = cache.content_hash or blob_sha256(data)
    write_image_blob(content_hash, data)
    cache.content_hash = content_hash
    cache.blob_path = str(image_blob_rel_path(content_hash))
    cache.blob_size = len(data)
    cache.blob_data = None


async def image_cache_cleanup_blobs(hashes: list[str | None]) -> None:
    present = {h for h in hashes if h}
    if not present:
        return
    collection = ImageCache.get_pymongo_collection()
    rows = await collection.find({"content_hash": {"$in": list(present)}}, {"content_hash": 1}).to_list(None)
    referenced = {row["content_hash"] for row in rows}
    for content_hash in present - referenced:
        delete_image_blob(content_hash)


async def image_cache_fill_blob(cache: ImageCache | None) -> ImageCache | None:
    if cache is None or cache.blob_data or not cache.blob_path:
        return cache
    cache.blob_data = await asyncio.to_thread(read_image_blob_at, cache.blob_path)
    return cache


class MongoImageCacheRepository:
    """MongoDB 版 ImageCacheRepository 实现"""

    async def content_hashes_by_cq_codes(self, cq_codes: list[str]) -> dict[str, str]:
        if not cq_codes:
            return {}
        cursor = ImageCache.get_pymongo_collection().find(
            {"cq_code": {"$in": cq_codes}}, {"_id": 0, "cq_code": 1, "content_hash": 1}
        )
        return {row["cq_code"]: row["content_hash"] async for row in cursor if row.get("content_hash")}

    async def find_by_cq_code(self, cq_code: str) -> ImageCache | None:
        cache = await ImageCache.find_one(ImageCache.cq_code == cq_code)
        return await image_cache_fill_blob(cache)

    async def find_by_content_hash(self, content_hash: str) -> ImageCache | None:
        cache = await ImageCache.find_one(ImageCache.content_hash == content_hash)
        return await image_cache_fill_blob(cache)

    async def find_by_url(self, url: str) -> ImageCache | None:
        query = {
            "cq_code": {"$regex": re.escape(url)},
            "$or": [{"blob_path": {"$nin": [None, ""]}}, {"blob_data": {"$nin": [None, b""]}}],
        }
        cache = await ImageCache.find(query).sort("-date", "-id").first_or_none()
        return await image_cache_fill_blob(cache)

    async def bind_content_hash(self, cq_code: str, content_hash: str) -> None:
        await ImageCache.get_pymongo_collection().update_one(
            {"cq_code": cq_code}, {"$set": {"content_hash": content_hash}}
        )

    async def find_latest_with_blob(self) -> ImageCache | None:
        query = {"$or": [{"blob_path": {"$nin": [None, ""]}}, {"blob_data": {"$nin": [None, b""]}}]}
        cache = await ImageCache.find(query).sort("-date", "-id").first_or_none()
        return await image_cache_fill_blob(cache)

    async def find_recent_with_blob(self, limit: int) -> list[ImageCache]:
        query = {"$or": [{"blob_path": {"$nin": [None, ""]}}, {"blob_data": {"$nin": [None, b""]}}]}
        rows = await ImageCache.find(query).sort("-date", "-id").limit(max(1, int(limit))).to_list()
        caches = [await image_cache_fill_blob(row) for row in rows]
        return [cache for cache in caches if cache]

    async def insert(self, cache: ImageCache) -> None:
        image_cache_persist_blob(cache)
        await cache.insert()

    async def save(self, cache: ImageCache) -> None:
        image_cache_persist_blob(cache)
        await cache.save()

    async def touch(self, cq_code: str, *, date: int) -> None:
        await ImageCache.get_pymongo_collection().update_one(
            {"cq_code": cq_code},
            {"$inc": {"ref_times": 1}, "$set": {"date": int(date)}},
        )

    async def delete_old(self, before_date: int) -> None:
        while True:
            rows = await ImageCache.find(ImageCache.date < before_date).sort("+id").limit(1000).to_list()
            if not rows:
                break
            await ImageCache.get_pymongo_collection().delete_many({"_id": {"$in": [row.id for row in rows]}})
            await image_cache_cleanup_blobs([row.content_hash for row in rows])
            if len(rows) < 1000:
                break

    async def delete_low_ref(self, ref_threshold: int) -> None:
        while True:
            rows = await ImageCache.find(ImageCache.ref_times < ref_threshold).sort("+id").limit(1000).to_list()
            if not rows:
                break
            await ImageCache.get_pymongo_collection().delete_many({"_id": {"$in": [row.id for row in rows]}})
            await image_cache_cleanup_blobs([row.content_hash for row in rows])
            if len(rows) < 1000:
                break

    async def prune(self, policy: ImageCachePrunePolicy) -> ImageCachePruneResult:
        from pallas.core.foundation.db.repository import ImageCachePruneResult

        collection = ImageCache.get_pymongo_collection()
        batch_size = max(1, int(policy.batch_size))
        max_blob_bytes = max(0, int(policy.max_blob_bytes))
        deleted_rows = 0
        deleted_blob_bytes = 0

        async def blob_size_of(row: dict[str, Any]) -> int:
            return int(row.get("blob_size") or 0) or len(row.get("blob_data") or b"")

        async def total_blob_bytes() -> int:
            pipeline = [
                {"$project": {"size": {"$ifNull": ["$blob_size", {"$binarySize": {"$ifNull": ["$blob_data", b""]}}]}}},
                {"$group": {"_id": None, "total": {"$sum": "$size"}}},
            ]
            try:
                rows = await collection.aggregate(pipeline).to_list(length=1)
                return int(rows[0]["total"]) if rows else 0
            except Exception:
                total = 0
                async for row in collection.find({}, {"blob_data": 1, "blob_size": 1}):
                    total += await blob_size_of(row)
                return total

        async def delete_batch(query: dict[str, Any], *, size_limit: int | None = None) -> tuple[int, int]:
            cursor = collection.find(query, {"_id": 1, "content_hash": 1, "blob_data": 1, "blob_size": 1}).sort([
                ("date", 1),
                ("_id", 1),
            ])
            rows = await cursor.to_list(length=batch_size)
            if size_limit is not None:
                selected = []
                selected_bytes = 0
                for row in rows:
                    selected.append(row)
                    selected_bytes += await blob_size_of(row)
                    if selected_bytes >= size_limit:
                        break
                rows = selected
            if not rows:
                return 0, 0
            result = await collection.delete_many({"_id": {"$in": [row["_id"] for row in rows]}})
            await image_cache_cleanup_blobs([row.get("content_hash") for row in rows])
            return int(result.deleted_count), sum(await asyncio.gather(*(blob_size_of(row) for row in rows)))

        expired = {
            "$or": [
                {"date": {"$lt": int(policy.absolute_before)}},
                {"date": {"$lt": int(policy.single_use_before)}, "ref_times": {"$lte": 1}},
            ]
        }
        while True:
            rows, blob_bytes = await delete_batch(expired)
            deleted_rows += rows
            deleted_blob_bytes += blob_bytes
            if rows < batch_size:
                break

        remaining_blob_bytes = await total_blob_bytes()
        while remaining_blob_bytes > max_blob_bytes:
            rows, blob_bytes = await delete_batch(
                {"ref_times": {"$lte": 1}},
                size_limit=remaining_blob_bytes - max_blob_bytes,
            )
            if not rows:
                rows, blob_bytes = await delete_batch({}, size_limit=remaining_blob_bytes - max_blob_bytes)
            if not rows:
                break
            deleted_rows += rows
            deleted_blob_bytes += blob_bytes
            remaining_blob_bytes = max(0, remaining_blob_bytes - blob_bytes)

        return ImageCachePruneResult(deleted_rows, deleted_blob_bytes, remaining_blob_bytes)


class MongoStickerLabelRepository:
    """MongoDB 版表情语义标签仓储。"""

    async def get(self, content_hash: str):
        from pallas.product.llm.sticker_labels import StickerSemanticLabel

        row = await StickerLabel.get_pymongo_collection().find_one({"content_hash": content_hash})
        return StickerSemanticLabel.model_validate(row["label_json"]) if row else None

    async def upsert(self, label) -> None:
        values = {
            "content_hash": label.content_hash,
            "is_sticker": label.is_sticker,
            "confidence": label.confidence,
            "prompt_version": label.prompt_version,
            "labeled_at": label.labeled_at,
            "label_json": label.model_dump(mode="json"),
        }
        await StickerLabel.get_pymongo_collection().update_one(
            {"content_hash": label.content_hash}, {"$set": values}, upsert=True
        )

    async def list_labels(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        status: str = "all",
        query: str = "",
        min_confidence: float = 0.6,
        current_prompt_version: int = 0,
    ):
        import re

        from pallas.product.llm.sticker_labels import StickerSemanticLabel

        filters: list[dict[str, Any]] = []
        if status in {"sticker", "not_sticker"}:
            filters.append({"is_sticker": status == "sticker"})
        elif status == "review":
            filters.append({
                "is_sticker": True,
                "$or": [{"confidence": {"$lt": min_confidence}}, {"prompt_version": {"$lt": current_prompt_version}}],
            })
        if query:
            pattern = {"$regex": re.escape(query), "$options": "i"}
            filters.append({
                "$or": [
                    {"content_hash": pattern},
                    {
                        "is_sticker": True,
                        "$or": [
                            {f"label_json.{field}": pattern}
                            for field in ("caption", "emotions", "actions", "tones", "usage")
                        ],
                    },
                ]
            })
        rows = await (
            StickerLabel
            .get_pymongo_collection()
            .find({"$and": filters} if filters else {}, {"label_json": 1})
            .sort([("labeled_at", -1), ("content_hash", 1)])
            .skip(max(0, offset))
            .limit(max(1, limit))
            .to_list(length=max(1, limit))
        )
        return [StickerSemanticLabel.model_validate(row["label_json"]) for row in rows]

    async def stats(self, *, min_confidence: float = 0.6, current_prompt_version: int | None = None) -> dict[str, int]:
        rows = (
            await StickerLabel
            .get_pymongo_collection()
            .find({}, {"is_sticker": 1, "confidence": 1, "prompt_version": 1})
            .to_list(None)
        )
        total = len(rows)
        sticker = sum(bool(row.get("is_sticker")) for row in rows)
        result = {
            "total": total,
            "sticker": sticker,
            "not_sticker": total - sticker,
            "low_confidence": sum(float(row.get("confidence") or 0) < min_confidence for row in rows),
        }
        if current_prompt_version is not None:
            result["current_version"] = sum(
                int(row.get("prompt_version") or 0) == current_prompt_version for row in rows
            )
        return result

    async def list_relabel_candidates(self, *, min_confidence: float, current_prompt_version: int, limit: int = 200):
        from pallas.product.llm.sticker_labels import StickerSemanticLabel

        rows = await (
            StickerLabel
            .get_pymongo_collection()
            .find(
                {"$or": [{"confidence": {"$lt": min_confidence}}, {"prompt_version": {"$lt": current_prompt_version}}]},
                {"label_json": 1},
            )
            .sort([("labeled_at", 1), ("content_hash", 1)])
            .limit(max(1, int(limit)))
            .to_list(length=max(1, int(limit)))
        )
        return [StickerSemanticLabel.model_validate(row["label_json"]) for row in rows]

    async def delete(self, content_hash: str) -> bool:
        result = await StickerLabel.get_pymongo_collection().delete_one({"content_hash": content_hash})
        return bool(result.deleted_count)


class MongoStickerLibraryRepository:
    """MongoDB 版持久表情库元数据仓储。"""

    @staticmethod
    def _collection():
        return StickerLibraryItem.get_pymongo_collection()

    async def get(self, content_hash: str) -> dict[str, Any] | None:
        from pallas.core.foundation.db.sticker_library_repository import sticker_library_record

        row = await self._collection().find_one({"content_hash": str(content_hash or "")}, {"_id": 0})
        return sticker_library_record(row) if isinstance(row, dict) else None

    async def list_all(self) -> list[dict[str, Any]]:
        from pallas.core.foundation.db.sticker_library_repository import sticker_library_record

        rows = (
            await self._collection().find({}, {"_id": 0}).sort([("created_at", -1), ("content_hash", 1)]).to_list(None)
        )
        return [sticker_library_record(row) for row in rows if isinstance(row, dict)]

    async def upsert(self, record: dict[str, Any]) -> dict[str, Any]:
        from pallas.core.foundation.db.sticker_library_repository import sticker_library_record

        values = sticker_library_record(record)
        await self._collection().replace_one(
            {"content_hash": values["content_hash"]},
            values,
            upsert=True,
        )
        return values

    async def update_label(self, content_hash: str, label_json: dict[str, Any] | None) -> bool:
        result = await self._collection().update_one(
            {"content_hash": str(content_hash or "")},
            {"$set": {"label_json": label_json}},
        )
        return bool(result.matched_count)

    async def mark_used(
        self,
        content_hash: str,
        *,
        group_id: int = 0,
        user_id: int = 0,
        now: int = 0,
    ) -> bool:
        del user_id
        update_doc: dict[str, Any] = {"$inc": {"use_count": 1}}
        set_values: dict[str, Any] = {}
        if now:
            set_values["updated_at"] = int(now)
            set_values["last_used_at"] = int(now)
        if group_id:
            set_values["last_group_id"] = int(group_id)
        if set_values:
            update_doc["$set"] = set_values
        result = await self._collection().update_one(
            {"content_hash": str(content_hash or "")},
            update_doc,
        )
        return bool(result.matched_count)

    async def remove(self, content_hash: str) -> bool:
        result = await self._collection().delete_one({"content_hash": str(content_hash or "")})
        return bool(result.deleted_count)

    async def count(self) -> int:
        return int(await self._collection().count_documents({}))


class MongoUserStickerStatRepository:
    """MongoDB 版群成员图片发送统计仓储。"""

    async def increment(self, *, group_id: int, user_id: int, content_hash: str, sent_at: int, count: int = 1) -> None:
        coll = UserStickerStat.get_pymongo_collection()
        query = {"group_id": int(group_id), "user_id": int(user_id), "content_hash": content_hash}
        update = {
            "$inc": {"send_count": int(count)},
            "$set": {"last_sent_at": int(sent_at), "updated_at": int(time.time())},
        }
        try:
            await coll.update_one(query, update, upsert=True)
        except DuplicateKeyError:
            # 并发 upsert 竞态：键已由他方创建，重放一次自增即可
            await coll.update_one(query, update)

    async def get(self, *, group_id: int, user_id: int, content_hash: str) -> UserStickerStat | None:
        return await UserStickerStat.find_one({
            "group_id": int(group_id),
            "user_id": int(user_id),
            "content_hash": content_hash,
        })

    async def list_group_candidates(
        self, *, group_id: int, min_count: int, limit: int | None = 5
    ) -> list[UserStickerStat]:
        query = UserStickerStat.find({"group_id": int(group_id), "send_count": {"$gte": int(min_count)}}).sort(
            "-send_count", "-last_sent_at"
        )
        if limit is not None:
            query = query.limit(max(1, min(int(limit), 100)))
        return await query.to_list()

    async def delete_cold(self, *, before_ts: int, max_count: int) -> int:
        result = await UserStickerStat.get_pymongo_collection().delete_many({
            "send_count": {"$lt": int(max_count)},
            "updated_at": {"$lt": int(before_ts)},
        })
        return int(result.deleted_count)


class MongoAdminRepository:
    """MongoDB 版 AdminRepository。"""

    async def is_admin(self, user_id: int, *, bot_id: int | None = None) -> bool:
        if bot_id is not None:
            hit = await AdminMember.find_one({"scope": "bot", "bot_id": int(bot_id), "user_id": int(user_id)})
            if hit is not None:
                return True
        # scope=all 全平台
        hit = await AdminMember.find_one({"scope": "all", "user_id": int(user_id)})
        return hit is not None

    async def upsert_member(
        self,
        *,
        user_id: int,
        scope: str,
        bot_id: int | None = None,
        note: str | None = None,
    ) -> AdminMember:
        now = int(__import__("time").time())
        scope_norm = "bot" if scope not in ("bot", "all") else scope
        bot_id_norm = int(bot_id) if scope_norm == "bot" and bot_id is not None else None
        query = {"scope": scope_norm, "bot_id": bot_id_norm, "user_id": int(user_id)}
        doc = await AdminMember.find_one(query)
        if doc is None:
            doc = AdminMember(
                scope=scope_norm,
                bot_id=bot_id_norm,
                user_id=int(user_id),
                note=note,
                created_at=now,
                updated_at=now,
            )
            await doc.insert()
            return doc
        set_fields: dict[str, Any] = {"updated_at": now}
        if note is not None:
            set_fields["note"] = note
        await doc.set(set_fields)
        return doc

    async def remove_member(
        self,
        *,
        user_id: int,
        scope: str,
        bot_id: int | None = None,
    ) -> int:
        scope_norm = "bot" if scope not in ("bot", "all") else scope
        bot_id_norm = int(bot_id) if scope_norm == "bot" and bot_id is not None else None
        result = await AdminMember.find({"scope": scope_norm, "bot_id": bot_id_norm, "user_id": int(user_id)}).delete()
        return int(getattr(result, "deleted_count", 0) or 0)

    async def delete_member(self, member_id: Any) -> int:
        from beanie import PydanticObjectId

        try:
            oid = PydanticObjectId(str(member_id))
        except Exception:
            return 0
        doc = await AdminMember.get(oid)
        if doc is None:
            return 0
        await doc.delete()
        return 1

    async def list_members(
        self,
        *,
        scope: str | None = None,
        bot_id: int | None = None,
    ) -> list[AdminMember]:
        query: dict[str, Any] = {}
        if scope is not None:
            query["scope"] = scope
        if bot_id is not None:
            query["bot_id"] = int(bot_id)
        return await AdminMember.find(query).to_list()

    async def has_user(self, user_id: int) -> bool:
        hit = await AdminMember.find_one({"user_id": int(user_id)})
        return hit is not None

    async def list_admin_user_ids(self, *, bot_id: int | None) -> list[int]:
        # scope=all 或 (scope=bot 且 bot_id 匹配)；bot_id 为 None 时仅 scope=all
        if bot_id is None:
            query: dict[str, Any] = {"scope": "all"}
        else:
            query = {
                "$or": [
                    {"scope": "all"},
                    {"scope": "bot", "bot_id": int(bot_id)},
                ],
            }
        coll = AdminMember.get_pymongo_collection()
        cursor = coll.find(query, projection={"user_id": 1, "_id": 0})
        out: list[int] = []
        async for doc in cursor:
            uid = doc.get("user_id")
            if uid is not None:
                try:
                    out.append(int(uid))
                except Exception:
                    continue
        return out


class MongoAclRepository:
    """MongoDB 版 AclRepository。"""

    @staticmethod
    def _match_query(
        *,
        action: str | None = None,
        target: str | None = None,
        role: str | None = None,
        subject: str | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {}
        if action is not None:
            query["action"] = action
        if target is not None:
            query["target"] = target
        if role is not None:
            query["role"] = role
        if subject is not None:
            query["subject"] = subject
        return query

    async def list_rules(
        self,
        *,
        action: str | None = None,
        target: str | None = None,
        role: str | None = None,
        subject: str | None = None,
    ) -> list[PallasACL]:
        q = self._match_query(action=action, target=target, role=role, subject=subject)
        return await PallasACL.find(q).to_list()

    async def list_all(self) -> list[PallasACL]:
        return await PallasACL.find_all().to_list()

    async def list_matching_rules(
        self,
        *,
        action: str,
        target: str | None = None,
    ) -> list[PallasACL]:
        # 库侧过滤：action 必填；target 为 None 时退化为 $or(target==*, target==target_value)
        # 仍接受 target==通配与 target==specific 同时存在的高频查询。
        query: dict[str, Any] = {"action": action}
        if target is not None:
            query["$or"] = [{"target": "*"}, {"target": target}]
        return await PallasACL.find(query).to_list()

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
        now = int(__import__("time").time())
        query = {
            "role": role,
            "subject": subject,
            "action": action,
            "target_scope": target_scope,
            "target": target,
        }
        doc = await PallasACL.find_one(query)
        if doc is None:
            doc = PallasACL(
                role=role,
                subject=subject,
                action=action,
                target_scope=target_scope,
                target=target,
                effect=effect,
                priority=int(priority),
                source=source,
                created_at=now,
                updated_at=now,
            )
            await doc.insert()
            return doc
        await doc.set({
            "effect": effect,
            "priority": int(priority),
            "source": source,
            "updated_at": now,
        })
        return doc

    async def delete_rule(self, rule_id: Any) -> int:
        from beanie import PydanticObjectId

        try:
            oid = PydanticObjectId(str(rule_id))
        except Exception:
            return 0
        doc = await PallasACL.get(oid)
        if doc is None:
            return 0
        await doc.delete()
        return 1

    async def delete_by_signature(
        self,
        *,
        role: str,
        subject: str | None,
        action: str,
        target_scope: str,
        target: str,
    ) -> int:
        result = await PallasACL.find({
            "role": role,
            "subject": subject,
            "action": action,
            "target_scope": target_scope,
            "target": target,
        }).delete()
        return int(getattr(result, "deleted_count", 0) or 0)

    async def list_group_block_targets(self) -> set[str]:
        """只返回 ``target='group:<gid>'`` 的字符串集合。"""
        out: set[str] = set()
        docs = await PallasACL.find({"target": {"$regex": "^group:"}}).to_list()
        for d in docs:
            t = getattr(d, "target", "")
            if t:
                out.add(t)
        return out

    async def has_run_step(self, step: str) -> bool:
        return (await SchemaMigration.find_one({"step": step})) is not None

    async def mark_run_step(self, step: str) -> None:
        from pallas.core.foundation.db.modules import SchemaMigration as _Sm

        existing = await _Sm.find_one({"step": step})
        if existing is not None:
            return
        await _Sm(step=step).insert()
