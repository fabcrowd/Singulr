"""Round 12 debugging, cluster cleanup: a banned person who could not be removed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.bot import handlers
from singulr.models import ActionLog, Ban, Profile
from singulr.services import retention
from singulr.services.action_log import Action
from singulr.services.matching import active_account_ban
from singulr.services.waiting import NOT_REMOVED
from tests import test_review_findings
from tests.test_ban_scoping import CHANNEL_A, FP, _add, _profile, _SessionContext
from tests.test_review_findings import ADMIN_A, _app, _channel, _sent
from tests.test_waiting import JOINER, _rows, _wait_row

db = test_review_findings.db


def _ban() -> Ban:
    return Ban(telegram_user_id=JOINER, fingerprint_hash=FP, channel_id=CHANNEL_A)


async def _not_removed(db: AsyncSession, *, days: int) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _ban())
    await _wait_row(
        db, kind=NOT_REMOVED, created_at=datetime.now(UTC) - timedelta(days=days)
    )


def _in_chat(status: str):
    app = _app()
    app.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status=status))
    return app


async def _close(app, db: AsyncSession) -> int:
    return await retention.close_old_requests(app, lambda: _SessionContext(db))


async def _actions(db: AsyncSession) -> list[str]:
    query = select(ActionLog.action).execution_options(populate_existing=True)
    return list((await db.scalars(query)).all())


async def _assert_still_listed(app, db: AsyncSession) -> None:
    assert [(row.telegram_user_id, row.kind) for row in await _rows(db)] == [
        (JOINER, NOT_REMOVED)
    ]
    assert await active_account_ban(db, JOINER, CHANNEL_A) is not None
    assert _sent(app) == []
    app.bot.decline_chat_join_request.assert_not_awaited()
    assert await _actions(db) == []
    held = await handlers._held_people([CHANNEL_A])
    assert [(person.user_id, person.kind) for person in held] == [(JOINER, NOT_REMOVED)]


async def test_a_banned_person_still_in_the_chat_stays_listed(db: AsyncSession) -> None:
    await _not_removed(db, days=15)
    app = _in_chat("member")

    assert await _close(app, db) == 0

    await _assert_still_listed(app, db)


async def test_they_stay_listed_on_every_later_run(db: AsyncSession) -> None:
    await _not_removed(db, days=15)
    app = _in_chat("member")

    assert await _close(app, db) == 0
    assert await _close(app, db) == 0

    await _assert_still_listed(app, db)


async def test_the_wait_ends_once_they_are_out_of_the_chat(db: AsyncSession) -> None:
    await _not_removed(db, days=15)
    app = _in_chat("left")

    assert await _close(app, db) == 1

    assert await _rows(db) == []
    assert await active_account_ban(db, JOINER, CHANNEL_A) is not None
    app.bot.decline_chat_join_request.assert_awaited_once()
    assert [chat for chat, _ in _sent(app)] == [JOINER]
    assert await _actions(db) == [Action.EXPIRED]


async def test_a_held_person_in_the_chat_and_banned_stops_waiting(db: AsyncSession) -> None:
    old = datetime.now(UTC) - timedelta(days=15)
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        _ban(),
        _profile(JOINER, status="held", held_at=old, created_at=old),
    )
    app = _in_chat("member")

    assert await _close(app, db) == 0

    status = select(Profile.status).execution_options(populate_existing=True)
    assert await db.scalar(status) == "left"
    assert await _rows(db) == []
    assert _sent(app) == []


async def test_a_recent_not_removed_wait_is_left_alone(db: AsyncSession) -> None:
    await _not_removed(db, days=13)
    app = _in_chat("member")

    assert await _close(app, db) == 0

    app.bot.get_chat_member.assert_not_awaited()
    await _assert_still_listed(app, db)
