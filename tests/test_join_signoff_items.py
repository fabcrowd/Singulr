"""Join flow: message order, private commands, the daily close and an unreadable membership."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from html import escape
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import Chat, Message, MessageEntity, Update, User
from telegram.error import BadRequest, Forbidden, NetworkError
from telegram.ext import CommandHandler

from singulr.bot import handlers
from singulr.config import get_settings
from singulr.models import Profile, WaitingPerson
from singulr.services import retention
from singulr.services.bans import record_ban
from tests import test_review_findings
from tests.test_ban_scoping import CHANNEL_A, _add, _profile, _SessionContext
from tests.test_review_findings import ADMIN_A, _channel, _sent
from tests.test_waiting import JOINER, _admin_app, _join_request, _press, _rows, _wait_row
from tests.verify_helpers import drain_alerts

db = test_review_findings.db

AUTOMATIC = "You passed the check. I am letting you into Harbor now."
BY_ADMIN = "An admin approved your request. I am letting you into Harbor now."
NOT_YET = "I could not let you in yet. The admins have been told and will sort it out."
GONE = "Your request to join is no longer open. Ask to join the chat again."


# --- 1: nothing is promised before the approval ----------------------------------


def _ordered(app: MagicMock) -> list[str]:
    """What the joiner was sent and when the request was approved, in order."""
    log: list[str] = []
    approve = app.bot.approve_chat_join_request.side_effect

    async def send(**kwargs) -> None:
        if kwargs["chat_id"] == JOINER:
            log.append(kwargs["text"])

    async def approving(**kwargs) -> None:
        log.append("approve")
        if isinstance(approve, Exception):
            raise approve
        await approve(**kwargs)

    app.bot.send_message.side_effect = send
    app.bot.approve_chat_join_request.side_effect = approving
    return log


def _harbor_app(title: str | None = "Harbor") -> MagicMock:
    app = _admin_app()
    app.bot.get_chat.return_value = SimpleNamespace(title=title, username="harbor")
    return app


async def _decide(app: MagicMock) -> str:
    result = await handlers.apply_verification_decision(
        app, decision="approve", telegram_user_id=JOINER, channel_id=CHANNEL_A
    )
    await drain_alerts()
    return result


async def test_an_automatic_admission_tells_first_and_promises_nothing(db: AsyncSession) -> None:
    app = _harbor_app()
    log = _ordered(app)

    assert await _decide(app) == "approve"

    link = '<a href="https://t.me/harbor">Open channel</a>'
    assert log == [f"{AUTOMATIC}\n\n{link}", "approve"]


@pytest.mark.parametrize("button", ["approve", "permit", "letin"])
async def test_an_admin_approval_tells_the_joiner_first(db: AsyncSession, button: str) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(JOINER, status="held"))
    app = _harbor_app()
    log = _ordered(app)

    replies = await _press(f"{button}_{CHANNEL_A}_{JOINER}", app)
    await drain_alerts()

    assert replies == ["Approved. They are in Harbor."]
    assert log == [BY_ADMIN, "approve"]


@pytest.mark.parametrize(
    ("error", "outcome", "follow_up"),
    [
        (BadRequest("Hide_requester_missing"), "request_gone", GONE),
        (NetworkError("down"), "pending", NOT_YET),
    ],
)
async def test_a_failed_automatic_admission_never_says_they_are_in(
    db: AsyncSession, error: Exception, outcome: str, follow_up: str
) -> None:
    app = _harbor_app()
    app.bot.approve_chat_join_request.side_effect = error
    log = _ordered(app)

    assert await _decide(app) == outcome

    assert log[0].startswith(AUTOMATIC)
    assert log[1:] == ["approve", follow_up]
    assert not any("You're in" in line for line in log)


async def test_a_refused_follow_up_raises_nothing_and_alerts_once(db: AsyncSession) -> None:
    app = _harbor_app()
    app.bot.approve_chat_join_request.side_effect = BadRequest("Not enough rights")

    async def send(**kwargs) -> None:
        if kwargs["chat_id"] == JOINER and kwargs["text"] == NOT_YET:
            raise Forbidden("bot can't initiate conversation with a user")

    app.bot.send_message.side_effect = send

    assert await _decide(app) == "pending"

    alerts = [text for _, text in _sent(app) if "COULD NOT ADMIT" in text]
    assert len(alerts) == 1


async def test_without_a_title_the_message_leaves_it_out(db: AsyncSession) -> None:
    app = _harbor_app()
    app.bot.get_chat.side_effect = NetworkError("down")
    log = _ordered(app)

    await _decide(app)

    assert log[0].startswith("You passed the check. I am letting you in now.")


async def test_a_title_is_escaped_beside_the_link(db: AsyncSession) -> None:
    app = _harbor_app("A <b> & B")
    log = _ordered(app)

    await _decide(app)

    assert escape("A <b> & B", quote=False) in log[0]


async def test_a_current_member_is_told_they_are_in(db: AsyncSession) -> None:
    app = _harbor_app()
    app.bot.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="member", can_invite_users=True)
    )
    log = _ordered(app)

    assert await _decide(app) == "approve"

    [told] = log
    assert told.startswith(escape("You're in!", quote=False))


# --- 2: /start and /verify are private -------------------------------------------


def _command_update(command: str, chat_type: str) -> Update:
    bot = MagicMock(username="singulr_bot")
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=ADMIN_A if chat_type == "private" else CHANNEL_A, type=chat_type),
        from_user=User(id=ADMIN_A, is_bot=False, first_name="Ada"),
        text=f"/{command}",
        entities=[MessageEntity("bot_command", 0, len(command) + 1)],
    )
    message.set_bot(bot)
    return Update(update_id=1, message=message)


@pytest.mark.parametrize(
    ("chat_type", "answered"),
    [("private", True), ("group", False), ("supergroup", False), ("channel", False)],
)
@pytest.mark.parametrize("command", ["start", "verify"])
def test_start_and_verify_answer_only_in_private(
    monkeypatch: pytest.MonkeyPatch, command: str, chat_type: str, answered: bool
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:TEST-token")
    get_settings.cache_clear()
    app = handlers.build_bot_application()
    get_settings.cache_clear()
    [handler] = [
        h for h in app.handlers[0] if isinstance(h, CommandHandler) and command in h.commands
    ]

    assert bool(handler.check_update(_command_update(command, chat_type))) is answered


# --- 3: the daily close never admits a banned account ----------------------------


def _old() -> datetime:
    return datetime.now(UTC) - timedelta(days=15)


async def _close(db: AsyncSession, app: MagicMock) -> int:
    return await retention.close_old_requests(app, lambda: _SessionContext(db))


async def _status(db: AsyncSession) -> str:
    return await db.scalar(select(Profile.status).execution_options(populate_existing=True))


def _in_chat_app() -> MagicMock:
    app = _admin_app()
    app.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
    return app


@pytest.mark.parametrize("ban_channel", [0, CHANNEL_A], ids=["operator", "chat"])
@pytest.mark.parametrize("status", ["left", "held"])
async def test_the_close_does_not_admit_a_banned_account(
    db: AsyncSession, caplog: pytest.LogCaptureFixture, status: str, ban_channel: int
) -> None:
    # The ban is made first: making it later would rewrite the rows the close reads.
    await record_ban(db, telegram_user_id=JOINER, channel_id=ban_channel)
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        _profile(JOINER, status=status, held_at=_old(), created_at=_old()),
    )
    await _wait_row(db, created_at=_old())

    with caplog.at_level(logging.INFO, logger="singulr.services.retention"):
        await _close(db, _in_chat_app())

    assert await _status(db) == "left"
    assert await _rows(db) == []
    lines = [r for r in caplog.records if r.name == "singulr.services.retention"]
    assert len(lines) == 1


async def test_the_close_still_admits_an_account_with_no_ban(db: AsyncSession) -> None:
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        _profile(JOINER, status="held", held_at=_old(), created_at=_old()),
    )

    await _close(db, _in_chat_app())

    assert await _status(db) == "approved"


# --- 4: a close that fails is counted again --------------------------------------


@pytest.mark.parametrize("failing", ["membership", "decline"])
@pytest.mark.parametrize("record", ["held", "waiting"])
async def test_a_failed_close_is_counted_in_the_next_reminder(
    db: AsyncSession, failing: str, record: str
) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A))
    if record == "held":
        await _add(
            db,
            _profile(
                JOINER, status="held", held_at=_old(), created_at=_old(), announced_at=_old()
            ),
        )
        model = Profile
    else:
        await _wait_row(db, created_at=_old(), announced_at=_old())
        model = WaitingPerson
    app = _admin_app()
    if failing == "membership":
        app.bot.get_chat_member = AsyncMock(side_effect=NetworkError("down"))
    else:
        app.bot.decline_chat_join_request.side_effect = NetworkError("down")

    assert await _close(db, app) == 0
    await drain_alerts()

    query = select(model.announced_at).execution_options(populate_existing=True)
    assert (await db.scalars(query)).all() == [None]
    assert _sent(app) == []


# --- 5: an unreadable membership marks nobody as gone ----------------------------


@pytest.mark.parametrize("readable", [True, False])
async def test_an_unreadable_membership_marks_nobody_as_left(
    db: AsyncSession, readable: bool
) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(JOINER))
    app = _admin_app()
    if not readable:
        app.bot.get_chat_member = AsyncMock(side_effect=NetworkError("down"))

    await handlers.on_join_request(*_join_request(app))
    await drain_alerts()

    assert await _status(db) == ("left" if readable else "approved")
    # The rest of the request is handled as before: the joiner gets a link.
    assert any("/verify?token=" in text for chat, text in _sent(app) if chat == JOINER)
