"""Install and /reset defects found in debugging round 2."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import Update
from telegram.error import TimedOut

from singulr.bot import chat_setup, tenant_reset
from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.models import ChatRole
from tests import telegram_fake as fake

pytestmark = pytest.mark.asyncio

ADMIN, ADDER = 4242, 999
CHAT_A, CHAT_B, STAFF = -1001, -1002, -1003


def _row(chat_id: int, role: str, title: str, by: int = ADMIN, attached: int | None = None):
    return ChatRole(
        chat_id=chat_id,
        role=role,
        title=title,
        chat_type="supergroup",
        assigned_by=by,
        attached_channel_id=attached,
    )


async def _add(*rows) -> None:
    async with SessionLocal() as session:
        session.add_all(rows)
        await session.commit()


async def _get(chat_id: int) -> ChatRole | None:
    async with SessionLocal() as session:
        return await session.get(ChatRole, chat_id)


def _query(data: str, bot) -> MagicMock:
    query = MagicMock(data=data)
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.from_user.id = ADMIN
    query.get_bot.return_value = bot
    query.message.chat.type = "private"
    query.message.reply_text = AsyncMock()
    return MagicMock(callback_query=query)


def _admin_bot() -> MagicMock:
    bot = MagicMock()
    bot.get_chat_member = AsyncMock(return_value=MagicMock(status="administrator"))
    bot.get_chat_administrators = AsyncMock(return_value=[])
    bot.leave_chat = AsyncMock()
    return bot


# --- /reset reports only what it removed ----------------------------------------


def _bot_that_stops_confirming(failing: set[int]) -> MagicMock:
    """Confirms the admin once per chat, then times out for the chats in `failing`."""
    bot = _admin_bot()
    seen: set[int] = set()

    async def member(chat_id, _user_id):
        if chat_id in failing and chat_id in seen:
            raise TimedOut()
        seen.add(chat_id)
        return MagicMock(status="creator")

    bot.get_chat_member = member
    bot.get_chat_administrators = AsyncMock(side_effect=TimedOut())
    return bot


async def _confirm_reset(bot) -> str:
    update = _query("reset_confirm", bot)
    await tenant_reset.on_reset_callback(update, MagicMock(bot=bot))
    return update.callback_query.edit_message_text.await_args.args[0]


async def test_reset_names_a_chat_it_could_not_remove(app_db) -> None:
    await _add(_row(CHAT_A, "channel", "Alpha"), _row(CHAT_B, "channel", "Bravo"))

    text = await _confirm_reset(_bot_that_stops_confirming({CHAT_B}))

    removed, _, failed = text.partition("I could not remove")
    assert "Alpha" in removed and "Bravo" not in removed, text
    assert "Bravo" in failed and "/reset again" in failed, text
    assert await _get(CHAT_A) is None and await _get(CHAT_B) is not None


async def test_reset_that_removed_nothing_does_not_say_complete(app_db) -> None:
    await _add(_row(CHAT_A, "channel", "Alpha"))

    text = await _confirm_reset(_bot_that_stops_confirming({CHAT_A}))

    assert "reset complete" not in text and "already cleared" not in text, text
    assert "I could not remove" in text and "Alpha" in text
    assert await _get(CHAT_A) is not None
