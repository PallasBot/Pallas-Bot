"""
跨后端切换测试：注册一个纯内存的 fake backend，验证通过 DB_BACKEND 切换时，
make_*_repository 工厂会返回该后端的实例，保护"切换后端不需要改业务代码"契约。
"""

from __future__ import annotations

import pytest

from pallas.core.foundation.db.repository import ContextRepositoryExistenceMixin


@pytest.mark.asyncio
async def test_mongo_prune_uses_stored_trigger_count_and_preserves_learned_answers(beanie_fixture):
    from pallas.core.foundation.db.modules import Answer, Context
    from pallas.core.foundation.db.repository_impl import MongoContextRepository

    repo = MongoContextRepository()
    await repo.insert(
        Context(
            keywords="popular",
            count=101,
            clear_time=100,
            answers=[
                Answer(keywords="old", group_id=1, time=50),
                Answer(keywords="keep", group_id=1, time=50, count=2, messages=["learned"]),
            ],
        )
    )
    await repo.prune_answers(100, 50, 150)
    result = await repo.find_by_keywords("popular")
    assert result.clear_time == 150
    assert [(answer.keywords, answer.messages) for answer in result.answers] == [("keep", ["learned"])]


class _FakeContextRepo(ContextRepositoryExistenceMixin):
    async def find_by_keywords(self, keywords):  # noqa: ARG002
        return None

    async def save(self, context):  # noqa: ARG002
        return None

    async def insert(self, context):  # noqa: ARG002
        return None

    async def delete_expired(self, expiration, threshold):  # noqa: ARG002
        return None

    async def prune_answers(self, trigger_threshold, expiration, clear_time):  # noqa: ARG002
        return None

    async def upsert_answer(self, keywords, group_id, answer_keywords, answer_time, message, append_on_existing):  # noqa: ARG002
        return None

    async def replace_answers(self, keywords, answers, clear_time):  # noqa: ARG002
        return None

    async def append_ban(self, keywords, ban):  # noqa: ARG002
        return None

    async def find_ban_reply_target(self, group_id, reply_message):  # noqa: ARG002
        return None


class _FakeMessageRepo:
    async def bulk_insert(self, messages):  # noqa: ARG002
        return None


class _FakeBlackListRepo:
    async def find_all(self):
        return []

    async def upsert_answers(self, group_id, answers):  # noqa: ARG002
        return None

    async def upsert_answers_reserve(self, group_id, answers):  # noqa: ARG002
        return None

    async def upsert_many_blacklist(self, entries):  # noqa: ARG002
        return None


async def _fake_init():
    return None


@pytest.fixture
def fake_backend():
    """注册名为 'fake' 的内存后端，测试结束后清理。"""
    from pallas.core.foundation.db import (
        BLACKLIST_REPO_REGISTRY,
        CONTEXT_REPO_REGISTRY,
        INIT_DB_REGISTRY,
        MESSAGE_REPO_REGISTRY,
        register_backend,
    )

    register_backend(
        "fake",
        _FakeContextRepo,
        _FakeMessageRepo,
        _FakeBlackListRepo,
        _fake_init,
    )
    try:
        yield "fake"
    finally:
        CONTEXT_REPO_REGISTRY.pop("fake", None)
        MESSAGE_REPO_REGISTRY.pop("fake", None)
        BLACKLIST_REPO_REGISTRY.pop("fake", None)
        INIT_DB_REGISTRY.pop("fake", None)


def _set_db_backend(monkeypatch, backend: str) -> None:
    """同时覆盖 nonebot driver config 与 env，兼容 get_db_backend 的双源读取。

    get_db_backend() 优先从 nonebot.get_driver().config.db_backend 读取，fallback 到
    DB_BACKEND 环境变量；.env 里若已设置 DB_BACKEND，nonebot 启动时会把它写进 config，
    单纯 monkeypatch.setenv 不会生效。
    """
    import nonebot

    monkeypatch.setenv("DB_BACKEND", backend)
    try:
        cfg = nonebot.get_driver().config
        monkeypatch.setattr(cfg, "db_backend", backend, raising=False)
    except Exception:
        pass


def test_factories_switch_by_db_backend_env(monkeypatch, fake_backend):
    """当 DB_BACKEND=fake 时，所有 Repository 工厂应返回 fake 实例。"""
    from pallas.core.foundation.db import (
        make_blacklist_repository,
        make_local_context_repository,
        make_message_repository,
    )

    _set_db_backend(monkeypatch, fake_backend)

    ctx = make_local_context_repository()
    msg = make_message_repository()
    bl = make_blacklist_repository()

    assert isinstance(ctx, _FakeContextRepo)
    assert isinstance(msg, _FakeMessageRepo)
    assert isinstance(bl, _FakeBlackListRepo)


def test_unknown_backend_raises(monkeypatch):
    """未注册的后端应抛 ValueError，明确提示已注册的后端列表。"""
    from pallas.core.foundation.db import make_context_repository

    _set_db_backend(monkeypatch, "nonexistent-backend")

    with pytest.raises(ValueError, match="不支持的数据库后端"):
        make_context_repository()


@pytest.mark.asyncio
async def test_init_db_dispatches_to_registered_backend(fake_backend, monkeypatch):
    """init_db 应根据 backend 参数分发到对应后端的 init 函数。"""
    from pallas.core.foundation.db import INIT_DB_REGISTRY, init_db

    calls: list[str] = []

    async def fake_init() -> None:
        calls.append(str(fake_backend))

    monkeypatch.setitem(INIT_DB_REGISTRY, fake_backend, fake_init)
    await init_db(backend=fake_backend)
    assert calls == [fake_backend]


@pytest.mark.asyncio
async def test_ensure_runtime_storage_ready_skips_initialized_postgresql(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.foundation import db as db_mod

    calls: list[str] = []

    async def fake_init_db(backend: str | None = None) -> None:
        calls.append(str(backend))

    monkeypatch.setattr(db_mod, "init_db", fake_init_db)
    monkeypatch.setattr("pallas.core.foundation.db.repository_pg.is_pg_initialized", lambda: True)

    await db_mod.ensure_runtime_storage_ready("postgresql")

    assert calls == []


@pytest.mark.asyncio
async def test_ensure_runtime_storage_ready_initializes_unready_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.foundation import db as db_mod

    calls: list[str] = []

    async def fake_init_db(backend: str | None = None) -> None:
        calls.append(str(backend))

    monkeypatch.setattr(db_mod, "init_db", fake_init_db)
    monkeypatch.setattr("pallas.core.foundation.db.repository_pg.is_pg_initialized", lambda: False)

    await db_mod.ensure_runtime_storage_ready("postgresql")

    assert calls == ["postgresql"]
