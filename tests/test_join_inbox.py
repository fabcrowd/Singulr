from datetime import UTC, datetime

import pytest
from telegram import Bot, Chat, ChatJoinRequest, Update, User

from singulr.bot.inbox import JoinQueue


@pytest.mark.asyncio
async def test_restart_and_duplicate(app_db):
    bot = Bot("123:fake")
    request = ChatJoinRequest(
        Chat(-5, "supergroup"), User(7, "Tester", False), datetime.now(UTC), 99
    )
    update = Update(42, chat_join_request=request)
    queue = JoinQueue(bot)
    await queue.put(update)
    await queue.put(update)
    assert queue.qsize() == 1
    restarted = JoinQueue(bot)
    await restarted.restore()
    recovered = restarted.get_nowait()
    assert recovered.chat_join_request.user_chat_id == 99
    assert recovered.chat_join_request.from_user.id == 7
    await restarted.finish(42)
    after = JoinQueue(bot)
    await after.restore()
    await after.put(update)
    assert after.empty()


@pytest.mark.asyncio
async def test_unreachable_database_is_retried_until_stored(app_db, monkeypatch):
    import asyncio

    from sqlalchemy import select

    from singulr import db
    from singulr.models import JoinInbox

    bot = Bot("123:fake")
    request = ChatJoinRequest(
        Chat(-5, "supergroup"), User(7, "Tester", False), datetime.now(UTC), 99
    )
    real_session, delays, failures = db.SessionLocal, [], [ConnectionRefusedError()] * 7

    def session():
        if failures:
            raise failures.pop()
        return real_session()

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(db, "SessionLocal", session)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    queue = JoinQueue(bot)
    await queue.put(Update(42, chat_join_request=request))
    assert queue.qsize() == 1
    assert delays == [1, 2, 4, 8, 16, 30, 30]
    async with real_session() as check:
        assert list(await check.scalars(select(JoinInbox.update_id))) == [42]


@pytest.mark.asyncio
async def test_cancel_while_retrying_queues_nothing(app_db, monkeypatch):
    import asyncio

    from singulr import db

    bot = Bot("123:fake")
    request = ChatJoinRequest(
        Chat(-5, "supergroup"), User(7, "Tester", False), datetime.now(UTC), 99
    )
    retrying = asyncio.Event()

    def session():
        raise ConnectionRefusedError

    async def sleep(delay):
        retrying.set()
        await asyncio.get_running_loop().create_future()

    monkeypatch.setattr(db, "SessionLocal", session)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    queue = JoinQueue(bot)
    task = asyncio.create_task(queue.put(Update(42, chat_join_request=request)))
    await asyncio.wait_for(retrying.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert queue.empty()


@pytest.mark.asyncio
async def test_account_lock_is_shared_only_for_same_target():
    from singulr.services.moderation import account_lock

    async with account_lock(42):
        assert account_lock(42).locked()
        assert not account_lock(43).locked()
    assert not account_lock(42).locked()


@pytest.mark.asyncio
async def test_missing_post_right_is_reported():
    from unittest.mock import AsyncMock, MagicMock

    from singulr.bot.chat_setup import ROLE_LOG, _with_rights_notes
    from singulr.models import ChatRole

    row = ChatRole(chat_id=-100, title="Audit", role=ROLE_LOG, chat_type="channel")
    bot = MagicMock()
    bot.get_chat_member = AsyncMock(return_value=MagicMock(
        status="administrator", can_post_messages=False
    ))
    assert "Audit" in await _with_rights_notes(bot, [row], "")


@pytest.mark.asyncio
async def test_failed_ban_evidence_is_scoped_and_cleared(app_db):
    from singulr.bot.handlers import _retry_evidence
    from singulr.db import SessionLocal
    from singulr.services.waiting import LINK_SENT, NOT_REMOVED, record_waiting

    data = {"fingerprint_hash": "original", "category": "other", "severity": "high"}
    await record_waiting(-1, 77, NOT_REMOVED, "", None, evidence=data)
    async with SessionLocal() as session:
        assert (await _retry_evidence(session, 77, -1))["fingerprint_hash"] == "original"
        assert not await _retry_evidence(session, 77, -2)
    await record_waiting(-1, 77, LINK_SENT, "", None)
    async with SessionLocal() as session:
        assert not await _retry_evidence(session, 77, -1)


@pytest.mark.asyncio
async def test_interrupted_decision_goes_to_manual_review(app_db):
    from types import SimpleNamespace

    from singulr.db import SessionLocal
    from singulr.services.waiting import (
        LINK_SENT, NOT_REMOVED, UNDECIDED, checkpoint_decision, record_waiting,
        recover_decisions, waiting_people,
    )

    for uid in (1, 2):
        await record_waiting(-4, uid, LINK_SENT, "", None)
        async with SessionLocal() as session:
            token = SimpleNamespace(channel_id=-4, telegram_user_id=uid)
            await checkpoint_decision(session, token, blocked=uid == 1)
            await session.commit()
    async with SessionLocal() as session:
        assert not await waiting_people(session, [-4])
        await recover_decisions(session)
        rows = await waiting_people(session, [-4])
        assert {r.user_id: r.kind for r in rows} == {1: NOT_REMOVED, 2: UNDECIDED}
