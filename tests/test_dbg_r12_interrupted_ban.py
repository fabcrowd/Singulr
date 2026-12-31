"""Round 12: a stop between an admin's stored ban and the removal (`tests/e2e/EXPECTATIONS.md`)."""

from __future__ import annotations

import json

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from singulr import db
from singulr.bot import handlers
from singulr.models import Ban, WaitingPerson
from singulr.services import bans
from singulr.services.waiting import APPEAL, NOT_REMOVED, REFUSING, forget_waiting
from tests import test_action_log_flows as flows

world = flows.world

HELD_ONE = flows.EVADER
MEMBER = flows.CLEAN
INTERRUPTED = ("held", "A refusal was interrupted by a restart.")


@pytest_asyncio.fixture
async def app_db(tmp_path, monkeypatch):
    """A database file in place of the shared one-connection memory database.

    There the alert sender, which runs beside a handler, ends its session on the same
    connection and can throw away what the handler has not committed yet.
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'app.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(db.Base.metadata.create_all)
    shared = db.engine
    monkeypatch.setattr(db, "engine", engine)
    db.SessionLocal.configure(bind=engine)
    yield
    db.SessionLocal.configure(bind=shared)
    await engine.dispose()


class Stopped(BaseException):
    """The process ends here: no `except Exception` in the product takes it."""


async def _stop(*_args, **_kwargs):
    raise Stopped


async def _waiting(user_id: int) -> list[str]:
    async with db.SessionLocal() as session:
        return list(
            await session.scalars(
                select(WaitingPerson.kind).where(WaitingPerson.telegram_user_id == user_id)
            )
        )


async def _bans(user_id: int) -> list[str]:
    async with db.SessionLocal() as session:
        return list(
            await session.scalars(select(Ban.status).where(Ban.telegram_user_id == user_id))
        )


async def _listed(world) -> list[tuple[int, str]]:
    """What /held shows for the chat."""
    return [(p.user_id, p.kind) for p in await handlers._held_people([world.chat])]


async def _rows(world, after: int) -> list[tuple[str, str]]:
    return [(r.action, r.reason) for r in (await world.log())[after:]]


async def _hold(world) -> int:
    """A held join requester with a card; returns the number of log rows so far."""
    await world.install()
    await world._held(HELD_ONE)
    return len(await world.log())


async def _deny(world) -> None:
    await world.tap("Deny & Ban", f"_{HELD_ONE}")


async def _join(world) -> int:
    await world.install()
    await world.clean_join()
    return len(await world.log())


async def _ban_flow(world) -> None:
    target = f"{world.chat}_{MEMBER}"
    await world.press(f"ban_{target}", chat_id=flows.STAFF)
    await world.press(f"ban_cat_spam_{target}", chat_id=flows.STAFF)
    await world.press(f"ban_sev_high_0_{target}", chat_id=flows.STAFF)


_CASES = [
    pytest.param(_hold, _deny, HELD_ONE, "publish_ban", id="deny-publish"),
    pytest.param(_hold, _deny, HELD_ONE, "notify_user_denied", id="deny-notify"),
    pytest.param(_join, _ban_flow, MEMBER, "publish_ban", id="ban-flow-publish"),
]


@pytest.mark.parametrize(("arrange", "act", "person", "stops_in"), _CASES)
async def test_a_stop_after_the_ban_leaves_the_person_listed_after_the_restart(
    world, monkeypatch, arrange, act, person, stops_in
):
    before = await arrange(world)
    monkeypatch.setattr(handlers, stops_in, _stop)
    with pytest.raises(Stopped):
        await act(world)

    await world.app.update_queue.restore()

    assert await _listed(world) == [(person, NOT_REMOVED)]
    assert "active" in await _bans(person)
    rows = await _rows(world, before)
    assert [action for action, _ in rows] == ["banned", "held"]
    assert rows[1] == INTERRUPTED
    assert world.made("banChatMember") == []


@pytest.mark.parametrize(("arrange", "act", "person", "stops_in"), _CASES)
async def test_the_marker_is_hidden_while_the_decision_is_in_progress(
    world, monkeypatch, arrange, act, person, stops_in
):
    await arrange(world)
    monkeypatch.setattr(handlers, stops_in, _stop)
    with pytest.raises(Stopped):
        await act(world)

    assert await _waiting(person) == [REFUSING]
    assert await _listed(world) == []


async def test_a_successful_removal_leaves_nothing_waiting(world):
    before = await _hold(world)

    await _deny(world)

    assert await _waiting(HELD_ONE) == []
    assert [action for action, _ in await _rows(world, before)] == ["banned"]
    assert world.made("banChatMember") == [HELD_ONE]


async def test_a_refused_removal_stays_listed(world, monkeypatch):
    before = await _hold(world)
    real = world.request

    async def refusing(request, url, method, request_data=None):
        if url.endswith("/banChatMember"):
            body = {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: not enough rights to restrict/unrestrict chat member",
            }
            return 400, json.dumps(body).encode()
        return await real(request, url, method, request_data)

    monkeypatch.setattr(world, "request", refusing)
    await _deny(world)

    assert await _listed(world) == [(HELD_ONE, NOT_REMOVED)]
    rows = await _rows(world, before)
    assert [action for action, _ in rows] == ["banned", "held"]
    assert rows[1] == ("held", "Banned, but could not be removed from the chat")
    [person] = await handlers._held_people([world.chat])
    assert person.name == f"P{HELD_ONE}"


async def test_a_ban_that_cannot_be_stored_leaves_no_marker(world, monkeypatch):
    before = await _hold(world)
    said = world.texts(flows.STAFF)

    async def broken(*_args, **_kwargs):
        raise SQLAlchemyError("disk full")

    # Inside the ban write: the marker is already flushed and nothing is committed.
    monkeypatch.setattr(bans, "_upsert_ban_for_fingerprint", broken)
    await _deny(world)

    assert await _bans(HELD_ONE) == []
    assert await _waiting(HELD_ONE) == []
    assert await _listed(world) == [(HELD_ONE, "held")]
    assert await _rows(world, before) == []
    # As today: the press is acknowledged and the admin is told nothing.
    assert world.texts(flows.STAFF) == said


@pytest.mark.parametrize(
    ("kind", "after"), [(APPEAL, APPEAL), ("undecided", REFUSING), (None, REFUSING)]
)
async def test_the_marker_and_the_row_a_person_already_has(app_db, kind, after):
    from singulr.services.waiting import mark_refusing

    if kind:
        async with db.SessionLocal() as session:
            session.add(
                WaitingPerson(channel_id=-500, telegram_user_id=7, kind=kind, name="Old")
            )
            await session.commit()

    async with db.SessionLocal() as session:
        await mark_refusing(session, -500, 7, "New", "new")
        # What the ban write does next.
        await forget_waiting(session, -500, 7, preserve_refusal=True)
        await session.commit()

    async with db.SessionLocal() as session:
        [row] = await session.scalars(select(WaitingPerson))
    assert (row.kind, row.name, row.username) == (
        (after, "Old", None) if kind else (after, "New", "new")
    )
