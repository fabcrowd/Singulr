"""Three gaps: a missed departure, closing without looking, and /held in a topic."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram.error import NetworkError

from singulr.api.verify import _store_profile
from singulr.bot import handlers
from singulr.models import ChatRole, Profile, VerificationToken
from singulr.services import retention
from tests import test_review_findings
from tests.test_ban_scoping import CHANNEL_A, OPS_CHAT, _add, _profile, _SessionContext
from tests.test_review_findings import ADMIN_A, _channel, _sent
from tests.test_waiting import (
    JOINER,
    ONE_WAITING,
    _admin_app,
    _held_command,
    _join_request,
    _rows,
    _wait_row,
)
from tests.verify_helpers import delivered_alerts, drain_alerts

db = test_review_findings.db

TOPIC = 77


async def _status(db: AsyncSession, user_id: int = JOINER) -> str:
    return await db.scalar(
        select(Profile.status)
        .where(Profile.telegram_user_id == user_id)
        .execution_options(populate_existing=True)
    )


# --- asking to join means not being a member -------------------------------------


async def test_a_member_whose_departure_was_missed_is_not_hidden_when_held(
    db: AsyncSession,
) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(JOINER, status="approved"))
    device_type = await db.scalar(select(Profile.device_type))
    app = _admin_app()

    await handlers.on_join_request(*_join_request(app))
    token = SimpleNamespace(
        telegram_user_id=JOINER, channel_id=CHANNEL_A, join_username="jo", join_display_name="Jo"
    )
    await _store_profile(
        db,
        token,
        status="held",
        device_type=device_type,
        fingerprint_hash="0x1",
        device_token_hash=None,
        keystroke_profile={},
        ip_hash="0x2",
        fingerprint_confidence=None,
    )
    profile = await db.scalar(select(Profile))
    profile.held_at = datetime.now(UTC) - timedelta(minutes=5)
    await db.commit()
    await drain_alerts()
    app.bot.send_message.reset_mock()

    await handlers.run_waiting_reminder(app)
    await drain_alerts()
    assert _sent(app) == [(OPS_CHAT, ONE_WAITING)]

    app.bot.send_message.reset_mock()
    await _add(db, ChatRole(chat_id=OPS_CHAT, role="ops", attached_channel_id=CHANNEL_A))
    await handlers.held_command(*_held_command(app))
    await drain_alerts()
    assert any(f"User ID: {JOINER}" in text for _, text in _sent(app))


async def test_a_join_request_leaves_other_chats_alone(db: AsyncSession) -> None:
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        _profile(JOINER, status="approved", channel_id=CHANNEL_A - 1),
    )

    await handlers.on_join_request(*_join_request(_admin_app()))
    await drain_alerts()

    assert await _status(db) == "approved"


async def test_an_old_request_of_someone_already_in_changes_nothing(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(JOINER, status="approved"))
    app = _admin_app()
    app.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))

    await handlers.on_join_request(*_join_request(app))

    assert await _status(db) == "approved"


# --- closing old requests checks the facts first ---------------------------------


def _old() -> datetime:
    return datetime.now(UTC) - timedelta(days=15)


async def _close(app, db: AsyncSession) -> int:
    return await retention.close_old_requests(app, lambda: _SessionContext(db))


def _left_alone(app) -> None:
    assert _sent(app) == []
    app.bot.decline_chat_join_request.assert_not_awaited()


@pytest.mark.parametrize("held", [True, False], ids=["held", "waiting_row"])
async def test_someone_let_in_by_hand_is_recorded_not_declined(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    admitted = AsyncMock()
    monkeypatch.setattr(handlers, "record_admission", admitted)
    if held:
        await _add(db, _profile(JOINER, status="held", created_at=_old()))
    else:
        await _wait_row(db, created_at=_old())
    app = _admin_app()
    app.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))

    assert await _close(app, db) == 0

    _left_alone(app)
    assert await _rows(db) == []
    if held:
        assert await _status(db) == "approved"
        admitted.assert_awaited_once()


async def test_an_unreadable_membership_leaves_the_entry_for_the_next_run(
    db: AsyncSession,
) -> None:
    await _add(db, _profile(1, status="held", created_at=_old()))
    await _wait_row(db, 2, created_at=_old())
    app = _admin_app()
    app.bot.get_chat_member = AsyncMock(side_effect=NetworkError("down"))

    assert await _close(app, db) == 0

    _left_alone(app)
    assert await _status(db, 1) == "held"
    assert [row.telegram_user_id for row in await _rows(db)] == [2]


@pytest.mark.parametrize("activity", ["link", "held_again"])
async def test_recent_activity_restarts_the_count(db: AsyncSession, activity: str) -> None:
    if activity == "link":
        await _add(db, _profile(JOINER, status="held", created_at=_old()))
        await _add(
            db,
            VerificationToken(
                token="t",
                telegram_user_id=JOINER,
                channel_id=CHANNEL_A,
                created_at=datetime.now(UTC) - timedelta(days=1),
                expires_at=datetime.now(UTC),
            ),
        )
    else:
        await _add(db, _profile(JOINER, status="held", held_at=datetime.now(UTC)))
        await _wait_row(db, created_at=_old())
    app = _admin_app()

    assert await _close(app, db) == 0

    _left_alone(app)
    assert await _status(db) == "held"


# --- /held answers in its topic ---------------------------------------------------


@pytest.mark.parametrize(
    ("in_topic", "expected"), [(True, TOPIC), (False, None)], ids=["topic", "reply_chain"]
)
async def test_held_answers_in_the_topic_it_was_asked_in(
    db: AsyncSession, in_topic: bool, expected: int | None
) -> None:
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        ChatRole(chat_id=OPS_CHAT, role="ops", attached_channel_id=CHANNEL_A),
    )
    await _wait_row(db)
    app = _admin_app()
    update, context = _held_command(app)
    # Outside forum topics the thread id is that of a reply chain, which cannot be sent to.
    update.message.is_topic_message = in_topic
    update.message.message_thread_id = TOPIC

    await handlers.held_command(update, context)
    assert await delivered_alerts() == [OPS_CHAT] * 2

    threads = [c.kwargs.get("message_thread_id") for c in app.bot.send_message.await_args_list]
    assert threads == [expected, expected]
