"""First-contact install guide for channel admins."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from singulr.bot.chat_setup import admin_install_guide_text
from singulr.bot.handlers import start_command
from singulr.bot.tenant_reset import help_command


def test_preinstall_explains_returning_accounts_and_limits():
    from singulr.bot.chat_setup import _prompt_text, _PROTECT_TOO_LINE
    from singulr.bot.handlers import NOTHING_WAITING_TEXT

    for text in (admin_install_guide_text(), _prompt_text("Harbor"),
                 _PROTECT_TOO_LINE, NOTHING_WAITING_TEXT):
        assert "new Telegram account" in text
        assert "consent" in text and "browser" in text
        assert "direct" in text and "review" in text


def test_admin_install_guide_needs_one_chat() -> None:
    """One chat and one tap install the bot; the other chats are optional."""
    text = admin_install_guide_text(bot_username="singulr_bot")
    assert text.startswith("Install me in your chat\n")
    assert "1. Add @singulr_bot as an administrator of the chat you want to protect." in text
    assert "2. I will message you here. Tap Protect this chat." in text
    assert "3. Share the invite link I give you." in text
    assert "That is all you need. Anything that needs your decision comes to you here." in text
    optional = text.split("Optional, any time:")[1]
    for word in ("Alerts group", "Log chat", "/security", "Balanced"):
        assert word in optional
    assert "Commands: /setup, /security, /held, /help" in text
    assert "Mention @singulr_bot there" in text
    for gone in ("three chats", "Members:", "/start", "audit"):
        assert gone not in text
    assert len(text) < 4096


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
    assert "Install me in your chat" in text
    assert "Tap Protect this chat" in text
    assert "policy" not in text
    assert "Admin guide" in text
    assert "Starting settings" in text and "name checks" in text
    assert len(text.encode("utf-16-le")) // 2 < 4096
    for command in ("start", "verify", "help", "setup", "security", "cancel", "held",
                    "reset", "appeal", "reverify"):
        assert f"/{command} " in text
    for choice in ("Open", "Balanced", "Strict", "Keep my bans private",
                   "Name checks", "Outside risk service", "Raid Coordination",
                   "Confirm", "Start over", "Alerts group", "Log chat", "Ban Users"):
        assert choice in text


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
    assert text == admin_install_guide_text(bot_username="singulr_bot")
    assert "not fully configured" not in text.lower()
