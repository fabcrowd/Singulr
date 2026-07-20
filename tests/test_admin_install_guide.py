"""First-contact install guide for channel admins."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from singulr.bot.chat_setup import admin_install_guide_text
from singulr.bot.handlers import start_command
from singulr.bot.tenant_reset import help_command


def test_admin_install_guide_lists_three_chats_and_approval() -> None:
    """Install guide teaches the multi-tenant path any group admin can follow."""
    text = admin_install_guide_text(bot_username="singulr_bot")
    assert "Protected channel" in text
    assert "Admin alerts" in text
    assert "Log" in text
    assert "Request admin approval" in text
    assert "/setup" in text
    assert "/security" in text
    assert "@singulr_bot" in text


@pytest.mark.asyncio
async def test_help_includes_install_guide() -> None:
    """/help in DM includes numbered install steps for other group admins."""
    message = MagicMock()
    message.reply_text = AsyncMock()
    update = MagicMock()
    update.message = message
    update.effective_chat = MagicMock()
    update.effective_chat.type = "private"
    context = MagicMock()
    context.bot = MagicMock()
    context.bot.get_me = AsyncMock(return_value=MagicMock(username="singulr_bot"))

    await help_command(update, context)

    message.reply_text.assert_awaited_once()
    text = message.reply_text.await_args.args[0]
    assert "How to install" in text or "Install Singulr" in text
    assert "Protected channel" in text
    assert "Request admin approval" in text


@pytest.mark.asyncio
async def test_start_with_no_channels_sends_install_guide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First /start before any install teaches admins how to set up — not a dead end."""
    monkeypatch.setenv("CHANNEL_ID", "0")
    from singulr.config import get_settings

    get_settings.cache_clear()

    message = MagicMock()
    message.reply_text = AsyncMock()
    update = MagicMock()
    update.message = message
    update.effective_user = MagicMock()
    update.effective_user.id = 42
    context = MagicMock()
    context.bot = MagicMock()
    context.bot.get_me = AsyncMock(return_value=MagicMock(username="singulr_bot"))

    empty = MagicMock()
    empty.all = MagicMock(return_value=[])
    session = MagicMock()
    session.scalars = AsyncMock(return_value=empty)
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=False)

    with patch("singulr.bot.handlers.SessionLocal", return_value=session_cm):
        await start_command(update, context)

    message.reply_text.assert_awaited_once()
    text = message.reply_text.await_args.args[0]
    assert "Protected channel" in text
    assert "Request admin approval" in text
    assert "not fully configured" not in text.lower()
