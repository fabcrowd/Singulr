"""Round 8 defects of /appeal: a decided request, the operator's appeals and the API unban."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram.error import Forbidden

from singulr.api import admin
from singulr.bot import runtime
from singulr.models import AppealRecord, Ban
from singulr.services.bans import record_ban
from singulr.services.reinstatement import create_appeal
from tests import test_review_findings
from tests.test_ban_scoping import BANNED, CHANNEL_A, _add, _profile
from tests.test_e2e_findings import _appeal, _banned_in_a, _decide
from tests.test_review_findings import ADMIN_A, OPS_CHAT, _app, _channel, _sent
from tests.verify_helpers import drain_alerts

db = test_review_findings.db


def _week_on() -> str:
    until = datetime.now(UTC) + timedelta(days=7)
    return f"{until.day} {until:%B %Y}"


async def _appeals(db: AsyncSession) -> list[AppealRecord]:
    return list(await db.scalars(select(AppealRecord).order_by(AppealRecord.id)))


async def test_after_keep_ban_appeal_says_it_was_refused(db: AsyncSession) -> None:
    app, _ = await _banned_in_a(db)
    [appeal] = await _appeals(db)
    await _decide(f"apl_no_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)

    assert await _appeal(app) == [
        "The admins already answered your request: the ban stays. "
        f"You can ask again after {_week_on()}."
    ]


async def _operator_ban(db: AsyncSession) -> MagicMock:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED))
    await record_ban(db, telegram_user_id=BANNED, channel_id=0)
    return _app()


async def test_an_appeal_for_the_operator_is_logged_and_posted(
    db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    app = await _operator_ban(db)

    with caplog.at_level(logging.INFO):
        await _appeal(app)

    [appeal] = await _appeals(db)
    [line] = [r.getMessage() for r in caplog.records if r.name == "singulr.bot.appeals"]
    assert [r.levelname for r in caplog.records if r.name == "singulr.bot.appeals"] == ["WARNING"]
    assert f"Appeal {appeal.id} " in line and "GET /api/admin/appeals" in line
    assert str(BANNED) not in line and "Sam" not in line

    [(chat, notice)] = _sent(app)
    assert chat == OPS_CHAT
    assert f"appeal {appeal.id}" in notice.lower()
    assert "GET /api/admin/appeals" in notice and "POST /api/admin/unban" in notice
    assert f"ban_id {appeal.ban_id}" in notice
    assert str(BANNED) not in notice and "Sam" not in notice


async def _api_unban(db, app, monkeypatch, ban_id: int) -> dict:
    monkeypatch.setattr(runtime, "_application", app)
    body = await admin.unban_user(admin.UnbanBody(ban_id=ban_id), None, db)
    await drain_alerts()
    return body


async def test_an_api_unban_closes_the_appeal_and_tells_the_person(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await _operator_ban(db)
    await _appeal(app)
    [appeal] = await _appeals(db)
    app.bot.send_message.reset_mock()

    body = await _api_unban(db, app, monkeypatch, appeal.ban_id)

    assert _sent(app) == [(BANNED, "Your ban was lifted. Ask to join again to get a new link.")]
    assert (body["person_told"], body["appeals_closed"]) == (True, [appeal.id])
    assert body["message"] == "Ban lifted. The person was told."
    await db.refresh(appeal)
    assert appeal.status == "approved"


async def test_an_api_unban_says_when_the_person_was_not_told(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await _operator_ban(db)
    await _appeal(app)
    [appeal] = await _appeals(db)
    app.bot.send_message = AsyncMock(side_effect=Forbidden("bot was blocked by the user"))

    body = await _api_unban(db, app, monkeypatch, appeal.ban_id)

    assert body["person_told"] is False
    assert "bot was blocked" in body["person_not_told"]
    assert body["message"] == "Ban lifted. The person was not told."


async def test_an_api_unban_without_a_running_bot_says_so(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await _operator_ban(db)
    await _appeal(app)
    [appeal] = await _appeals(db)

    body = await _api_unban(db, None, monkeypatch, appeal.ban_id)

    assert (body["person_told"], body["person_not_told"]) == (False, "the bot is not running")


async def test_an_api_unban_says_when_the_chat_still_bans(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = await _banned_in_a(db)
    [appeal] = await _appeals(db)
    app.bot.unban_chat_member = AsyncMock(side_effect=Forbidden("not enough rights"))
    app.bot.send_message.reset_mock()

    body = await _api_unban(db, app, monkeypatch, appeal.ban_id)

    assert body["telegram_unban_failed"] == [CHANNEL_A]
    [(_, told)] = _sent(app)
    assert "could not unban you in every chat" in told


@pytest.mark.parametrize("bot_running", [True, False])
async def test_the_card_retries_an_unban_the_api_could_not_make(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, bot_running: bool
) -> None:
    app, _ = await _banned_in_a(db)
    [appeal] = await _appeals(db)
    app.bot.unban_chat_member = AsyncMock(side_effect=Forbidden("not enough rights"))

    body = await _api_unban(db, app if bot_running else None, monkeypatch, appeal.ban_id)

    assert (body["telegram_unban_failed"], body["appeals_closed"]) == ([CHANNEL_A], [])
    app.bot.unban_chat_member = AsyncMock()
    await _decide(f"apl_ok_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)

    app.bot.unban_chat_member.assert_awaited_once_with(
        chat_id=CHANNEL_A, user_id=BANNED, only_if_banned=True
    )
    await db.refresh(appeal)
    assert appeal.status == "approved"


async def test_the_card_still_unbans_when_the_operator_ban_stopped_the_api(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = await _banned_in_a(db)
    await record_ban(db, telegram_user_id=BANNED, channel_id=0)
    [appeal] = await _appeals(db)
    app.bot.unban_chat_member.reset_mock()

    body = await _api_unban(db, app, monkeypatch, appeal.ban_id)

    app.bot.unban_chat_member.assert_not_awaited()
    assert body["appeals_closed"] == []
    await _decide(f"apl_ok_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)
    app.bot.unban_chat_member.assert_awaited_once_with(
        chat_id=CHANNEL_A, user_id=BANNED, only_if_banned=True
    )


async def test_a_later_unban_of_the_operator_ban_keeps_the_card_working(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = await _banned_in_a(db)
    await record_ban(db, telegram_user_id=BANNED, channel_id=0)
    operator = await db.scalar(select(Ban).where(Ban.channel_id == 0))
    [appeal] = await _appeals(db)
    await _api_unban(db, app, monkeypatch, appeal.ban_id)

    body = await _api_unban(db, app, monkeypatch, operator.id)

    assert body["appeals_closed"] == []
    app.bot.unban_chat_member.reset_mock()
    await _decide(f"apl_ok_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)
    app.bot.unban_chat_member.assert_awaited_once_with(
        chat_id=CHANNEL_A, user_id=BANNED, only_if_banned=True
    )


async def test_an_api_unban_closes_an_appeal_that_has_no_card_also_when_it_fails(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    departed = -100999
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED))
    await record_ban(db, telegram_user_id=BANNED, channel_id=departed)
    ban = await db.scalar(select(Ban))
    appeal = await create_appeal(db, telegram_user_id=BANNED, reason="x", ban_id=ban.id)

    body = await _api_unban(db, None, monkeypatch, ban.id)

    assert body["telegram_unban_failed"] == [departed]
    assert body["appeals_closed"] == [appeal.id]


async def test_an_api_unban_leaves_the_appeal_about_another_ban_open(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = await _banned_in_a(db)
    await record_ban(db, telegram_user_id=BANNED, channel_id=0)
    operator = await db.scalar(select(Ban).where(Ban.channel_id == 0))
    [appeal] = await _appeals(db)
    app.bot.send_message.reset_mock()

    body = await _api_unban(db, app, monkeypatch, operator.id)

    assert body["appeals_closed"] == []
    [(_, told)] = _sent(app)
    assert "another ban still applies" in told
    await db.refresh(appeal)
    assert appeal.status == "pending"


async def test_keep_ban_after_an_api_unban_says_it_was_lifted(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = await _banned_in_a(db)
    [appeal] = await _appeals(db)
    await _api_unban(db, app, monkeypatch, appeal.ban_id)

    pressed = await _decide(f"apl_no_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)

    pressed.callback_query.message.reply_text.assert_awaited_once_with(
        "This ban was already lifted."
    )
    pressed.callback_query.edit_message_text.assert_awaited_once()
