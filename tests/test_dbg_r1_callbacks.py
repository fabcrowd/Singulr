"""Round 1 deep debugging: admin buttons, admission confirmation and writing profiles."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from singulr import db
from singulr.bot import handlers
from singulr.config import get_settings
from singulr.models import Profile
from singulr.services.bans import record_ban

CHAT = -1001234567890
ADMIN = 1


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
    query.from_user = SimpleNamespace(id=ADMIN)
    query.message.reply_text = AsyncMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="administrator")
    )
    update = SimpleNamespace(callback_query=query)
    context = SimpleNamespace(application=app, bot=app.bot)
    return update, context, query


async def _add_profile(user_id: int, status: str, fingerprint: str) -> None:
    async with db.SessionLocal() as session:
        session.add(
            Profile(
                telegram_user_id=user_id,
                channel_id=CHAT,
                device_type="desktop",
                keystroke_profile={},
                status=status,
                fingerprint_hash=fingerprint,
            )
        )
        await session.commit()


def _member(status: str):
    user = SimpleNamespace(username="x", first_name="x", last_name=None, language_code=None)
    return SimpleNamespace(status=status, user=user)


@pytest.mark.asyncio
async def test_view_profile_with_a_long_ban_history_still_answers(app_db):
    fingerprint = "f" * 64
    async with db.SessionLocal() as session:
        for n in range(45):
            await record_ban(
                session,
                telegram_user_id=5000 + n,
                channel_id=CHAT,
                reason="admin_ban",
                fingerprint_hash=fingerprint,
                username_snapshot=f"throwaway_account_{n}",
                display_name_snapshot=f"Throwaway Account {n}",
            )
    await _add_profile(5000, "banned", fingerprint)
    app = _app()
    app.bot.get_chat_member.return_value = _member("left")
    update, context, query = _press(f"details_{CHAT}_5000", app)

    await handlers.on_callback(update, context)

    body = query.message.reply_text.await_args.args[0]
    assert len(body) <= 4096
    # The newest bans are the ones listed, and the rest are counted.
    assert "@throwaway_account_44 " in body
    assert "@throwaway_account_0 " not in body
    assert "and 35 more" in body


@pytest.mark.asyncio
async def test_view_profile_cuts_a_reply_that_is_still_too_long(app_db, monkeypatch):
    await _add_profile(5000, "pending", "c" * 64)
    # Counted as Telegram counts: an emoji is two units.
    monkeypatch.setattr(
        handlers, "format_admin_profile_details", AsyncMock(return_value="\U0001F600" * 3000)
    )
    app = _app()
    app.bot.get_chat_member.return_value = _member("left")
    update, context, query = _press(f"details_{CHAT}_5000", app)

    await handlers.on_callback(update, context)

    body = query.message.reply_text.await_args.args[0]
    assert len(body.encode("utf-16-le")) // 2 <= 4096
