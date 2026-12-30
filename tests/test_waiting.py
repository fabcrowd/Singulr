"""A person who waits for an admin is never invisible: it rests on stored state."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from telegram import ChatMemberLeft, ChatMemberMember, Update
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

from singulr import main
from singulr.bot import chat_setup, handlers
from singulr.config import get_settings
from singulr.db import Base, _apply_schema_patches
from singulr.models import ChatRole, MessageLog, Profile, WaitingPerson
from singulr.services import outbound, retention, telegram_actions, waiting
from singulr.services.chat_scope import of_this_chat
from singulr.services.identity import is_known_in_chat
from singulr.services.markers import PRIVATE_CARD_MARK
from singulr.services.outbound import Destination, sender
from singulr.services.watcher import ALERT_MARK
from tests import telegram_fake as fake
from tests import test_review_findings
from tests.test_ban_scoping import (
    BOT_ID,
    CHANNEL_A,
    OPS_CHAT,
    _add,
    _member_update,
    _profile,
    _SessionContext,
)
from tests.test_review_findings import ADMIN_A, _app, _channel, _query, _replies, _sent
from tests.verify_helpers import delivered_alerts, drain_alerts

db = test_review_findings.db

JOINER = 4001
NOT_SENT_REASON = "I could not send this person a link."
LATE_REASON = "This person asked to join while I was not running."
GONE = "This person is no longer waiting. They can ask to join again."
DECLINED = "Declined. They can ask to join again and will get a link."
ONE_WAITING = "1 person is waiting for your decision. Send /held to go through them."


def _admin_app() -> MagicMock:
    app = _app({(CHANNEL_A, ADMIN_A): "administrator"})
    app.job_queue = None
    return app


async def _wait_row(db: AsyncSession, user_id: int = JOINER, **overrides) -> None:
    values = {
        "channel_id": CHANNEL_A,
        "telegram_user_id": user_id,
        "kind": waiting.LINK_NOT_SENT,
        "name": "Jo Doe",
        "username": "jo",
        "created_at": datetime.now(UTC) - timedelta(minutes=5),
    }
    values.update(overrides)
    await _add(db, WaitingPerson(**values))


async def _rows(db: AsyncSession) -> list[WaitingPerson]:
    result = await db.scalars(
        select(WaitingPerson)
        .order_by(WaitingPerson.telegram_user_id)
        .execution_options(populate_existing=True)
    )
    return list(result.all())


def _join_request(app: MagicMock, *, age: timedelta = timedelta(0)) -> tuple:
    update = MagicMock()
    request = update.chat_join_request
    request.chat.id = CHANNEL_A
    request.date = datetime.now(UTC) - age
    request.from_user = SimpleNamespace(
        id=JOINER, first_name="Jo", last_name="Doe", username="jo", language_code="en"
    )
    context = MagicMock()
    context.application = app
    return update, context


def _no_dm(app: MagicMock, error: Exception | None = None) -> None:
    async def send(**kwargs):
        if kwargs["chat_id"] == JOINER:
            raise error or Forbidden("blocked")

    app.bot.send_message.side_effect = send


# --- schema ---------------------------------------------------------------------


async def test_one_waiting_row_per_person_and_chat(db: AsyncSession) -> None:
    await _wait_row(db)
    with pytest.raises(IntegrityError):
        await _wait_row(db)
    await db.rollback()


async def test_old_profiles_gain_the_announced_time_and_the_waiting_table(tmp_path) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///" + (tmp_path / "old.db").as_posix())
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("ALTER TABLE profiles DROP COLUMN announced_at"))
        await conn.execute(text("DROP TABLE waiting_people"))
    for _ in range(2):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await _apply_schema_patches(conn)
    async with engine.connect() as conn:
        columns = (await conn.execute(text("PRAGMA table_info(profiles)"))).fetchall()
        assert "announced_at" in {row[1] for row in columns}
        assert (await conn.execute(text("SELECT count(*) FROM waiting_people"))).scalar() == 0
    await engine.dispose()


async def test_postgres_takes_no_lock_to_drop_what_is_not_there() -> None:
    statements: list[str] = []
    conn = MagicMock()
    conn.dialect.name = "postgresql"

    async def execute(statement):
        statements.append(str(statement))

    conn.execute = execute
    await _apply_schema_patches(conn)

    drops = [s for s in statements if "DROP CONSTRAINT" in s]
    assert drops
    assert all(s.startswith("DO $$") and "IF EXISTS (SELECT 1 FROM pg_" in s for s in drops)
    assert not [s for s in statements if s.startswith("DROP INDEX IF EXISTS uq_profiles")]
    assert any("announced_at TIMESTAMPTZ" in s for s in statements)


# --- who is recorded, and when they count as announced ---------------------------


async def test_a_joiner_with_no_link_is_stored_and_announced_on_delivery(
    db: AsyncSession,
) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A))
    app = _admin_app()
    _no_dm(app)

    await handlers.on_join_request(*_join_request(app))
    assert OPS_CHAT in await delivered_alerts()

    [row] = await _rows(db)
    assert (row.kind, row.name, row.username) == (waiting.LINK_NOT_SENT, "Jo Doe", "jo")
    assert row.announced_at is not None


async def test_a_lost_alert_leaves_the_joiner_unannounced(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A))
    app = _admin_app()
    app.bot.send_message.side_effect = Forbidden("blocked")

    await handlers.on_join_request(*_join_request(app))
    assert await delivered_alerts() == []

    [row] = await _rows(db)
    assert row.announced_at is None


async def test_a_late_request_is_stored_at_once(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A))
    app = _admin_app()

    await handlers.on_join_request(*_join_request(app, age=timedelta(hours=1)))
    assert await delivered_alerts() == [OPS_CHAT]

    [row] = await _rows(db)
    assert row.kind == waiting.LATE_REQUEST
    assert row.announced_at is not None


@pytest.mark.parametrize("delivered", [True, False])
async def test_a_held_card_marks_the_profile_only_when_delivered(
    db: AsyncSession, delivered: bool
) -> None:
    await _add(db, _profile(JOINER, status="held"))
    app = _admin_app()
    if not delivered:
        app.bot.send_message.side_effect = Forbidden("blocked")

    await telegram_actions.log_to_ops_channel(
        app, "PENDING_REVIEW", channel_id=CHANNEL_A, user_id=JOINER
    )
    assert bool(await delivered_alerts()) is delivered

    marked = await db.scalar(select(Profile.announced_at))
    assert (marked is not None) is delivered


@pytest.mark.parametrize("delivered", [True, False])
async def test_the_digest_marks_the_people_it_counted(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, delivered: bool
) -> None:
    monkeypatch.setattr(telegram_actions, "HELD_CARDS_BEFORE_DIGEST", 0)
    await _add(db, _profile(1, status="held"), _profile(2, status="held"))
    app = _admin_app()
    if not delivered:
        app.bot.send_message.side_effect = Forbidden("blocked")

    for user_id in (1, 2):
        await telegram_actions.log_to_ops_channel(
            app, "PENDING_REVIEW", channel_id=CHANNEL_A, user_id=user_id
        )
    await drain_alerts()

    marks = (await db.scalars(select(Profile.announced_at))).all()
    assert [mark is not None for mark in marks] == [delivered, delivered]


# --- /held ----------------------------------------------------------------------


def _held_command(app: MagicMock) -> tuple:
    update = MagicMock()
    update.effective_chat.id = OPS_CHAT
    update.effective_chat.type = "supergroup"
    update.effective_user.id = ADMIN_A
    update.message.sender_chat = None
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.application = app
    return update, context


def _cards(app: MagicMock) -> list[tuple[str, list[str]]]:
    return [
        (
            c.kwargs["text"],
            [b.callback_data for row in c.kwargs["reply_markup"].inline_keyboard for b in row],
        )
        for c in app.bot.send_message.await_args_list
        if c.kwargs.get("reply_markup")
    ]


async def test_held_lists_everyone_who_waits_oldest_first(db: AsyncSession) -> None:
    now = datetime.now(UTC)
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        ChatRole(chat_id=OPS_CHAT, role="ops", attached_channel_id=CHANNEL_A),
        _profile(1, status="held", created_at=now - timedelta(days=15)),
    )
    await _wait_row(db, 2, created_at=now - timedelta(days=2))
    await _wait_row(db, 3, kind=waiting.LATE_REQUEST, created_at=now - timedelta(days=1))
    app = _admin_app()

    await handlers.held_command(*_held_command(app))
    assert await delivered_alerts() == [OPS_CHAT] * 4

    cards = _cards(app)
    assert [buttons[0] for _, buttons in cards] == [
        f"permit_{CHANNEL_A}_1",
        f"letin_{CHANNEL_A}_2",
        f"letin_{CHANNEL_A}_3",
    ]
    assert cards[1][1] == [f"letin_{CHANNEL_A}_2", f"decline_{CHANNEL_A}_2"]
    assert NOT_SENT_REASON in cards[1][0] and "Jo Doe (@jo)" in cards[1][0]
    assert LATE_REASON in cards[2][0]
    assert all(len(b.encode()) <= 64 for _, buttons in cards for b in buttons)
    assert all(row.announced_at for row in await _rows(db))
    assert await db.scalar(select(Profile.announced_at)) is not None


async def test_held_cards_that_fail_leave_people_unannounced(db: AsyncSession) -> None:
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        ChatRole(chat_id=OPS_CHAT, role="ops", attached_channel_id=CHANNEL_A),
    )
    await _wait_row(db)
    app = _admin_app()
    app.bot.send_message.side_effect = Forbidden("blocked")

    await handlers.held_command(*_held_command(app))
    assert await delivered_alerts() == []

    assert (await _rows(db))[0].announced_at is None


async def test_an_anonymous_admin_can_use_held_in_the_alerts_chat(
    app_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CHANNEL_ID", str(CHANNEL_A))
    monkeypatch.setenv("ADMIN_OPS_CHAT_ID", str(fake.GROUP))
    app, calls = await fake.built_app(monkeypatch)
    await waiting.record_waiting(CHANNEL_A, JOINER, waiting.LINK_NOT_SENT, "Jo", None)
    group = {"id": fake.GROUP, "type": "supergroup", "title": "t"}
    message = {
        "message_id": 9,
        "date": int(time.time()),
        "chat": group,
        "from": {"id": 1087968824, "is_bot": True, "first_name": "Group"},
        "sender_chat": group,
        "text": "/held",
        "entities": [{"type": "bot_command", "offset": 0, "length": 5}],
    }
    calls.clear()

    await app.process_update(Update.de_json({"update_id": 90, "message": message}, app.bot))
    assert await delivered_alerts() == [fake.GROUP] * 2

    assert calls.to(fake.GROUP) == ["sendMessage", "sendMessage"]
    await app.shutdown()


# --- the two buttons ------------------------------------------------------------


async def _press(data: str, app: MagicMock, user_id: int = ADMIN_A) -> list[str]:
    update, context = _query(data, user_id, app)
    await handlers.on_callback(update, context)
    return _replies(update)


async def test_let_in_without_a_check(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    admit = AsyncMock()
    monkeypatch.setattr(handlers, "grant_access", admit)
    await _wait_row(db)
    app = _admin_app()
    app.bot.get_chat.return_value = SimpleNamespace(title="Harbor")

    replies = await _press(f"letin_{CHANNEL_A}_{JOINER}", app)

    admit.assert_awaited_once_with(app, CHANNEL_A, JOINER)
    assert replies == ["Approved. They are in Harbor."]
    assert await _rows(db) == []


async def test_let_in_without_a_request(db: AsyncSession) -> None:
    await _wait_row(db)
    app = _admin_app()
    app.bot.approve_chat_join_request.side_effect = BadRequest("Hide_requester_missing")

    assert await _press(f"letin_{CHANNEL_A}_{JOINER}", app) == [GONE]
    assert await _rows(db) == []
    assert await _press(f"letin_{CHANNEL_A}_{JOINER}", app) == [GONE]


async def test_decline(db: AsyncSession) -> None:
    await _wait_row(db)
    app = _admin_app()

    assert await _press(f"decline_{CHANNEL_A}_{JOINER}", app) == [DECLINED]

    app.bot.decline_chat_join_request.assert_awaited_once_with(chat_id=CHANNEL_A, user_id=JOINER)
    assert await _rows(db) == []


async def test_decline_without_a_request(db: AsyncSession) -> None:
    await _wait_row(db)
    app = _admin_app()
    app.bot.decline_chat_join_request.side_effect = BadRequest("Hide_requester_missing")

    assert await _press(f"decline_{CHANNEL_A}_{JOINER}", app) == [GONE]
    assert await _rows(db) == []


@pytest.mark.parametrize("prefix", ["letin", "decline"])
async def test_the_buttons_are_for_admins(db: AsyncSession, prefix: str) -> None:
    await _wait_row(db)
    app = _admin_app()

    replies = await _press(f"{prefix}_{CHANNEL_A}_{JOINER}", app, user_id=4242)

    assert replies == [handlers.NOT_ADMIN_TEXT]
    assert len(await _rows(db)) == 1


# --- leaving the table ----------------------------------------------------------


@pytest.mark.parametrize("decision", ["approve", "pending", "block"])
async def test_a_verification_decision_ends_the_link_wait(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    monkeypatch.setattr(handlers, "_admit_and_tell", AsyncMock())
    await _wait_row(db)
    app = _admin_app()

    await handlers.apply_verification_decision(
        app, decision=decision, telegram_user_id=JOINER, channel_id=CHANNEL_A
    )
    await drain_alerts()

    assert await _rows(db) == []


@pytest.mark.parametrize("new", [ChatMemberLeft, ChatMemberMember])
async def test_leaving_or_joining_ends_the_wait(db: AsyncSession, new: type) -> None:
    from tests.test_ban_scoping import BANNED

    await _wait_row(db, BANNED)
    old = ChatMemberMember if new is ChatMemberLeft else ChatMemberLeft
    context = MagicMock()
    context.application = _admin_app()
    context.bot.id = BOT_ID

    await handlers.on_chat_member(_member_update(old, new, actor=BANNED), context)

    assert await _rows(db) == []


async def test_a_ban_ends_the_wait(db: AsyncSession) -> None:
    from singulr.services.bans import record_ban

    await _wait_row(db)
    await record_ban(db, telegram_user_id=JOINER, channel_id=CHANNEL_A)

    assert await _rows(db) == []


async def test_a_new_hold_is_unannounced_again(db: AsyncSession) -> None:
    from singulr.api.verify import _store_profile

    await _add(db, _profile(JOINER, status="held", announced_at=datetime.now(UTC)))
    token = SimpleNamespace(
        telegram_user_id=JOINER, channel_id=CHANNEL_A, join_username=None, join_display_name=None
    )

    await _store_profile(
        db,
        token,
        status="held",
        device_type="desktop",
        fingerprint_hash="0x1",
        device_token_hash=None,
        keystroke_profile={},
        ip_hash="0x2",
        fingerprint_confidence=None,
    )

    assert await db.scalar(select(Profile.announced_at)) is None


# --- the reminder ---------------------------------------------------------------


async def test_one_reminder_covers_every_lost_alert(db: AsyncSession) -> None:
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        _profile(1, status="held", held_at=datetime.now(UTC) - timedelta(minutes=3)),
    )
    await _wait_row(db, 2)
    app = _admin_app()

    await handlers.run_waiting_reminder(app)
    assert await delivered_alerts() == [OPS_CHAT]
    await handlers.run_waiting_reminder(app)
    await drain_alerts()

    assert _sent(app) == [
        (OPS_CHAT, "2 people are waiting for your decision. Send /held to go through them.")
    ]


async def test_reminder_singular_grace_and_retry(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A))
    await _wait_row(db, 1)
    await _wait_row(db, 2, created_at=datetime.now(UTC) - timedelta(seconds=30))
    app = _admin_app()
    app.bot.send_message.side_effect = Forbidden("blocked")

    await handlers.run_waiting_reminder(app)
    assert await delivered_alerts() == []
    app.bot.send_message.side_effect = None
    app.bot.send_message.reset_mock()
    await handlers.run_waiting_reminder(app)
    assert await delivered_alerts() == [OPS_CHAT]

    assert _sent(app) == [(OPS_CHAT, ONE_WAITING)]
    assert [row.announced_at is None for row in await _rows(db)] == [False, True]


def test_the_waiting_jobs_are_scheduled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:" + "A" * 35)
    get_settings.cache_clear()
    jobs = {job.name: job for job in handlers.build_bot_application().job_queue.jobs()}

    reminder = jobs["run_waiting_reminder_job"].job.trigger
    assert reminder.interval == timedelta(minutes=10)
    assert jobs["run_close_old_requests_job"].job.trigger.interval == timedelta(days=1)


# --- closing old requests -------------------------------------------------------


async def test_old_requests_are_closed_and_the_person_told(db: AsyncSession) -> None:
    old = datetime.now(UTC) - timedelta(days=15)
    await _add(db, _profile(1, status="held", created_at=old), _profile(3, status="held"))
    await _wait_row(db, 2, created_at=old)
    await _wait_row(db, 4)
    app = _admin_app()
    app.bot.get_chat.return_value = SimpleNamespace(title="Harbor")
    app.bot.decline_chat_join_request.side_effect = [BadRequest("Hide_requester_missing"), None]

    await retention.close_old_requests(app, lambda: _SessionContext(db))

    told = "Your request to join Harbor timed out. Ask to join again to get a new link."
    assert sorted(_sent(app)) == [(1, told), (2, told)]
    assert app.bot.decline_chat_join_request.await_count == 2
    statuses = await db.execute(
        select(Profile.telegram_user_id, Profile.status).order_by(Profile.telegram_user_id)
    )
    assert statuses.all() == [(1, "left"), (3, "held")]
    assert [row.telegram_user_id for row in await _rows(db)] == [4]


# --- the sender -----------------------------------------------------------------


def _route(*destinations: Destination):
    async def route():
        for destination in destinations:
            yield destination

    return route()


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    seen: list[float] = []

    async def sleep(seconds: float) -> None:
        seen.append(seconds)

    monkeypatch.setattr(outbound, "_sleep", sleep)
    return seen


@pytest.mark.parametrize("error", [NetworkError("blip"), TimedOut()])
async def test_a_transient_error_is_retried_with_a_growing_delay(
    waits: list[float], error: Exception
) -> None:
    send = AsyncMock(side_effect=[error, error, None])

    assert await sender.submit(-5, _route(Destination(-5, send)), droppable=False) == -5

    assert waits == [2, 4]
    assert await delivered_alerts() == [-5]


async def test_a_flood_wait_is_honored_in_full_and_counts_as_one_try(
    waits: list[float],
) -> None:
    send = AsyncMock(side_effect=[RetryAfter(300), None])

    assert await sender.submit(-5, _route(Destination(-5, send)), droppable=False) == -5

    assert waits == [300]


@pytest.mark.parametrize("error", [BadRequest("bad"), Forbidden("blocked")])
async def test_a_refusal_is_not_retried(waits: list[float], error: Exception) -> None:
    send = AsyncMock(side_effect=error)

    assert await sender.submit(-5, _route(Destination(-5, send)), droppable=False) is None

    assert (send.await_count, waits) == (1, [])


async def test_after_the_tries_the_next_destination_is_used(waits: list[float]) -> None:
    broken = AsyncMock(side_effect=NetworkError("down"))
    fallback = AsyncMock()
    route = _route(Destination(-5, broken), Destination(-6, fallback))

    assert await sender.submit(-5, route, droppable=False) == -6

    assert broken.await_count == outbound.MAX_SEND_TRIES


async def test_every_queue_is_bounded(caplog: pytest.LogCaptureFixture) -> None:
    release = asyncio.Event()

    async def send() -> None:
        await release.wait()

    results = [
        sender.submit(-5, _route(Destination(-5, send)), droppable=False) for _ in range(1000)
    ]
    assert len(sender._queues[-5]) == outbound.MAX_QUEUED_PER_CHAT
    release.set()
    await drain_alerts()

    assert sum(result.result() == -5 for result in results) == outbound.MAX_QUEUED_PER_CHAT
    assert results[0].result() is None and results[-1].result() == -5
    assert "900 dropped" in caplog.text


# --- the link message -----------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "links", "stored"),
    [(3, 2, waiting.LINK_SENT), (60, 1, waiting.LINK_NOT_SENT)],
)
async def test_the_link_survives_a_short_flood_wait(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, seconds: int, links: int, stored: str
) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A))
    slept: list[float] = []

    async def sleep(wait: float) -> None:
        slept.append(wait)

    monkeypatch.setattr(handlers, "_link_sleep", sleep)
    send = AsyncMock(side_effect=[RetryAfter(seconds), None])
    monkeypatch.setattr(handlers, "send_verification_dm", send)
    app = _admin_app()

    await handlers.on_join_request(*_join_request(app))
    await drain_alerts()

    assert (send.await_count, [row.kind for row in await _rows(db)]) == (links, [stored])
    assert slept == ([seconds] if links == 2 else [])


# --- the primary chat -----------------------------------------------------------


async def test_the_primary_chat_is_never_guessed(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CHANNEL_ID", "0")
    get_settings.cache_clear()
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(1, channel_id=None, status="held"))

    await chat_setup.load_chat_roles_into_settings()
    chat_setup.apply_role_to_settings(chat_setup.ROLE_CHANNEL, CHANNEL_A)

    assert not get_settings().channel_id
    assert await handlers._held_people([CHANNEL_A]) == []
    rows = await db.scalars(select(Profile).where(of_this_chat(Profile.channel_id, CHANNEL_A)))
    assert rows.all() == []
    assert await handlers._own_verification_chats(1) == set()


# --- markers are not people -----------------------------------------------------


@pytest.mark.parametrize(
    ("features", "known"),
    [
        ({PRIVATE_CARD_MARK: "1"}, False),
        ({ALERT_MARK: "5"}, False),
        ({"avg_word_len": 4.0}, True),
    ],
    ids=["private_card", "watcher", "message"],
)
async def test_a_marker_row_is_not_a_person(
    db: AsyncSession, features: dict, known: bool
) -> None:
    await _add(
        db,
        MessageLog(telegram_user_id=JOINER, channel_id=CHANNEL_A, message_features=features),
    )

    assert await is_known_in_chat(db, JOINER, CHANNEL_A) is known


# --- start-up -------------------------------------------------------------------


async def test_the_start_retry_survives_any_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    start = AsyncMock(side_effect=[RuntimeError("boom"), None])
    monkeypatch.setattr(main, "_start_bot", start)
    monkeypatch.setattr(main, "_retry_sleep", AsyncMock())

    await main._keep_starting_bot()

    assert start.await_count == 2
    assert "RuntimeError" in caplog.text
