import asyncio
import os
from collections.abc import Callable
from urllib.parse import quote_plus

from .modules import (
    AdminMember,
    Answer,
    BackgroundJob,
    Ban,
    BlackList,
    BlacklistAudit,
    BotConfigModule,
    Context,
    GroupConfigModule,
    ImageCache,
    LlmChatMessage,
    LlmMemoryCategory,
    LlmMemoryEdge,
    LlmMemoryEntity,
    LlmMemoryEntry,
    LlmMemoryHierStatus,
    LlmRelationshipNote,
    Message,
    PallasACL,
    SchemaMigration,
    SingProgress,
    StickerLabel,
    StickerLibraryItem,
    UserConfigModule,
    UserStickerStat,
)
from .repository import (
    AclRepository,
    AdminRepository,
    BlackListRepository,
    ConfigRepository,
    ContextRepository,
    ContextRepositoryExistenceMixin,
    ImageCacheRepository,
    MessageRepository,
)
from .runtime import (
    get_db_backend,
    is_mongodb_backend,
    is_postgresql_backend,
    normalize_db_backend_name,
    require_supported_db_backend,
)

CONTEXT_REPO_REGISTRY: dict[str, Callable[[], ContextRepository]] = {}
MESSAGE_REPO_REGISTRY: dict[str, Callable[[], MessageRepository]] = {}
BLACKLIST_REPO_REGISTRY: dict[str, Callable[[], BlackListRepository]] = {}
BOT_CONFIG_REPO_REGISTRY: dict[str, Callable[[], ConfigRepository]] = {}
GROUP_CONFIG_REPO_REGISTRY: dict[str, Callable[[], ConfigRepository]] = {}
USER_CONFIG_REPO_REGISTRY: dict[str, Callable[[], ConfigRepository]] = {}
IMAGE_CACHE_REPO_REGISTRY: dict[str, Callable[[], ImageCacheRepository]] = {}
ADMIN_REPO_REGISTRY: dict[str, Callable[[], AdminRepository]] = {}
ACL_REPO_REGISTRY: dict[str, Callable[[], AclRepository]] = {}
STICKER_LABEL_REPO_REGISTRY: dict[str, Callable] = {}
STICKER_LIBRARY_REPO_REGISTRY: dict[str, Callable] = {}
USER_STICKER_STAT_REPO_REGISTRY: dict[str, Callable] = {}

# 数据库初始化函数注册表：后端名称 → 异步初始化函数
INIT_DB_REGISTRY: dict[str, Callable] = {}

_backends_registered: set[str] = set()
_runtime_storage_ensure_lock = asyncio.Lock()
_mongodb_initialized = False


def register_backend(
    backend: str,
    context_factory: Callable[[], ContextRepository],
    message_factory: Callable[[], MessageRepository],
    blacklist_factory: Callable[[], BlackListRepository],
    init_func: Callable,
    *,
    bot_config_factory: Callable[[], ConfigRepository] | None = None,
    group_config_factory: Callable[[], ConfigRepository] | None = None,
    user_config_factory: Callable[[], ConfigRepository] | None = None,
    image_cache_factory: Callable[[], ImageCacheRepository] | None = None,
    admin_factory: Callable[[], AdminRepository] | None = None,
    acl_factory: Callable[[], AclRepository] | None = None,
    sticker_label_factory: Callable | None = None,
    sticker_library_factory: Callable | None = None,
    user_sticker_stat_factory: Callable | None = None,
) -> None:
    """
    注册一个数据库后端。

    核心三项 repo (context/message/blacklist) 为必填，其余为可选；未提供的
    后端在运行时调用对应工厂将抛错。
    """
    CONTEXT_REPO_REGISTRY[backend] = context_factory
    MESSAGE_REPO_REGISTRY[backend] = message_factory
    BLACKLIST_REPO_REGISTRY[backend] = blacklist_factory
    INIT_DB_REGISTRY[backend] = init_func
    if bot_config_factory is not None:
        BOT_CONFIG_REPO_REGISTRY[backend] = bot_config_factory
    if group_config_factory is not None:
        GROUP_CONFIG_REPO_REGISTRY[backend] = group_config_factory
    if user_config_factory is not None:
        USER_CONFIG_REPO_REGISTRY[backend] = user_config_factory
    if image_cache_factory is not None:
        IMAGE_CACHE_REPO_REGISTRY[backend] = image_cache_factory
    if admin_factory is not None:
        ADMIN_REPO_REGISTRY[backend] = admin_factory
    if acl_factory is not None:
        ACL_REPO_REGISTRY[backend] = acl_factory
    if sticker_label_factory is not None:
        STICKER_LABEL_REPO_REGISTRY[backend] = sticker_label_factory
    if sticker_library_factory is not None:
        STICKER_LIBRARY_REPO_REGISTRY[backend] = sticker_library_factory
    if user_sticker_stat_factory is not None:
        USER_STICKER_STAT_REPO_REGISTRY[backend] = user_sticker_stat_factory
    _backends_registered.add(backend)


def ensure_backend_registered(backend: str | None = None) -> str:
    """按配置懒注册数据库后端。"""
    name = normalize_db_backend_name(backend or get_db_backend())
    if name in _backends_registered:
        return name
    if name == "mongodb":
        register_backend(
            "mongodb",
            make_mongo_context,
            make_mongo_message,
            make_mongo_blacklist,
            init_mongodb_db,
            bot_config_factory=make_mongo_bot_config,
            group_config_factory=make_mongo_group_config,
            user_config_factory=make_mongo_user_config,
            image_cache_factory=make_mongo_image_cache,
            admin_factory=make_mongo_admin,
            acl_factory=make_mongo_acl,
            sticker_label_factory=make_mongo_sticker_label,
            sticker_library_factory=make_mongo_sticker_library,
            user_sticker_stat_factory=make_mongo_user_sticker_stat,
        )
    elif name == "postgresql":
        register_backend(
            "postgresql",
            make_pg_context,
            make_pg_message,
            make_pg_blacklist,
            init_postgresql_db,
            bot_config_factory=make_pg_bot_config,
            group_config_factory=make_pg_group_config,
            user_config_factory=make_pg_user_config,
            image_cache_factory=make_pg_image_cache,
            admin_factory=make_pg_admin,
            acl_factory=make_pg_acl,
            sticker_label_factory=make_pg_sticker_label,
            sticker_library_factory=make_pg_sticker_library,
            user_sticker_stat_factory=make_pg_user_sticker_stat,
        )
    elif name == "sqlite":
        register_backend(
            "sqlite",
            make_sqlite_context,
            make_sqlite_message,
            make_sqlite_blacklist,
            init_sqlite_db,
            bot_config_factory=make_sqlite_bot_config,
            group_config_factory=make_sqlite_group_config,
            user_config_factory=make_sqlite_user_config,
            image_cache_factory=make_sqlite_image_cache_repository,
            admin_factory=make_sqlite_admin,
            acl_factory=make_sqlite_acl,
            sticker_label_factory=make_sqlite_sticker_label_repository,
            sticker_library_factory=make_sqlite_sticker_library_repository,
            user_sticker_stat_factory=make_sqlite_user_sticker_stat_repository,
        )
    else:
        raise ValueError(f"不支持的数据库后端: {name}，已注册的后端: {sorted(_backends_registered)}")
    return name


def make_mongo_context() -> ContextRepository:
    from .repository_impl import MongoContextRepository

    return MongoContextRepository()


def make_mongo_message() -> MessageRepository:
    from .repository_impl import MongoMessageRepository

    return MongoMessageRepository()


def make_mongo_blacklist() -> BlackListRepository:
    from .repository_impl import MongoBlackListRepository

    return MongoBlackListRepository()


def make_mongo_bot_config() -> ConfigRepository:
    from .repository_impl import MongoConfigRepository

    return MongoConfigRepository(BotConfigModule, "account")


def make_mongo_group_config() -> ConfigRepository:
    from .repository_impl import MongoConfigRepository

    return MongoConfigRepository(GroupConfigModule, "group_id")


def make_mongo_user_config() -> ConfigRepository:
    from .repository_impl import MongoConfigRepository

    return MongoConfigRepository(UserConfigModule, "user_id")


def make_mongo_image_cache() -> ImageCacheRepository:
    from .repository_impl import MongoImageCacheRepository

    return MongoImageCacheRepository()


def make_mongo_admin() -> AdminRepository:
    from .repository_impl import MongoAdminRepository

    return MongoAdminRepository()


def make_mongo_acl() -> AclRepository:
    from .repository_impl import MongoAclRepository

    return MongoAclRepository()


def make_mongo_sticker_label():
    from .repository_impl import MongoStickerLabelRepository

    return MongoStickerLabelRepository()


def make_mongo_sticker_library():
    from .repository_impl import MongoStickerLibraryRepository

    return MongoStickerLibraryRepository()


def make_mongo_user_sticker_stat():
    from .repository_impl import MongoUserStickerStatRepository

    return MongoUserStickerStatRepository()


def _cfg(key: str, default: str = "") -> str:
    try:
        import nonebot

        val = getattr(nonebot.get_driver().config, key.lower(), None)
        if val is not None:
            return str(val)
    except Exception:
        pass
    return os.getenv(key.upper(), default)


def _cfg_int(key: str, default: int) -> int:
    raw = _cfg(key, str(default)).strip()
    try:
        return int(raw)
    except ValueError:
        return int(default)


def pg_session_server_settings() -> dict[str, str]:
    """PG 会话级默认参数：即使用户未手调数据库，也尽量避免长事务挂死连接。"""
    idle_in_tx_ms = max(1000, _cfg_int("PG_IDLE_IN_TRANSACTION_TIMEOUT_MS", 15000))
    app_name = (_cfg("PG_APPLICATION_NAME", "PallasBot") or "PallasBot").strip() or "PallasBot"
    return {
        "application_name": app_name,
        "idle_in_transaction_session_timeout": str(idle_in_tx_ms),
    }


async def init_mongodb_db() -> None:
    """初始化 MongoDB 连接。"""
    global _mongodb_initialized
    from beanie import init_beanie
    from nonebot.log import logger
    from pymongo import AsyncMongoClient

    host = _cfg("MONGO_HOST", "127.0.0.1")
    port = int(_cfg("MONGO_PORT", "27017"))
    user = _cfg("MONGO_USER", "").strip()
    password = _cfg("MONGO_PASSWORD", "")
    db_name = _cfg("MONGO_DB", "PallasBot")
    auth_source = (_cfg("MONGO_AUTH_SOURCE", "") or db_name).strip() or db_name

    if user and password:
        connection_string = (
            f"mongodb://{quote_plus(user)}:{quote_plus(password)}@{host}:{port}/?authSource={quote_plus(auth_source)}"
        )
    else:
        connection_string = f"mongodb://{host}:{port}"
        if user or password:
            logger.warning("[DB] MONGO 用户名与密码须同时配置，将尝试无认证连接")

    mongo_client = AsyncMongoClient(
        connection_string,
        unicode_decode_error_handler="ignore",
        serverSelectionTimeoutMS=8000,
    )
    try:
        await mongo_client.admin.command("ping")
    except Exception as exc:
        err = str(exc)
        if "requires authentication" in err or "code': 13" in err or "Unauthorized" in err:
            raise RuntimeError(
                f"MongoDB {host}:{port} 需要认证：请在 .env 配置 MONGO_USER、MONGO_PASSWORD，"
                f"必要时设置 MONGO_AUTH_SOURCE（当前默认 {auth_source}）；"
                f"或改用 DB_BACKEND=postgresql。原始错误: {err}"
            ) from exc
        raise
    logger.info("[DB] MongoDB [{}] 已连接：地址 [{}:{}]", db_name, host, port)
    await init_beanie(
        database=mongo_client[db_name],
        document_models=[
            BotConfigModule,
            GroupConfigModule,
            UserConfigModule,
            Message,
            BackgroundJob,
            Context,
            BlackList,
            BlacklistAudit,
            ImageCache,
            SchemaMigration,
            AdminMember,
            PallasACL,
            LlmChatMessage,
            LlmMemoryEntry,
            LlmRelationshipNote,
            LlmMemoryEntity,
            LlmMemoryEdge,
            LlmMemoryCategory,
            LlmMemoryHierStatus,
            StickerLabel,
            StickerLibraryItem,
            UserStickerStat,
        ],
    )
    _mongodb_initialized = True
    logger.info("[DB] MongoDB {} 已连接", db_name)


def make_pg_context() -> ContextRepository:
    from .repository_pg import PgContextRepository

    return PgContextRepository()


def make_pg_message() -> MessageRepository:
    from .repository_pg import PgMessageRepository

    return PgMessageRepository()


def make_pg_blacklist() -> BlackListRepository:
    from .repository_pg import PgBlackListRepository

    return PgBlackListRepository()


def make_pg_sticker_label():
    from .sticker_label_repository import StickerLabelRepository

    return StickerLabelRepository()


def make_pg_sticker_library():
    from .sticker_library_repository import StickerLibraryRepository

    return StickerLibraryRepository()


def make_pg_user_sticker_stat():
    from .user_sticker_stat_repository import UserStickerStatRepository

    return UserStickerStatRepository()


def make_pg_bot_config() -> ConfigRepository:
    from .repository_pg import PgConfigRepository

    return PgConfigRepository("bot_config", "account")


def make_pg_group_config() -> ConfigRepository:
    from .repository_pg import PgConfigRepository

    return PgConfigRepository("group_config", "group_id")


def make_pg_user_config() -> ConfigRepository:
    from .repository_pg import PgConfigRepository

    return PgConfigRepository("user_config", "user_id")


def make_pg_image_cache() -> ImageCacheRepository:
    from .repository_pg import PgImageCacheRepository

    return PgImageCacheRepository()


def make_sqlite_image_cache_repository() -> ImageCacheRepository:
    from .repository_sqlite import SqliteImageCacheRepository

    return SqliteImageCacheRepository()


def make_sqlite_context() -> ContextRepository:
    from .repository_sqlite import SqliteContextRepository

    return SqliteContextRepository()


def make_sqlite_message() -> MessageRepository:
    from .repository_sqlite import SqliteMessageRepository

    return SqliteMessageRepository()


def make_sqlite_blacklist() -> BlackListRepository:
    from .repository_sqlite import SqliteBlackListRepository

    return SqliteBlackListRepository()


def make_sqlite_bot_config() -> ConfigRepository:
    from .repository_sqlite import SqliteConfigRepository

    return SqliteConfigRepository("bot_config", "account")


def make_sqlite_group_config() -> ConfigRepository:
    from .repository_sqlite import SqliteConfigRepository

    return SqliteConfigRepository("group_config", "group_id")


def make_sqlite_user_config() -> ConfigRepository:
    from .repository_sqlite import SqliteConfigRepository

    return SqliteConfigRepository("user_config", "user_id")


def make_sqlite_admin() -> AdminRepository:
    from .repository_sqlite import SqliteAdminRepository

    return SqliteAdminRepository()


def make_sqlite_acl() -> AclRepository:
    from .repository_sqlite import SqliteAclRepository

    return SqliteAclRepository()


def make_sqlite_sticker_label_repository():
    from .sqlite_storage import get_sqlite_session
    from .sticker_label_repository import StickerLabelRepository

    return StickerLabelRepository(session_factory=get_sqlite_session)


def make_sqlite_sticker_library_repository():
    from .sqlite_storage import get_sqlite_session
    from .sticker_library_repository import StickerLibraryRepository

    return StickerLibraryRepository(session_factory=get_sqlite_session)


def make_sqlite_user_sticker_stat_repository():
    from .sqlite_storage import get_sqlite_session
    from .user_sticker_stat_repository import UserStickerStatRepository

    return UserStickerStatRepository(session_factory=get_sqlite_session)


def make_pg_admin() -> AdminRepository:
    from .repository_pg import PgAdminRepository

    return PgAdminRepository()


def make_pg_acl() -> AclRepository:
    from .repository_pg import PgAclRepository

    return PgAclRepository()


def _cfg_bool(key: str, default: bool = False) -> bool:
    raw = _cfg(key, "true" if default else "false").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _pg_init_failure_looks_like_dropped_connection(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    compact = text.replace(" ", "").replace("_", "")
    return "connectiondoesnotexist" in compact or "connectionwasclosed" in compact or "idleintransaction" in compact


def _pg_init_failure_looks_like_missing_db(exc: BaseException) -> bool:
    if _pg_init_failure_looks_like_dropped_connection(exc):
        return False
    text = f"{type(exc).__name__}: {exc}".lower()
    return (
        "invalidcatalogname" in text.replace(" ", "")
        or "3d000" in text
        or ("does not exist" in text and "database" in text)
    )


async def init_postgresql_db() -> None:
    """初始化 PostgreSQL 连接。

    默认只连 ``PG_DB`` 做建表/迁移，不要求 CREATEDB / 超级用户。
    可选 ``PG_AUTO_CREATE_DB=true``：连维护库 ``postgres`` 并 ``CREATE DATABASE``（本地开发）。
    ``pg_stat_statements`` 在 schema 事务外尝试启用，失败仅降级诊断。

    已初始化则直接返回，避免周期任务在负载下重复 ``create_all``/schema ensure
    （长事务易撞 ``idle_in_transaction_session_timeout``）。
    """
    import re

    from nonebot.log import logger
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from .repository_pg import init_pg, is_pg_initialized, try_enable_pg_stat_statements

    if is_pg_initialized():
        return

    pg_host_raw = _cfg("PG_HOST", "")
    if pg_host_raw:
        host = pg_host_raw
    else:
        host = _cfg("MONGO_HOST", "127.0.0.1")
        if host != "127.0.0.1":
            logger.warning("PostgreSQL host is unset; falling back to the configured MongoDB host.")
    port = int(_cfg("PG_PORT", "5432"))
    user = _cfg("PG_USER", "")
    password = _cfg("PG_PASSWORD", "")
    db_name = _cfg("PG_DB", "PallasBot")
    if not re.match(r"^[A-Za-z0-9_\-]+$", db_name):
        raise ValueError("非法的 PG_DB")
    auth = f"{quote_plus(user)}:{quote_plus(password)}@" if user and password else ""
    base_url = f"postgresql+asyncpg://{auth}{host}:{port}"

    pool_size = int(_cfg("PG_POOL_SIZE", "10"))
    max_overflow = int(_cfg("PG_MAX_OVERFLOW", "20"))
    pool_recycle = int(_cfg("PG_POOL_RECYCLE", "1800"))

    if _cfg_bool("PG_AUTO_CREATE_DB", default=False):
        admin_engine = create_async_engine(f"{base_url}/postgres", isolation_level="AUTOCOMMIT")
        try:
            async with admin_engine.connect() as conn:
                result = await conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :db"), {"db": db_name})
                if result.scalar() is None:
                    logger.info("[DB] PostgreSQL 数据库不存在，正在创建（PG_AUTO_CREATE_DB）")
                    # PG 不支持给 identifier 绑占位符；db_name 已由上方正则约束。
                    await conn.execute(text(f'CREATE DATABASE "{db_name}"'))  # noqa: S608
                    logger.info("[DB] PostgreSQL 数据库已创建")
        finally:
            await admin_engine.dispose()

    engine = create_async_engine(
        f"{base_url}/{db_name}",
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_recycle=pool_recycle,
        pool_pre_ping=True,
        connect_args={"server_settings": pg_session_server_settings()},
    )
    try:
        await init_pg(engine)
    except Exception as exc:
        try:
            await engine.dispose()
        except Exception as dispose_exc:  # noqa: BLE001
            logger.warning("PostgreSQL engine cleanup failed ({})", type(dispose_exc).__name__)
        if _pg_init_failure_looks_like_dropped_connection(exc):
            logger.error(
                "[DB] PostgreSQL 初始化时连接中断；请查 PG 日志与事件循环负载。"
                "默认 idle_in_transaction_session_timeout=15s。异常类型: {}",
                type(exc).__name__,
            )
        elif _pg_init_failure_looks_like_missing_db(exc):
            logger.error(
                "[DB] PostgreSQL 数据库不存在。请确认库已存在，或设置 PG_AUTO_CREATE_DB=true "
                "（需 CREATEDB）。托管 PG 请先手动建库，见 deploy/pg/README.md。异常类型: {}",
                type(exc).__name__,
            )
        else:
            logger.error("[DB] PostgreSQL 初始化失败（异常类型: {}）", type(exc).__name__)
        raise
    if _cfg_bool("PG_STAT_STATEMENTS_ENABLED"):
        await try_enable_pg_stat_statements(engine)
    logger.info(
        "[DB] PostgreSQL 已连接：端口 [{}] | 连接池 [{}] | 回收周期 [{}s]",
        port,
        f"{pool_size}+{max_overflow}",
        pool_recycle,
    )
    try:
        from pallas.core.platform.shard.observability import log_pg_pool_warning_if_needed

        log_pg_pool_warning_if_needed()
    except Exception:
        pass

    try:
        import nonebot

        from pallas.core.foundation.db.pool_diagnostics import bind_pg_pool_diagnostics, start_pg_pool_diagnostics_task

        bind_pg_pool_diagnostics()
        start_pg_pool_diagnostics_task()
    except Exception:
        pass

    try:
        from .image_cache_migration import ensure_image_cache_blob_migration_started

        await ensure_image_cache_blob_migration_started()
    except Exception:
        pass


async def init_sqlite_db() -> None:
    from .sqlite_storage import init_sqlite_storage

    await init_sqlite_storage()


def install_pg_shutdown_hook() -> None:
    """尽早注册 PG 关闭钩子，保证依赖数据库的 on_shutdown 先于其执行。

    NoneBot 逆序执行 on_shutdown（先注册者后执行）：若在 init_db（startup 阶段）
    才注册，数据库会在其它插件收尾前被先关闭，导致 Chat.sync 等报
    “PostgreSQL 尚未初始化”。各进程入口须在插件加载前调用本函数。
    """
    import nonebot

    from .repository_pg import dispose_pg, is_pg_initialized

    driver = nonebot.get_driver()

    @driver.on_shutdown
    async def _dispose_sqlite():
        from .sqlite_storage import dispose_sqlite_storage, is_sqlite_initialized

        if is_sqlite_initialized():
            await dispose_sqlite_storage()

    @driver.on_shutdown
    async def _dispose_pg():
        if is_pg_initialized():
            await dispose_pg()


# 工厂函数


def make_local_context_repository() -> ContextRepository:
    """本地业务库 ContextRepository。"""
    backend = ensure_backend_registered()
    return CONTEXT_REPO_REGISTRY[backend]()


def make_context_repository() -> ContextRepository:
    """根据当前配置的后端返回 ContextRepository；启用语料多源时用 Composite 包装。"""
    from pallas.product.corpus.factory import maybe_wrap_composite

    return maybe_wrap_composite(make_local_context_repository())


def make_message_repository() -> MessageRepository:
    """根据当前配置的后端，返回对应的 MessageRepository 实例。"""
    backend = ensure_backend_registered()
    return MESSAGE_REPO_REGISTRY[backend]()


def make_blacklist_repository() -> BlackListRepository:
    """根据当前配置的后端，返回对应的 BlackListRepository 实例。"""
    backend = ensure_backend_registered()
    return BLACKLIST_REPO_REGISTRY[backend]()


def make_bot_config_repository() -> ConfigRepository:
    """根据当前配置的后端，返回 BotConfig Repository 实例。"""
    backend = ensure_backend_registered()
    return BOT_CONFIG_REPO_REGISTRY[backend]()


async def ensure_bot_config_row(bot_id: int) -> bool:
    """协议连接时为该 QQ 确保 bot_config 行存在。返回是否新建。"""
    repo = make_bot_config_repository()
    _, created = await repo.get_or_create(bot_id, disabled_plugins=[])
    return created


def make_group_config_repository() -> ConfigRepository:
    """根据当前配置的后端，返回 GroupConfig Repository 实例。"""
    backend = ensure_backend_registered()
    return GROUP_CONFIG_REPO_REGISTRY[backend]()


def make_user_config_repository() -> ConfigRepository:
    """根据当前配置的后端，返回 UserConfig Repository 实例。"""
    backend = ensure_backend_registered()
    return USER_CONFIG_REPO_REGISTRY[backend]()


def make_image_cache_repository() -> ImageCacheRepository:
    """根据当前配置的后端，返回 ImageCache Repository 实例。"""
    backend = ensure_backend_registered()
    return IMAGE_CACHE_REPO_REGISTRY[backend]()


def make_admin_repository() -> AdminRepository:
    """根据当前配置的后端，返回 AdminRepository。"""
    backend = ensure_backend_registered()
    if backend not in ADMIN_REPO_REGISTRY:
        raise ValueError(f"后端 {backend!r} 未注册 AdminRepository")
    return ADMIN_REPO_REGISTRY[backend]()


def make_acl_repository() -> AclRepository:
    """根据当前配置的后端，返回 AclRepository。"""
    backend = ensure_backend_registered()
    if backend not in ACL_REPO_REGISTRY:
        raise ValueError(f"后端 {backend!r} 未注册 AclRepository")
    return ACL_REPO_REGISTRY[backend]()


def make_sticker_label_repository():
    """根据当前配置的后端返回表情语义标签仓储。"""
    backend = ensure_backend_registered()
    return STICKER_LABEL_REPO_REGISTRY[backend]()


def make_sticker_library_repository():
    """根据当前配置的后端返回持久表情库元数据仓储。"""
    backend = ensure_backend_registered()
    if backend not in STICKER_LIBRARY_REPO_REGISTRY:
        raise ValueError(f"后端 {backend!r} 未注册 StickerLibraryRepository")
    return STICKER_LIBRARY_REPO_REGISTRY[backend]()


def make_user_sticker_stat_repository():
    """根据当前配置的后端返回群成员图片发送统计仓储。"""
    backend = ensure_backend_registered()
    return USER_STICKER_STAT_REPO_REGISTRY[backend]()


async def init_db(backend: str | None = None) -> None:
    """
    初始化数据库连接。

    根据 backend 参数选择后端，未传入时读取当前 DB_BACKEND 配置。SQLite
    需在配置中明确选择单机后端。
    """
    backend = ensure_backend_registered(backend)
    if backend == "sqlite":
        require_supported_db_backend(backend)
    await INIT_DB_REGISTRY[backend]()


def runtime_storage_ready(backend: str | None = None) -> bool:
    name = normalize_db_backend_name(backend or get_db_backend())
    if name == "sqlite":
        from .sqlite_storage import is_sqlite_initialized

        return is_sqlite_initialized()
    name = require_supported_db_backend(name)
    if name == "postgresql":
        from .repository_pg import is_pg_initialized

        return is_pg_initialized()
    if name == "mongodb":
        return _mongodb_initialized
    raise AssertionError(f"unreachable database backend: {name}")


async def ensure_runtime_storage_ready(backend: str | None = None) -> bool:
    name = normalize_db_backend_name(backend or get_db_backend())
    if runtime_storage_ready(name):
        return False
    async with _runtime_storage_ensure_lock:
        if runtime_storage_ready(name):
            return False
        await init_db(name)
        return True


def reset_mongodb_initialized_flag() -> None:
    """热切换前允许重新 init Mongo。"""
    global _mongodb_initialized
    _mongodb_initialized = False
