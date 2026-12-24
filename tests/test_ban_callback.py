"""Tests for multi-step admin ban inline callback flow."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.bot.handlers import on_callback
from singulr.config import get_settings
from singulr.domain.ban_taxonomy import BanCategory, BanSeverity
from singulr.models import Ban, Profile


def _callback_context() -> tuple[MagicMock, MagicMock]:
    """Build mocked update/context for callback tests."""
    query = MagicMock()
    query.answer = AsyncMock()
    query.from_user = MagicMock()
    query.from_user.id = 1
    query.get_bot = MagicMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=MagicMock(status="administrator")
    )
    query.message = MagicMock()
    query.message.reply_text = AsyncMock()
    query.message.edit_message_reply_markup = AsyncMock()
    update = MagicMock()
    update.callback_query = query
    context = MagicMock()
    context.application = MagicMock()
    context.application.bot = MagicMock()
    context.user_data = {}
    return update, context


@pytest.fixture
def known_person(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests have no database: the chat has a record of whoever is pressed on."""
    monkeypatch.setattr("singulr.bot.handlers.is_known_in_chat", AsyncMock(return_value=True))


@pytest.mark.asyncio
async def test_ban_start_shows_category_picker(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    known_person: None,
) -> None:
    """ban_<user_id> opens the category inline keyboard."""
    monkeypatch.setenv("CHANNEL_ID", "100")
    get_settings.cache_clear()
    update, context = _callback_context()
    update.callback_query.data = "ban_9001"

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_callback(update, context)

    update.callback_query.message.reply_text.assert_awaited_once()
    markup = update.callback_query.message.reply_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    labels = {btn.text for row in markup.inline_keyboard for btn in row}
    assert "Spam" in labels
    assert "Scam Fraud" in labels
    assert "Cancel" in labels


@pytest.mark.asyncio
async def test_ban_cancel_answers_without_banning() -> None:
    """ban_cancel_<chat> only confirms the cancel."""
    update, context = _callback_context()
    update.callback_query.data = "ban_cancel_100"

    await on_callback(update, context)

    update.callback_query.message.reply_text.assert_awaited_once_with("Ban cancelled.")


@pytest.mark.asyncio
async def test_ban_cat_shows_severity_picker(known_person: None) -> None:
    """ban_cat_<category>_<chat>_<user> shows severity buttons that carry all three."""
    update, context = _callback_context()
    update.callback_query.data = "ban_cat_harassment_100_9001"

    await on_callback(update, context)

    update.callback_query.message.reply_text.assert_awaited_once()
    markup = update.callback_query.message.reply_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    target = f"{list(BanCategory).index(BanCategory.HARASSMENT)}_100_9001"
    assert f"ban_sev_low_{target}" in callbacks
    assert f"ban_sev_permanent_{target}" in callbacks
    assert "ban_cancel_100" in callbacks


@pytest.mark.asyncio
async def test_ban_sev_records_ban_with_category_and_severity(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ban_sev_<severity> bans user and persists category/severity on the ban row."""
    monkeypatch.setenv("CHANNEL_ID", "100")
    get_settings.cache_clear()
    db_session.add(
        Profile(
            telegram_user_id=9001,
            fingerprint_hash="0x" + "9" * 64,
            keystroke_profile={"rhythm": [1.0]},
            device_type="desktop",
        )
    )
    await db_session.commit()

    update, context = _callback_context()
    scam = list(BanCategory).index(BanCategory.SCAM_FRAUD)
    update.callback_query.data = f"ban_sev_high_{scam}_100_9001"

    ban_member = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.ban_member", ban_member)
    monkeypatch.setattr("singulr.bot.handlers.notify_user_result", notify)

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_callback(update, context)

    ban_member.assert_awaited_once()
    notify.assert_awaited_once_with(context.application, 9001, approved=False)
    ban = await db_session.scalar(select(Ban).where(Ban.telegram_user_id == 9001))
    assert ban is not None
    assert ban.category == BanCategory.SCAM_FRAUD.value
    assert ban.severity == BanSeverity.HIGH.value
