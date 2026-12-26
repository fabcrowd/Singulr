"""Mutes, failed declines, stale appeal cards, lost appeals and a link that got through."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from html import escape
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram.error import BadRequest, Forbidden, NetworkError

from singulr.bot import handlers
from singulr.bot.appeals import ALREADY_DECIDED_TEXT
from singulr.models import AppealRecord, Ban, ChatRole, Profile, WaitingPerson
from singulr.services import retention, telegram_actions, waiting
from singulr.services.bans import record_ban
from singulr.services.reinstatement import local_unban
from tests import test_review_findings
from tests.test_ban_scoping import CHANNEL_A, OPS_CHAT, _add, _profile, _SessionContext
from tests.test_e2e_findings import BANNED, _appeal, _banned_in_a, _cards, _decide
from tests.test_review_findings import ADMIN_A, _channel, _replies, _sent
from tests.test_waiting import (
    JOINER,
    ONE_WAITING,
    _admin_app,
    _held_command,
    _join_request,
    _rows,
    _wait_row,
)
from tests.verify_helpers import delivered_alerts, drain_alerts

db = test_review_findings.db

OUT_OF_DATE = "This request is out of date."


async def _bans(db: AsyncSession) -> set[str]:
    rows = await db.scalars(select(Ban).execution_options(populate_existing=True))
    return {ban.status for ban in rows.all()}


async def _appeals(db: AsyncSession) -> list[AppealRecord]:
    rows = await db.scalars(
        select(AppealRecord).order_by(AppealRecord.id).execution_options(populate_existing=True)
    )
    return list(rows.all())


# --- 1b: asking to join while flagged to reverify ---------------------------------


async def test_a_join_request_ends_a_reverification_flag(db: AsyncSession) -> None:
    await _add(
        db, _channel(CHANNEL_A, ADMIN_A), _profile(JOINER, status="reverification_required")
    )

    await handlers.on_join_request(*_join_request(_admin_app()))
    await drain_alerts()

    status = select(Profile.status).execution_options(populate_existing=True)
    assert await db.scalar(status) == "left"


# --- 4: a mute an admin set stays ------------------------------------------------


def _muted_app(before_in_chat: bool) -> MagicMock:
    """A supergroup where an admin has restricted the joiner."""
    app = _admin_app()
    state = {"is_member": before_in_chat}

    async def member(*args, **kwargs):
        user = args[1] if len(args) > 1 else kwargs["user_id"]
        if user == app.bot.id:
            return SimpleNamespace(status="administrator", can_invite_users=True)
        return SimpleNamespace(status="restricted", is_member=state["is_member"])

    async def approve(**_kwargs):
        state["is_member"] = True

    app.bot.get_chat_member = AsyncMock(side_effect=member)
    app.bot.approve_chat_join_request = AsyncMock(side_effect=approve)
    return app


@pytest.mark.parametrize("before_in_chat", [True, False], ids=["reverify", "rejoin"])
async def test_a_muted_person_is_admitted_and_stays_muted(
    db: AsyncSession, before_in_chat: bool
) -> None:
    app = _muted_app(before_in_chat)

    result = await handlers.apply_verification_decision(
        app, decision="approve", telegram_user_id=JOINER, channel_id=CHANNEL_A
    )
    await drain_alerts()

    assert result == "approve"
    app.bot.restrict_chat_member.assert_not_awaited()
    assert app.bot.approve_chat_join_request.await_count == int(not before_in_chat)
    [told] = [text for chat, text in _sent(app) if chat == JOINER]
    # Only someone already in the chat is told they are in.
    expected = telegram_actions.APPROVE_DM.format(chat="group") if before_in_chat else telegram_actions.PASSED_DM
    assert escape(expected, quote=False) in told


async def test_a_failed_approve_button_names_only_the_right_it_needs(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handlers, "grant_access", AsyncMock(side_effect=NetworkError("down")))
    await _wait_row(db)
    update = MagicMock()
    update.message.reply_text = AsyncMock()

    await handlers._let_in(update, _admin_app(), CHANNEL_A, JOINER, "left")
    await drain_alerts()

    [answer] = [c.args[0] for c in update.message.reply_text.await_args_list]
    assert "Invite Users via Link (some apps call it Add Users" in answer
    assert "Restrict" not in answer


# --- 5: a failed decline keeps the person -----------------------------------------


async def _close_old(db: AsyncSession, error: Exception) -> tuple[MagicMock, int]:
    old = datetime.now(UTC) - timedelta(days=15)
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(1, status="held", created_at=old))
    await _wait_row(db, 2, created_at=old)
    app = _admin_app()
    app.bot.decline_chat_join_request.side_effect = error
    closed = await retention.close_old_requests(app, lambda: _SessionContext(db))
    return app, closed


@pytest.mark.parametrize(
    "error",
    [NetworkError("down"), BadRequest("Not enough rights"), Forbidden("bot was kicked")],
    ids=["network", "rights", "kicked"],
)
async def test_a_decline_that_failed_keeps_the_person(
    db: AsyncSession, error: Exception
) -> None:
    _, closed = await _close_old(db, error)

    assert closed == 0
    assert [person.user_id for person in await waiting.waiting_people(db, [CHANNEL_A])] == [1, 2]


async def test_a_request_that_is_gone_is_closed(db: AsyncSession) -> None:
    _, closed = await _close_old(db, BadRequest("Hide_requester_missing"))

    assert closed == 2
    assert await waiting.waiting_people(db, [CHANNEL_A]) == []


# --- 6: one decision settles every card -------------------------------------------


async def _two_cards(db: AsyncSession) -> tuple[MagicMock, int, int]:
    app, _ = await _banned_in_a(db)
    [first] = await _appeals(db)
    # A week ago: the ban is older still.
    week_ago = datetime.now(UTC) - timedelta(days=8)
    first.created_at = week_ago
    ban = await db.scalar(select(Ban))
    ban.banned_at = week_ago - timedelta(days=1)
    await db.commit()
    await _appeal(app)
    first, second = await _appeals(db)
    return app, first.id, second.id


async def test_keep_ban_closes_the_older_card_too(db: AsyncSession) -> None:
    app, first, second = await _two_cards(db)

    await _decide(f"apl_no_{CHANNEL_A}_{second}", ADMIN_A, app)
    stale = await _decide(f"apl_ok_{CHANNEL_A}_{first}", ADMIN_A, app)

    assert _replies(stale) == [ALREADY_DECIDED_TEXT]
    assert await _bans(db) == {"active"}
    assert [appeal.status for appeal in await _appeals(db)] == ["denied", "denied"]


async def test_a_card_does_not_lift_a_ban_made_after_it(db: AsyncSession) -> None:
    app, _ = await _banned_in_a(db)
    [appeal] = await _appeals(db)
    appeal.created_at = datetime.now(UTC) - timedelta(days=2)
    await db.commit()
    # Lifted elsewhere, then banned again: the card is about the earlier ban.
    ban = await db.scalar(select(Ban))
    await local_unban(db, MagicMock(unban=AsyncMock(), is_configured=False), ban_id=ban.id)
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A)

    stale = await _decide(f"apl_ok_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)

    assert _replies(stale) == [OUT_OF_DATE]
    assert await _bans(db) == {"active"}
    app.bot.unban_chat_member.assert_not_awaited()


# --- 7: an appeal is a person who waits -------------------------------------------


async def _lost_appeal(db: AsyncSession) -> MagicMock:
    """An appeal whose card reached nobody."""
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED))
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    app = _admin_app()
    app.bot.send_message.side_effect = Forbidden("blocked")
    await _appeal(app)
    app.bot.send_message.side_effect = None
    app.bot.send_message.reset_mock()
    return app


async def _age_rows(db: AsyncSession) -> None:
    for row in await _rows(db):
        row.created_at = datetime.now(UTC) - timedelta(days=15)
    for appeal in await _appeals(db):
        appeal.created_at = datetime.now(UTC) - timedelta(days=15)
    for ban in (await db.scalars(select(Ban))).all():
        ban.banned_at = datetime.now(UTC) - timedelta(days=16)
    await db.commit()


async def test_a_lost_appeal_is_reminded_and_listed_until_decided(db: AsyncSession) -> None:
    app = await _lost_appeal(db)
    [row] = await _rows(db)
    assert (row.kind, row.announced_at) == ("appeal", None)
    await _age_rows(db)

    await handlers.run_waiting_reminder(app)
    await drain_alerts()
    assert _sent(app) == [(OPS_CHAT, ONE_WAITING)]

    app.bot.send_message.reset_mock()
    await _add(db, ChatRole(chat_id=OPS_CHAT, role="ops", attached_channel_id=CHANNEL_A))
    await handlers.held_command(*_held_command(app))
    await drain_alerts()
    [card] = _cards(app)
    [appeal] = await _appeals(db)
    assert [b.callback_data for line in card.kwargs["reply_markup"].inline_keyboard for b in line] == [
        f"apl_ok_{CHANNEL_A}_{appeal.id}",
        f"apl_no_{CHANNEL_A}_{appeal.id}",
    ]
    assert f"user ID {BANNED}" in card.kwargs["text"]

    await _decide(f"apl_no_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)
    assert await _rows(db) == []


async def test_a_delivered_appeal_is_announced(db: AsyncSession) -> None:
    await _banned_in_a(db)
    await delivered_alerts()

    [row] = await _rows(db)
    assert row.announced_at is not None


async def test_an_appeal_is_not_dropped_by_a_join_request_or_the_daily_close(
    db: AsyncSession,
) -> None:
    app = await _lost_appeal(db)
    await _age_rows(db)
    update, context = _join_request(app)
    update.chat_join_request.from_user.id = BANNED

    await handlers.on_join_request(update, context)
    app.bot.decline_chat_join_request.reset_mock()
    assert await retention.close_old_requests(app, lambda: _SessionContext(db)) == 0

    app.bot.decline_chat_join_request.assert_not_awaited()
    assert [row.telegram_user_id for row in await _rows(db)] == [BANNED]


async def test_an_appeal_for_a_ban_lifted_elsewhere_is_not_listed(db: AsyncSession) -> None:
    await _lost_appeal(db)
    ban = await db.scalar(select(Ban))
    await local_unban(db, MagicMock(unban=AsyncMock(), is_configured=False), ban_id=ban.id)

    assert await waiting.waiting_people(db, [CHANNEL_A]) == []


# --- 8: a link that got through ----------------------------------------------------


async def test_a_delivered_link_ends_the_no_link_wait(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A))
    await _add(
        db,
        WaitingPerson(
            channel_id=CHANNEL_A, telegram_user_id=JOINER, kind=waiting.LINK_NOT_SENT, name="Jo"
        ),
    )

    await handlers.on_join_request(*_join_request(_admin_app()))
    await drain_alerts()

    assert await waiting.waiting_people(db, [CHANNEL_A]) == []
    assert [row.kind for row in await _rows(db)] == [waiting.LINK_SENT]
