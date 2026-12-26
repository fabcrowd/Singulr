"""Round 8, admin cards: refused people, names on cards, Approve on a ban, ban history."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from telegram.error import BadRequest

from singulr.bot import handlers
from singulr.config import get_settings
from singulr.services.bans import record_ban
from tests import test_review_findings
from tests.test_review_findings import (
    ADMIN_A,
    BANNED,
    CHANNEL_A,
    CHANNEL_B,
    _add,
    _admin_app,
    _channel,
    _profile,
    _query,
    _replies,
    _sent,
)
from tests.verify_helpers import drain_alerts

pytestmark = pytest.mark.asyncio

db = test_review_findings.db


async def _tap(data: str, app) -> list[str]:
    update, context = _query(data, ADMIN_A, app)
    await handlers.on_callback(update, context)
    await drain_alerts()
    return _replies(update)


# --- a refused person Telegram did not remove -------------------------------------


@pytest.mark.parametrize("request_gone", [True, False], ids=["closed", "open"])
async def test_a_refused_persons_card_and_decline_say_what_is_true(
    db: AsyncSession, request_gone: bool
) -> None:
    await _add(db, _profile(BANNED, status="held"))
    app = _admin_app()
    app.bot.ban_chat_member.side_effect = BadRequest("Not enough rights")
    await _tap(f"deny_{CHANNEL_A}_{BANNED}", app)

    [person] = await handlers._held_people([CHANNEL_A])
    text, keyboard = await handlers._waiting_card(app, person)
    buttons = [button.text for row in keyboard.inline_keyboard for button in row]

    assert "still open" not in text and "refused" in text, text
    assert buttons == ["Ban", "Decline"]

    if request_gone:
        app.bot.decline_chat_join_request.side_effect = BadRequest("Hide_requester_missing")
    [reply] = await _tap(f"decline_{CHANNEL_A}_{BANNED}", app)

    assert "can ask to join again" not in reply and "will get a link" not in reply, reply
    assert "turn the request down" in reply, reply
