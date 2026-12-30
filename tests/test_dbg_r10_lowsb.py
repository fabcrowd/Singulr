"""Round 10, low findings: a moot question, old names, repeated admin checks, an unused mark."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram.error import BadRequest, Forbidden, TimedOut

from singulr.bot import handlers, security_wizard
from singulr.models import Ban, ChannelSecuritySettings, ChatRole, MessageLog
from singulr.services import telegram_actions
from singulr.services.tokens import create_token
from tests import test_review_findings
from tests.test_ban_scoping import CHANNEL_B, _add
from tests.test_review_findings import (
    ADMIN_A,
    ADMIN_B,
    BANNED,
    CHANNEL_A,
    _app,
    _channel,
    _profile,
    _query,
    _replies,
    _sent,
)
from tests.verify_helpers import drain_alerts

pytestmark = pytest.mark.asyncio

db = test_review_findings.db

STRANGER = 4040


# --- low:3: Strict has no automation question ------------------------------------


async def test_the_automation_button_on_a_strict_chat_asks_nothing(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def factory():
        yield db

    monkeypatch.setattr("singulr.bot.security_wizard.SessionLocal", factory)
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        ChannelSecuritySettings(
            channel_id=CHANNEL_A,
            security_preset="strict",
            wizard_completed_at=handlers.datetime.now(handlers.UTC),
        ),
    )
    app = _app({(CHANNEL_A, ADMIN_A): "administrator"})
    update, context = _query(f"setup_ed_4_{CHANNEL_A}", ADMIN_A, app)
    update.callback_query.message.chat.type = "private"
    update.effective_user = None
    update.get_bot.return_value = app.bot

    await security_wizard.on_setup_policy_callback(update, context)

    [call] = update.callback_query.message.reply_text.await_args_list
    assert "reply_markup" not in call.kwargs, _replies(update)
    [text] = _replies(update)
    assert "held for you" in text and "at every level" in text and "refuse" not in text, text


# --- low:4: the names of the request being decided -------------------------------


@pytest.mark.parametrize(
    ("username", "name"), [("new_name", "New Name"), (None, "New Name")], ids=["renamed", "dropped"]
)
@pytest.mark.parametrize("banned_device", [False, True], ids=["other_device", "same_device"])
async def test_a_refusal_uses_the_names_of_this_join(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    username: str | None,
    name: str,
    banned_device: bool,
) -> None:
    @asynccontextmanager
    async def factory():
        yield db_session

    monkeypatch.setattr("singulr.db.SessionLocal", factory)
    monkeypatch.setattr("singulr.bot.handlers.SessionLocal", factory)
    app = test_review_findings._admin_app()
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: app)
    profile = _profile(BANNED, status="held")
    profile.channel_id = 42
    profile.username_snapshot = "old_name"
    profile.display_name_snapshot = "Old Name"
    db_session.add_all(
        [
            profile,
            Ban(
                telegram_user_id=BANNED,
                fingerprint_hash=profile.fingerprint_hash if banned_device else "0x" + "a" * 64,
                reason="spam",
                channel_id=42,
                username_snapshot="old_name",
                display_name_snapshot="Old Name",
            ),
            ChatRole(chat_id=-100902, role="ops", attached_channel_id=42),
        ]
    )
    await db_session.commit()
    token = await create_token(
        db_session,
        telegram_user_id=BANNED,
        channel_id=42,
        join_username=username,
        join_display_name=name,
    )

    await api_client.post("/api/verify/precheck", json={"token": token, "visitor_id": "r10"})
    await drain_alerts()

    [card] = [text for _, text in _sent(app) if "BLOCKED" in text]
    assert f"Display name: {name}" in card and "old_name" not in card, card
    bans = (await db_session.scalars(select(Ban).where(Ban.telegram_user_id == BANNED))).all()
    recorded = [b for b in bans if b.fingerprint_hash == profile.fingerprint_hash]
    assert [(b.username_snapshot, b.display_name_snapshot) for b in recorded] == [(username, name)]
    await db_session.refresh(profile)
    assert (profile.username_snapshot, profile.display_name_snapshot) == (username, name)


# --- low:5: private /held and /security remember the answer ----------------------


def _private_command(user_id: int, app: MagicMock) -> tuple:
    update = MagicMock()
    update.effective_chat.id = user_id
    update.effective_chat.type = "private"
    update.effective_user.id = user_id
    update.message.sender_chat = None
    update.message.is_topic_message = False
    update.message.reply_text = AsyncMock()
    update.get_bot.return_value = app.bot
    context = MagicMock()
    context.application = app
    context.user_data = {}
    return update, context


async def _ask(command, user_id: int, app: MagicMock) -> str:
    update, context = _private_command(user_id, app)
    await command(update, context)
    await drain_alerts()
    return update.message.reply_text.await_args.args[0]


async def _two_chats(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def factory():
        yield db

    monkeypatch.setattr("singulr.bot.security_wizard.SessionLocal", factory)
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _channel(CHANNEL_B, ADMIN_B))


async def test_a_strangers_repeats_cost_no_telegram_call(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _two_chats(db, monkeypatch)
    app = _app()
    counted = AsyncMock(side_effect=app.bot.get_chat_member)
    app.bot.get_chat_member = counted
    await _ask(handlers.held_command, STRANGER, app)
    first = counted.await_count

    for command in (handlers.held_command, security_wizard.security_command) * 2:
        await _ask(command, STRANGER, app)

    assert first == 2
    assert counted.await_count == first


@pytest.mark.parametrize(
    ("error", "asked_again"),
    [
        (BadRequest("User not found"), False),
        (BadRequest("Participant_id_invalid"), False),
        (TimedOut(), True),
        (BadRequest("Member list is inaccessible"), True),
        (Forbidden("Forbidden: bot was kicked from the channel chat"), True),
    ],
    ids=["no_such_user", "not_a_participant", "no_answer", "bot_lacks_rights", "bot_removed"],
)
async def test_only_an_answer_is_remembered(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, error: Exception, asked_again: bool
) -> None:
    await _two_chats(db, monkeypatch)
    app = _app()
    app.bot.get_chat_member = AsyncMock(side_effect=error)

    await _ask(handlers.held_command, STRANGER, app)
    first = app.bot.get_chat_member.await_count
    await _ask(handlers.held_command, STRANGER, app)

    assert app.bot.get_chat_member.await_count == first * (2 if asked_again else 1)


async def test_a_removed_admin_loses_private_held_after_the_period(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _two_chats(db, monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(security_wizard, "time", SimpleNamespace(monotonic=lambda: now[0]))
    statuses = {(CHANNEL_B, ADMIN_B): "administrator"}
    app = _app(statuses)
    assert await _ask(handlers.held_command, ADMIN_B, app) == "Nobody is held right now."

    del statuses[(CHANNEL_B, ADMIN_B)]
    now[0] += security_wizard.ADMIN_MEMORY_SECONDS

    assert await _ask(handlers.held_command, ADMIN_B, app) == handlers.NOT_ADMIN_TEXT


async def test_the_admin_memory_is_bounded(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(security_wizard, "ADMIN_MEMORY_ACCOUNTS", 2)
    bot = _app().bot

    for user_id in (1, 2, 3):
        await security_wizard.remembers_admin(bot, CHANNEL_A, user_id)

    assert list(security_wizard._admin_memory) == [2, 3]


# --- low:6: a private alert stores nothing ---------------------------------------


async def test_a_private_alert_leaves_no_row_about_the_admin(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def factory():
        yield db

    monkeypatch.setattr("singulr.db.SessionLocal", factory)
    await _add(db, _channel(CHANNEL_B, ADMIN_B))
    app = _app()
    app.bot.get_chat_administrators = AsyncMock(
        return_value=[SimpleNamespace(user=SimpleNamespace(id=301, is_bot=False))]
    )

    async def send(**kwargs):
        if kwargs["chat_id"] == ADMIN_B:
            raise BadRequest("chat not found")

    app.bot.send_message.side_effect = send
    got = await telegram_actions.log_to_ops_channel(
        app, "PENDING_REVIEW", channel_id=CHANNEL_B, user_id=7
    )
    await drain_alerts()

    assert got.result() == 301
    assert (await db.scalars(select(MessageLog))).all() == []
