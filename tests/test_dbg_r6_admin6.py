"""Round 6, admin: old /reset warnings, Approve on a banned account, /start after a ban."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.bot import handlers, tenant_reset
from singulr.bot.handlers import start_command
from singulr.config import get_settings
from singulr.copy.member import APPEAL_HINT
from singulr.models import ChatRole
from singulr.services.bans import record_ban
from tests import test_dbg_r2_joinflow, test_review_findings
from tests.test_dbg_r2_install2 import (
    CHAT_A,
    CHAT_B,
    _add,
    _admin_bot,
    _get,
    _query,
    _row,
    ADMIN,
)
from tests.test_dbg_r2_joinflow import CHAT, OTHER, USER, _bot_app, _tokens
from tests.test_review_findings import (
    ADMIN_A,
    BANNED,
    CHANNEL_A,
    CHANNEL_B,
    _admin_app,
    _profile,
    _replies,
)

pytestmark = pytest.mark.asyncio

db = test_review_findings.db
file_db = test_dbg_r2_joinflow.file_db


# --- /reset removes exactly what its warning named --------------------------------


async def _warn(bot, user_data: dict) -> tuple[str, str]:
    """Send /reset; return the warning and the data of its confirm button."""
    message = MagicMock()
    message.reply_text = AsyncMock()
    update = MagicMock(message=message)
    update.effective_chat.type = "private"
    update.effective_user.id = ADMIN
    await tenant_reset.reset_command(update, MagicMock(bot=bot, user_data=user_data))
    call = message.reply_text.await_args
    return call.args[0], call.kwargs["reply_markup"].inline_keyboard[0][0].callback_data


async def _tap(data: str, bot, user_data: dict) -> tuple[str, str | None]:
    """Tap a button; return the edited text and its new confirm button, if it has one."""
    update = _query(data, bot)
    await tenant_reset.on_reset_callback(update, MagicMock(bot=bot, user_data=user_data))
    call = update.callback_query.edit_message_text.await_args
    markup = call.kwargs.get("reply_markup")
    return call.args[0], markup.inline_keyboard[0][0].callback_data if markup else None


async def test_an_old_warning_does_not_remove_a_chat_added_since(app_db) -> None:
    bot, user_data = _admin_bot(), {}
    await _add(_row(CHAT_A, "channel", "Alpha"))
    _, button = await _warn(bot, user_data)
    await _add(_row(CHAT_B, "channel", "Bravo"))

    text, fresh = await _tap(button, bot, user_data)

    assert await _get(CHAT_A) is not None and await _get(CHAT_B) is not None, text
    bot.leave_chat.assert_not_awaited()
    assert "Nothing was removed" in text and "Alpha" in text and "Bravo" in text, text

    text, _ = await _tap(fresh, bot, user_data)

    assert "reset complete" in text, text
    assert await _get(CHAT_A) is None and await _get(CHAT_B) is None


async def test_a_chat_that_left_the_list_gets_a_fresh_warning(app_db) -> None:
    bot, user_data = _admin_bot(), {}
    await _add(_row(CHAT_A, "channel", "Alpha"), _row(CHAT_B, "channel", "Bravo"))
    _, button = await _warn(bot, user_data)
    await tenant_reset.clear_single_tenant(bot, ADMIN, CHAT_B)

    text, fresh = await _tap(button, bot, user_data)

    assert "Nothing was removed" in text and "Bravo" not in text and fresh, text
    assert await _get(CHAT_A) is not None


async def test_an_earlier_warning_does_not_act_for_a_later_one(app_db) -> None:
    bot, user_data = _admin_bot(), {}
    await _add(_row(CHAT_A, "channel", "Alpha"))
    _, earlier = await _warn(bot, user_data)
    await _add(_row(CHAT_B, "channel", "Bravo"))
    await _warn(bot, user_data)

    text, _ = await _tap(earlier, bot, user_data)

    assert await _get(CHAT_A) is not None and await _get(CHAT_B) is not None, text
    assert "Nothing was removed" in text


async def test_a_warning_expires(app_db, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(tenant_reset, "_clock", lambda: now[0], raising=False)
    bot, user_data = _admin_bot(), {}
    await _add(_row(CHAT_A, "channel", "Alpha"))
    _, button = await _warn(bot, user_data)
    now[0] += 10 * 60 + 1

    text, fresh = await _tap(button, bot, user_data)

    assert await _get(CHAT_A) is not None, text
    assert "Nothing was removed" in text and fresh

    text, _ = await _tap(fresh, bot, user_data)

    assert await _get(CHAT_A) is None, text


async def test_a_warning_forgotten_in_a_restart_removes_nothing(app_db) -> None:
    bot = _admin_bot()
    await _add(_row(CHAT_A, "channel", "Alpha"))
    _, button = await _warn(bot, {})

    text, fresh = await _tap(button, bot, {})

    assert await _get(CHAT_A) is not None, text
    assert "Nothing was removed" in text and "Alpha" in text and fresh


# --- Approve on a banned account says what would lift the ban ---------------------


@pytest.mark.parametrize("prefix", ["approve", "letin"])
@pytest.mark.parametrize(
    "banning", [(0,), (CHANNEL_B,), (CHANNEL_A, 0)], ids=["operator", "trusted", "own+operator"]
)
async def test_approve_does_not_send_the_admin_to_a_list_that_cannot_help(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, prefix: str, banning: tuple[int, ...]
) -> None:
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", str(CHANNEL_B))
    get_settings.cache_clear()
    await test_review_findings._add(db, _profile(BANNED, status="held"))
    for chat_id in banning:
        await record_ban(db, telegram_user_id=BANNED, channel_id=chat_id)
    app = _admin_app("kicked" if CHANNEL_A in banning else "left")
    update, context = test_review_findings._query(f"{prefix}_{CHANNEL_A}_{BANNED}", ADMIN_A, app)

    await handlers.on_callback(update, context)

    [reply] = _replies(update)
    app.bot.approve_chat_join_request.assert_not_awaited()
    assert "Removed users" not in reply and "tap Approve again" not in reply, reply
    assert "operator" in reply and "/appeal" in reply, reply
