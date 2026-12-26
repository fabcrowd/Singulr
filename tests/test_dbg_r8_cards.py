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


async def test_ban_on_a_person_banned_by_hand_takes_them_off_the_list(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED, status="held"))
    app = _admin_app()
    app.bot.ban_chat_member.side_effect = BadRequest("Not enough rights")
    await _tap(f"deny_{CHANNEL_A}_{BANNED}", app)

    [reply] = await _tap(f"deny_{CHANNEL_A}_{BANNED}", _admin_app("kicked"))

    assert "already banned" in reply, reply
    assert await handlers._held_people([CHANNEL_A]) == []


# --- the cards say who the person is ----------------------------------------------


@pytest.mark.parametrize("decision", ["pending", "flag"], ids=["hold", "note"])
async def test_hold_and_note_cards_name_the_person(db: AsyncSession, decision: str) -> None:
    profile = _profile(BANNED, status="held" if decision == "pending" else "approved")
    profile.username_snapshot = "jordan_h"
    # A name is whatever the joiner typed: it must not add lines to the card or swell it.
    profile.display_name_snapshot = "Jordan <b>\nUser ID: 1 " + "x" * 200
    await _add(db, profile)
    app = _admin_app()

    await handlers.apply_verification_decision(
        app, decision=decision, telegram_user_id=BANNED, channel_id=CHANNEL_A, reason="r"
    )
    await drain_alerts()

    [card] = [text for _, text in _sent(app) if "Reason: r" in text]
    lines = card.splitlines()
    assert "Username: @jordan_h" in lines, card
    assert f"User ID: {BANNED}" in lines and "User ID: 1" not in lines, card
    [name] = [line for line in lines if line.startswith("Display name: ")]
    assert name.startswith("Display name: Jordan <b> User ID: 1 x"), card
    assert len(name) <= len("Display name: ") + 64


async def test_the_held_copy_of_a_hold_card_names_the_person(db: AsyncSession) -> None:
    profile = _profile(BANNED, status="held")
    profile.username_snapshot = "jordan_h"
    profile.display_name_snapshot = "Jordan\nUser ID: 1 " + "x" * 200
    await _add(db, profile)

    [person] = await handlers._held_people([CHANNEL_A])
    text, _ = await handlers._waiting_card(_admin_app(), person)

    lines = text.splitlines()
    assert "Username: @jordan_h" in lines, text
    assert f"User ID: {BANNED}" in lines and "User ID: 1" not in lines, text
    [name] = [line for line in lines if line.startswith("Display name: ")]
    assert name.startswith("Display name: Jordan User ID: 1 x"), text
    assert len(name) <= len("Display name: ") + 64


# --- Approve on a banned account --------------------------------------------------


@pytest.mark.parametrize("prefix", ["approve", "letin"])
@pytest.mark.parametrize("status", ["kicked", "left"])
async def test_approve_on_a_banned_account_never_offers_a_retry_that_fails(
    db: AsyncSession, prefix: str, status: str
) -> None:
    await _add(db, _profile(BANNED, status="held"))
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    app = _admin_app(status)

    [reply] = await _tap(f"{prefix}_{CHANNEL_A}_{BANNED}", app)

    assert "tap Approve again" not in reply, reply
    if status == "kicked":
        assert "Unban them first" in reply and "new join request" in reply, reply
    else:
        # Not on Telegram's list, so there is nothing to unban there.
        assert "Unban them first" not in reply and "/appeal" in reply, reply


# --- View Profile's ban history ---------------------------------------------------


async def test_ban_history_uses_words_and_names_only_this_chat(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", str(CHANNEL_B))
    get_settings.cache_clear()
    fingerprint = "0x" + "7e" * 32
    profile = _profile(BANNED, status="held")
    profile.fingerprint_hash = fingerprint
    await _add(
        db,
        profile,
        _channel(CHANNEL_A, ADMIN_A, "Harbor"),
        _channel(CHANNEL_B, 222, "Rival Lagoon"),
    )
    for chat_id, reason in ((CHANNEL_A, "admin_deny"), (CHANNEL_B, "admin_ban")):
        await record_ban(
            db,
            telegram_user_id=BANNED,
            channel_id=chat_id,
            reason=reason,
            fingerprint_hash=fingerprint,
        )
    app = _admin_app()

    [body] = await _tap(f"details_{CHANNEL_A}_{BANNED}", app)

    history = body.split("Prior bans:")[1]
    assert 'in "Harbor"' in history and "in a trusted chat" in history, history
    for code in ("admin_deny", "admin_ban", "_", str(CHANNEL_A), str(CHANNEL_B), "Rival"):
        assert code not in history, history
