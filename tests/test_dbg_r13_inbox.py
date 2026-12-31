import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import Bot, Chat, ChatJoinRequest, Update, User

from singulr import db
from singulr.bot.inbox import JoinQueue
from singulr.models import JoinInbox


def _join_update():
    request = ChatJoinRequest(
        Chat(-5, "supergroup"), User(7, "Tester", False), datetime.now(UTC), 99
    )
    return Update(42, chat_join_request=request)


@pytest.mark.asyncio
async def test_a_commit_that_succeeds_and_then_raises_still_queues_the_update(app_db, monkeypatch):
    real_commit, failures = AsyncSession.commit, [ConnectionResetError()]

    async def commit(session):
        await real_commit(session)
        if failures:
            raise failures.pop()

    async def sleep(delay):
        pass

    monkeypatch.setattr(AsyncSession, "commit", commit)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    queue = JoinQueue(Bot("123:fake"))
    await queue.put(_join_update())
    assert not failures
    assert queue.qsize() == 1
    async with db.SessionLocal() as session:
        assert list(await session.scalars(select(JoinInbox.update_id))) == [42]


@pytest.mark.asyncio
async def test_a_redelivered_update_is_still_not_queued_twice(app_db):
    async with db.SessionLocal() as session:
        session.add(JoinInbox(bot_id=123, update_id=42, payload="{}"))
        await session.commit()
    queue = JoinQueue(Bot("123:fake"))
    await queue.put(_join_update())
    assert queue.qsize() == 0
