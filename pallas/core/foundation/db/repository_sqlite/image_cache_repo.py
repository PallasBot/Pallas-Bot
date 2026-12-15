"""SQLite image cache repository."""

from pallas.core.foundation.db.repository_pg.image_cache_repo import SqlAlchemyImageCacheRepository
from pallas.core.foundation.db.sqlite_storage import get_sqlite_session


class SqliteImageCacheRepository(SqlAlchemyImageCacheRepository):
    def __init__(self) -> None:
        super().__init__(session_factory=get_sqlite_session, dialect_name="sqlite")

    async def _fill_blob(self, cache):
        cache = await super()._fill_blob(cache)
        if cache is not None and cache.blob_path and cache.blob_data is None:
            raise FileNotFoundError(f"SQLite image cache blob is missing for content hash [{cache.content_hash}]")
        return cache
