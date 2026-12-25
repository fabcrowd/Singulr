"""Round 1 debugging, cluster misc: hand-off while the bot is down, settings, clean-up, upgrade, appeals."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from telegram.error import BadRequest, Forbidden

from singulr import db as db_module
from singulr.config import Settings, get_settings
from singulr.db import SessionLocal
from singulr.domain.ban_taxonomy import EXISTING_BAN_REASON
from singulr.models import Ban, Profile, WaitingPerson
from singulr.services import retention, waiting
from singulr.services.bans import record_ban
from singulr.services.matching import Decision, active_account_ban
from singulr.services.waiting import NOT_REMOVED
from tests import test_load_pool_hold, test_review_findings
from tests.test_ban_scoping import (
    BANNED,
    CHANNEL_A,
    CHANNEL_B,
    FP,
    _add,
    _profile,
    _SessionContext,
)
from tests.test_e2e_findings import _appeal, _decide
from tests.test_load_pool_hold import JOINER, _ban, _checked
from tests.test_review_findings import ADMIN_A, ADMIN_B, _app, _channel, _sent
from tests.test_waiting import _wait_row

db = test_review_findings.db
world = test_load_pool_hold.world


# --- a hand-off while the configured bot is not running ---------------------------


@pytest.fixture
def bot_down(monkeypatch: pytest.MonkeyPatch):
    """A token is set, but no application is running."""

    def stop() -> None:
        monkeypatch.setenv("BOT_TOKEN", "123456:TEST-token")
        get_settings.cache_clear()
        monkeypatch.setattr("singulr.api.verify.get_application", lambda: None)

    get_settings.cache_clear()
    yield stop
    monkeypatch.undo()
    get_settings.cache_clear()


async def test_a_denial_while_the_bot_is_down_is_listed_for_the_admins(world, bot_down) -> None:
    await world.add(_ban(JOINER))
    link = await world.link()
    bot_down()

    body = await world.precheck(link)

    assert body == {"allowed": False, "reason": "unavailable"}
    assert await world.waiting() == {JOINER: NOT_REMOVED}


@pytest.mark.parametrize("decision", [Decision.APPROVE, Decision.PENDING], ids=["approve", "hold"])
async def test_a_check_while_the_bot_is_down_stays_listed_as_held(
    world, bot_down, monkeypatch, decision
) -> None:
    bot_down()

    body = await _checked(world, monkeypatch, decision)

    assert body == {"decision": "unavailable"}
    assert await world.waiting() == {JOINER: "held"}


@pytest.mark.parametrize("banned", [True, False], ids=["denial", "approve"])
async def test_a_chat_without_the_bot_gets_no_listed_request(
    world, monkeypatch, banned
) -> None:
    def gone(user_id: int):
        raise Forbidden("bot was kicked")

    if banned:
        await world.add(_ban(JOINER))
        link = await world.link()
        world.bot._member = gone
        body = await world.precheck(link)
        assert body == {"allowed": False, "reason": "unavailable"}
    else:
        world.bot._member = gone
        body = await _checked(world, monkeypatch, Decision.APPROVE)
        assert body == {"decision": "unavailable"}

    # A check that admits leaves its held profile, stored before the hand-off; no row is added.
    async with SessionLocal() as session:
        assert (await session.scalars(select(WaitingPerson))).all() == []


# --- TRUSTED_CHANNEL_IDS ----------------------------------------------------------


@pytest.mark.parametrize(
    "value", ["-1001111111111;-1002222222222", "-1001111111111 -1002222222222", "@room"]
)
def test_a_malformed_trusted_list_stops_start_up(value: str) -> None:
    with pytest.raises(ValidationError, match="TRUSTED_CHANNEL_IDS"):
        Settings(trusted_channel_ids=value)


def test_a_well_formed_trusted_list_is_read() -> None:
    settings = Settings(trusted_channel_ids=" -100111, -100222, ")

    assert settings.trusted_channel_id_list == [-100111, -100222]


# --- old requests of a chat the bot was removed from ------------------------------


async def test_old_requests_of_a_chat_without_the_bot_are_closed(db: AsyncSession) -> None:
    old = datetime.now(UTC) - timedelta(days=15)
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(1, status="held", created_at=old))
    await _wait_row(db, 2, created_at=old)
    app = _app()
    app.bot.get_chat_member = AsyncMock(side_effect=Forbidden("bot was kicked"))

    closed = await retention.close_old_requests(app, lambda: _SessionContext(db))

    assert closed == 2
    status = select(Profile.status).execution_options(populate_existing=True)
    assert await db.scalar(status) == "left"
    assert await waiting.waiting_people(db, [CHANNEL_A]) == []
    app.bot.decline_chat_join_request.assert_not_awaited()
    assert _sent(app) == []


async def test_a_refused_decline_in_a_chat_without_the_bot_closes_the_request(
    db: AsyncSession,
) -> None:
    old = datetime.now(UTC) - timedelta(days=15)
    await _add(db, _channel(CHANNEL_A, ADMIN_A))
    await _wait_row(db, 2, created_at=old)
    app = _app()

    async def member(chat_id, user_id):
        if user_id == app.bot.id:
            raise Forbidden("bot is not a member of the channel chat")
        return SimpleNamespace(status="left")

    app.bot.get_chat_member = AsyncMock(side_effect=member)
    app.bot.decline_chat_join_request = AsyncMock(
        side_effect=Forbidden("bot is not a member of the channel chat")
    )

    closed = await retention.close_old_requests(app, lambda: _SessionContext(db))

    assert closed == 1
    assert await waiting.waiting_people(db, [CHANNEL_A]) == []
    assert _sent(app) == []


# --- upgrading the oldest databases -----------------------------------------------


async def test_the_first_schema_versions_gain_every_column(tmp_path, monkeypatch) -> None:
    current = db_module.engine
    old = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'old.db').as_posix()}")
    dropped = {
        "bans": ["category", "severity"],
        "channel_security_settings": ["wizard_completed_at"],
    }
    async with old.begin() as conn:
        await conn.run_sync(db_module.Base.metadata.create_all)
        for table, columns in dropped.items():
            for column in columns:
                await conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
    monkeypatch.setattr(db_module, "engine", old)
    db_module.SessionLocal.configure(bind=old)
    try:
        await db_module.init_db()
        await db_module.init_db()
        async with old.connect() as conn:
            for table, columns in dropped.items():
                rows = (await conn.execute(text(f"PRAGMA table_info({table})"))).fetchall()
                assert set(columns) <= {row[1] for row in rows}
    finally:
        db_module.SessionLocal.configure(bind=current)
        await old.dispose()


# --- an appeal approved by a trusted chat -----------------------------------------


@pytest.fixture
def trusted_b(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
    """Chat B's bans count in every chat."""
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", str(CHANNEL_B))
    get_settings.cache_clear()
    return db


async def _refused_in_a(db: AsyncSession) -> None:
    """A ban in the trusted chat B, then the record that chat A's refusal writes."""
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _channel(CHANNEL_B, ADMIN_B, "Cove"))
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_B)
    await record_ban(
        db,
        telegram_user_id=BANNED,
        channel_id=CHANNEL_A,
        reason=EXISTING_BAN_REASON,
        fingerprint_hash=FP,
        further=True,
    )


async def _unban_in_b(db: AsyncSession, app) -> None:
    await _appeal(app)
    [appeal_id] = (await db.execute(text("SELECT id FROM appeals"))).scalars().all()
    await _decide(f"apl_ok_{CHANNEL_B}_{appeal_id}", ADMIN_B, app)


def _appealing_app():
    app = _app({(CHANNEL_B, ADMIN_B): "administrator"})
    app.bot.unban_chat_member = AsyncMock()
    return app


def _unbanned_in(app) -> list[int]:
    return [call.kwargs["chat_id"] for call in app.bot.unban_chat_member.await_args_list]


async def _chats_still_banning(db: AsyncSession) -> set[int]:
    query = select(Ban.channel_id).where(Ban.status == "active")
    return set(await db.scalars(query))


async def test_a_trusted_chats_appeal_also_lifts_the_refusals_it_caused(
    trusted_b: AsyncSession,
) -> None:
    db = trusted_b
    await _refused_in_a(db)
    app = _appealing_app()

    await _unban_in_b(db, app)

    assert await active_account_ban(db, BANNED, CHANNEL_A) is None
    assert await _chats_still_banning(db) == set()
    assert sorted(_unbanned_in(app)) == sorted([CHANNEL_A, CHANNEL_B])


async def test_a_chats_own_ban_outlives_a_trusted_chats_appeal(trusted_b: AsyncSession) -> None:
    db = trusted_b
    await _refused_in_a(db)
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A, reason="spam")
    app = _appealing_app()

    await _unban_in_b(db, app)

    assert await _chats_still_banning(db) == {CHANNEL_A}
    assert _unbanned_in(app) == [CHANNEL_B]


async def test_a_refusal_stays_when_telegram_will_not_unban_there(
    trusted_b: AsyncSession,
) -> None:
    db = trusted_b
    await _refused_in_a(db)
    app = _appealing_app()

    async def unban(**kwargs):
        if kwargs["chat_id"] == CHANNEL_A:
            raise BadRequest("Not enough rights")

    app.bot.unban_chat_member.side_effect = unban

    await _unban_in_b(db, app)

    # The record is what lets the next /appeal reach chat A's admins.
    assert await _chats_still_banning(db) == {CHANNEL_A}
