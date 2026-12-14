from __future__ import annotations

import pytest
from sqlalchemy import select

from pallas.core.foundation.db.modules import Answer, Context
from pallas.core.foundation.db.repository_pg.schema import (
    BlacklistAuditRow,
    ContextAnswerMessageRow,
    ContextAnswerRow,
    MessageRow,
)
from pallas.core.foundation.db.repository_sqlite import SqliteContextRepository
from pallas.core.foundation.db.sqlite_storage import (
    dispose_sqlite_storage,
    get_sqlite_session,
    init_sqlite_storage,
)


@pytest.fixture
async def sqlite_file(tmp_path):
    path = tmp_path / "corpus.sqlite3"
    await init_sqlite_storage(path)
    try:
        yield path
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_blacklist_audit_is_persisted(sqlite_file, monkeypatch) -> None:
    from pallas.core.foundation.db import blacklist_audit

    monkeypatch.setattr(blacklist_audit, "get_db_backend", lambda: "sqlite")
    await blacklist_audit.record_blacklist_audit(
        target_type="group_user",
        target_id=123456,
        group_id=7001,
        action="ban",
        operator="system:rage",
        reason="automatic block",
        created_at=100,
    )

    async with get_sqlite_session() as session:
        row = (await session.execute(select(BlacklistAuditRow))).scalar_one()
    assert (
        row.target_type,
        row.target_id,
        row.group_id,
        row.action,
        row.operator,
        row.reason,
        row.created_at,
    ) == ("group_user", 123456, 7001, "ban", "system:rage", "automatic block", 100)


@pytest.mark.asyncio
async def test_sqlite_local_hot_aggregation_uses_persisted_corpus(sqlite_file, monkeypatch) -> None:
    from pallas.core.foundation.db import runtime
    from pallas.product.corpus.local_hot import aggregate_local_hot_keywords

    monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
    repo = SqliteContextRepository()
    await repo.insert(
        Context.model_construct(
            keywords="hot[CQ:face,id=1]",
            time=100,
            trigger_count=1,
            clear_time=0,
            answers=[
                Answer(keywords="popular", group_id=1, count=8, time=100, messages=["first[CQ:face,id=2]", "later"]),
                Answer(keywords="group-two", group_id=2, count=5, time=100, messages=["second"]),
            ],
            ban=[],
        )
    )
    await repo.insert(
        Context.model_construct(
            keywords="cool",
            time=100,
            trigger_count=1,
            clear_time=0,
            answers=[Answer(keywords="quiet", group_id=1, count=2, time=100, messages=["quiet reply"])],
            ban=[],
        )
    )

    global_rows = await aggregate_local_hot_keywords(scope="global", limit=10, answers_per_keyword=2)
    group_rows = await aggregate_local_hot_keywords(scope="group", group_id=2, limit=10, answers_per_keyword=2)

    assert global_rows == [
        {
            "keywords": "hot",
            "score": 13,
            "answers": [
                {"answer_keywords": "popular", "message": "first", "count": 8},
                {"answer_keywords": "group-two", "message": "second", "count": 5},
            ],
        },
        {
            "keywords": "cool",
            "score": 2,
            "answers": [{"answer_keywords": "quiet", "message": "quiet reply", "count": 2}],
        },
    ]
    assert group_rows == [
        {
            "keywords": "hot",
            "score": 5,
            "answers": [{"answer_keywords": "group-two", "message": "second", "count": 5}],
        }
    ]


@pytest.mark.asyncio
async def test_sqlite_corpus_backfill_page_uses_keyword_cursor(sqlite_file, monkeypatch) -> None:
    from pallas.core.foundation.db import runtime
    from pallas.product.corpus.backfill import list_local_contexts_page

    monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
    repo = SqliteContextRepository()
    for keyword in ("alpha", "beta", "gamma"):
        await repo.insert(
            Context.model_construct(
                keywords=keyword,
                time=1,
                trigger_count=1,
                clear_time=0,
                answers=[Answer(keywords=f"{keyword}-answer", group_id=1, count=1, time=1, messages=[keyword])],
                ban=[],
            )
        )

    first_page = await list_local_contexts_page(after_keywords="", limit=2)
    second_page = await list_local_contexts_page(after_keywords=first_page[-1].keywords, limit=2)

    assert [row.keywords for row in first_page] == ["alpha", "beta"]
    assert [row.keywords for row in second_page] == ["gamma"]
    assert second_page[0].answers[0].messages == ["gamma"]


@pytest.mark.asyncio
async def test_sqlite_corpus_contamination_cleanup_previews_and_applies(sqlite_file, monkeypatch) -> None:
    from pallas.core.foundation.db import runtime
    from pallas.product.llm.corpus_contamination import run_corpus_contamination_cleanup

    monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
    repo = SqliteContextRepository()
    await repo.insert(
        Context.model_construct(
            keywords="contaminated-context",
            time=1,
            trigger_count=1,
            clear_time=0,
            answers=[
                Answer(
                    keywords="mixed",
                    group_id=1,
                    count=2,
                    time=1,
                    messages=["clean reply", "谢谢您的陪伴"],
                ),
                Answer(
                    keywords="dirty",
                    group_id=2,
                    count=1,
                    time=1,
                    messages=["希望每个庆典都能顺利举行"],
                ),
                Answer(
                    keywords="excluded",
                    group_id=3,
                    count=1,
                    time=1,
                    messages=["流媒体解析bot为您服务"],
                ),
            ],
            ban=[],
        )
    )
    async with get_sqlite_session() as session:
        session.add_all([
            MessageRow(
                group_id=1,
                user_id=2,
                bot_id=3,
                raw_message="谢谢您的陪伴",
                is_plain_text=True,
                plain_text="谢谢您的陪伴，今天也很开心",
                keywords="",
                sender_name="",
                message_id=1,
                reply_to_message_id=None,
                suppressed_by_rage=False,
                time=1,
            ),
            MessageRow(
                group_id=1,
                user_id=2,
                bot_id=3,
                raw_message="流媒体解析bot为您服务",
                is_plain_text=True,
                plain_text="流媒体解析bot为您服务",
                keywords="",
                sender_name="",
                message_id=2,
                reply_to_message_id=None,
                suppressed_by_rage=False,
                time=2,
            ),
        ])
        await session.commit()

    preview = await run_corpus_contamination_cleanup(
        apply=False,
        preview_limit=0,
        clean_message_history=True,
    )
    assert (preview.answer_message_candidates, preview.parent_answer_candidates, preview.message_candidates) == (
        2,
        2,
        1,
    )
    assert preview.deleted_answer_messages == preview.deleted_empty_answers == preview.deleted_message_history == 0

    report = await run_corpus_contamination_cleanup(
        apply=True,
        preview_limit=0,
        clean_message_history=True,
    )
    assert (report.deleted_answer_messages, report.deleted_empty_answers, report.deleted_message_history) == (2, 1, 1)

    context = await repo.find_by_keywords("contaminated-context")
    assert context is not None
    assert {(answer.keywords, tuple(answer.messages)) for answer in context.answers} == {
        ("mixed", ("clean reply",)),
        ("excluded", ("流媒体解析bot为您服务",)),
    }
    async with get_sqlite_session() as session:
        messages = list((await session.execute(select(MessageRow))).scalars().all())
        answer_messages = list((await session.execute(select(ContextAnswerMessageRow))).scalars().all())
        answers = list((await session.execute(select(ContextAnswerRow))).scalars().all())
    assert [row.plain_text for row in messages] == ["流媒体解析bot为您服务"]
    assert len(answer_messages) == 2
    assert len(answers) == 2
