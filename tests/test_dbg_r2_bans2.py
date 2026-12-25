"""Round 2 deep debugging: lifting bans."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

from singulr import db
from singulr.bot.appeals import on_appeal_callback
from singulr.bot.handlers import on_chat_member
from singulr.config import get_settings
from singulr.models import AppealRecord, Ban
from singulr.services.reinstatement import create_appeal, local_unban

CHAT = -1001000000001
OTHER = -1001000000002
ADMIN = 1
USER = 5000


@pytest.fixture(autouse=True)
def _chat_settings(monkeypatch):
    monkeypatch.setattr(get_settings(), "channel_id", CHAT)


def _app() -> MagicMock:
    app = MagicMock()
    app.bot = AsyncMock()
    app.bot.id = 999
    app.bot_data = {}
    app.job_queue = None
    app.bot.get_chat.return_value = SimpleNamespace(title="T", username=None)
    return app


def _press(data: str, app):
    query = MagicMock()
    query.data = data
    query.answer = AsyncMock()
    query.from_user = SimpleNamespace(
        id=ADMIN, username=None, first_name="Ada", last_name=None, full_name="Ada"
    )
    query.message.text = "card"
    query.message.reply_text = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="administrator")
    )
    update = SimpleNamespace(callback_query=query)
    context = SimpleNamespace(application=app, bot=app.bot)
    return update, context, query


async def _add_bans(*channel_ids: int | None, status: str = "active") -> list[int]:
    """One ban row per entry, each for another device of the same account."""
    async with db.SessionLocal() as session:
        rows = [
            Ban(
                telegram_user_id=USER,
                channel_id=channel_id,
                fingerprint_hash=f"0x{n:064d}",
                reason="admin_ban",
                status=status,
            )
            for n, channel_id in enumerate(channel_ids)
        ]
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


async def _statuses() -> list[tuple[int | None, str]]:
    async with db.SessionLocal() as session:
        rows = await session.scalars(select(Ban).order_by(Ban.id))
        return [(row.channel_id, row.status) for row in rows]


@pytest.mark.asyncio
async def test_a_telegram_unban_leaves_the_operator_ban(app_db):
    await _add_bans(0, CHAT, None)
    user = SimpleNamespace(id=USER, username=None, first_name="x", last_name=None)
    change = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT),
        from_user=SimpleNamespace(id=ADMIN),
        old_chat_member=SimpleNamespace(status="kicked", user=user, until_date=None),
        new_chat_member=SimpleNamespace(status="left", user=user, until_date=None),
    )
    app = _app()

    await on_chat_member(
        SimpleNamespace(chat_member=change), SimpleNamespace(application=app, bot=app.bot)
    )

    assert await _statuses() == [(0, "active"), (CHAT, "overturned"), (None, "overturned")]


@pytest.mark.asyncio
async def test_unban_by_id_lifts_the_accounts_other_devices_from_that_source(app_db):
    first, _, _ = await _add_bans(CHAT, CHAT, OTHER)
    chain = MagicMock()

    async with db.SessionLocal() as session:
        lifted = await local_unban(session, chain, ban_id=first)

    assert lifted.id == first
    assert await _statuses() == [(CHAT, "overturned"), (CHAT, "overturned"), (OTHER, "active")]


@pytest.mark.asyncio
async def test_keep_ban_after_the_ban_was_lifted(app_db):
    [ban_id] = await _add_bans(CHAT, status="overturned")
    async with db.SessionLocal() as session:
        appeal = await create_appeal(session, telegram_user_id=USER, reason="x", ban_id=ban_id)
    app = _app()
    update, context, query = _press(f"apl_no_{CHAT}_{appeal.id}", app)

    await on_appeal_callback(update, context)

    app.bot.send_message.assert_not_awaited()
    query.message.reply_text.assert_awaited_once_with("This ban was already lifted.")
    query.edit_message_text.assert_awaited_once_with("card\n\nThis ban was already lifted.")
    async with db.SessionLocal() as session:
        assert (await session.get(AppealRecord, appeal.id)).status == "approved"
