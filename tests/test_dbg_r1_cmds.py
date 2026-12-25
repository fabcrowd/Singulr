"""Links asked for with /verify or /start behave like the join request's own link."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.bot import handlers
from singulr.models import Ban, VerificationToken, WaitingPerson
from singulr.services import waiting
from tests import test_review_findings
from tests.test_ban_scoping import CHANNEL_A, _add, _profile
from tests.test_review_findings import ADMIN_A, _app, _channel, _query

db = test_review_findings.db

JOINER = 4001


def _bot_app() -> MagicMock:
    app = _app()
    app.job_queue = None
    app.bot.get_chat.side_effect = None
    app.bot.get_chat.return_value = SimpleNamespace(title="Acme Traders", username=None)
    app.bot.get_user_profile_photos.return_value = SimpleNamespace(total_count=0)
    return app


def _user() -> SimpleNamespace:
    return SimpleNamespace(
        id=JOINER, username="acme_admin", first_name="Acme", last_name="Admin", language_code="en"
    )


async def _send_verify(app: MagicMock) -> str:
    """The user sends /verify in private; returns the bot's reply."""
    update = MagicMock()
    update.effective_user = _user()
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.application = app
    context.bot = app.bot
    await handlers.start_command(update, context)
    return update.message.reply_text.await_args.args[0]


def _old_token(age: timedelta) -> VerificationToken:
    then = datetime.now(UTC) - age
    return VerificationToken(
        token=f"old{age.days}",
        telegram_user_id=JOINER,
        channel_id=CHANNEL_A,
        created_at=then,
        expires_at=then + timedelta(minutes=10),
    )


async def _new_token(db: AsyncSession, reply: str) -> VerificationToken:
    value = reply.split("token=")[1]
    return await db.scalar(select(VerificationToken).where(VerificationToken.token == value))


def _facts(row: VerificationToken) -> tuple:
    return (
        row.join_username,
        row.join_display_name,
        row.join_language_code,
        row.join_has_profile_photo,
        row.join_channel_title,
    )


EXPECTED_FACTS = ("acme_admin", "Acme Admin", "en", False, "Acme Traders")


async def test_a_verify_command_link_carries_the_profile_facts(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _old_token(timedelta(hours=1)))

    reply = await _send_verify(_bot_app())

    assert _facts(await _new_token(db, reply)) == EXPECTED_FACTS


async def test_a_picked_chat_link_carries_the_profile_facts(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _old_token(timedelta(hours=1)))
    app = _bot_app()
    update, context = _query(f"verifych_{CHANNEL_A}", JOINER, app)
    update.callback_query.from_user = _user()

    await handlers.on_verify_channel_callback(update, context)

    reply = update.callback_query.message.reply_text.await_args.args[0]
    assert _facts(await _new_token(db, reply)) == EXPECTED_FACTS


@pytest.mark.parametrize("kind", [waiting.UNDECIDED, waiting.NOT_REMOVED])
async def test_asking_for_a_link_keeps_an_open_request_listed(
    db: AsyncSession, kind: str
) -> None:
    rows = [
        _channel(CHANNEL_A, ADMIN_A),
        _old_token(timedelta(hours=1)),
        WaitingPerson(channel_id=CHANNEL_A, telegram_user_id=JOINER, kind=kind, name="Jo"),
    ]
    if kind == waiting.NOT_REMOVED:
        rows.append(Ban(telegram_user_id=JOINER, channel_id=CHANNEL_A, fingerprint_hash="0x1"))
    await _add(db, *rows)

    reply = await _send_verify(_bot_app())

    # NOT_REMOVED is the wait of a banned person, who gets no link.
    assert ("token=" in reply) == (kind != waiting.NOT_REMOVED)
    [person] = await waiting.waiting_people(db, [CHANNEL_A])
    assert person.kind == kind


@pytest.mark.parametrize("kind", [waiting.LINK_NOT_SENT, waiting.LATE_REQUEST])
async def test_asking_for_a_link_ends_the_wait_for_one(db: AsyncSession, kind: str) -> None:
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        _old_token(timedelta(hours=1)),
        WaitingPerson(channel_id=CHANNEL_A, telegram_user_id=JOINER, kind=kind, name="Jo"),
    )

    await _send_verify(_bot_app())

    assert await waiting.waiting_people(db, [CHANNEL_A]) == []


async def test_a_member_flagged_by_reverify_gets_a_link(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_TELEGRAM_ID", str(ADMIN_A))
    handlers.get_settings.cache_clear()
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(JOINER), _old_token(timedelta(days=30)))
    update = MagicMock()
    update.effective_user.id = ADMIN_A
    update.message.reply_text = AsyncMock()

    await handlers.reverify_command(update, SimpleNamespace(args=[str(JOINER)]))
    reply = await _send_verify(_bot_app())

    assert "/verify?token=" in reply
    told = update.message.reply_text.await_args.args[0]
    assert "send me /verify" in told and "join request" not in told
