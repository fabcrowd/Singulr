"""A banned account asks again and the decline does or does not reach Telegram."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from telegram.constants import ChatMemberStatus
from telegram.error import BadRequest, TimedOut

from singulr import db
from singulr.bot import handlers
from singulr.config import get_settings
from singulr.domain.ban_taxonomy import BanCategory
from singulr.models import ActionLog, WaitingPerson
from singulr.services.action_log import Action

CHAT = -1001234567890
USER = 7


@pytest.fixture
async def published(app_db, monkeypatch: pytest.MonkeyPatch):
    """A stored ban for USER in CHAT; returns the mock that stands for the announcement."""
    monkeypatch.setenv("CHANNEL_ID", str(CHAT))
    get_settings.cache_clear()
    async with db.SessionLocal() as session:
        await handlers.persist_ban(
            session, telegram_user_id=USER, channel_id=CHAT, reason="admin_ban",
            category=BanCategory.OTHER, fingerprint_hash=None,
        )
    mock = AsyncMock()
    monkeypatch.setattr(handlers, "publish_ban", mock)
    yield mock
    get_settings.cache_clear()


async def _ask_again(
    decline_error: Exception | None, status: str = ChatMemberStatus.LEFT
) -> None:
    update = MagicMock()
    request = update.chat_join_request
    request.chat.id = CHAT
    request.chat.type = "supergroup"
    request.date = datetime.now(UTC)
    request.user_chat_id = USER
    request.from_user.id = USER
    request.from_user.first_name = "Tester"
    request.from_user.last_name = None
    request.from_user.username = None
    request.from_user.language_code = "en"

    app = MagicMock()
    app.bot_data = {}
    app.job_queue = None
    app.bot.send_message = AsyncMock()
    app.bot.decline_chat_join_request = AsyncMock(side_effect=decline_error)
    app.bot.get_chat_member = AsyncMock(
        return_value=MagicMock(status=status, is_member=False)
    )
    app.bot.get_chat = AsyncMock(return_value=MagicMock(title="Room", username=None))
    await handlers.on_join_request(update, MagicMock(application=app))


async def _rows(model) -> list:
    async with db.SessionLocal() as session:
        return list(await session.scalars(select(model)))


async def _actions() -> list[str]:
    return [row.action for row in await _rows(ActionLog) if row.subject_id == USER]


async def _assert_not_declined_and_not_listed(published: AsyncMock) -> None:
    assert published.await_args.args[3] == "⚠️ Not declined"
    reason = published.await_args.args[4]
    assert "was declined" not in reason and "/held" not in reason
    assert "join requests" in reason
    assert await _rows(WaitingPerson) == []
    actions = await _actions()
    assert Action.DENIED not in actions
    assert Action.HELD not in actions


async def test_failed_decline_is_not_called_declined(published: AsyncMock) -> None:
    await _ask_again(TimedOut())

    await _assert_not_declined_and_not_listed(published)


async def test_failed_decline_lists_nothing_when_telegram_shows_the_account_banned(
    published: AsyncMock,
) -> None:
    await _ask_again(TimedOut(), status=ChatMemberStatus.BANNED)

    await _assert_not_declined_and_not_listed(published)


async def test_request_that_is_gone_lists_nothing(published: AsyncMock) -> None:
    await _ask_again(BadRequest(handlers.NO_JOIN_REQUEST_ERRORS[0].upper()))

    assert await _rows(WaitingPerson) == []
    assert published.await_args.args[3:5] == (
        "🛑 Refused",
        "Their join request was declined because a ban applies to this account.",
    )


async def test_accepted_decline_is_unchanged(published: AsyncMock) -> None:
    await _ask_again(None)

    assert await _rows(WaitingPerson) == []
    assert (await _actions()).count(Action.DENIED) == 1
    assert "was declined" in published.await_args.args[4]
