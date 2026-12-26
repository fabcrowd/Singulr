"""Unit tests for singulr.bot.handlers join and verification paths."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import Chat, Update, User
from telegram.constants import ChatType

from singulr.bot.handlers import apply_verification_decision, on_channel_message, on_join_request, start_command
from singulr.config import get_settings
from singulr.models import MessageLog, Profile, StylometryProfile
from singulr.services.tokens import TokenRateLimitError


def _mock_app() -> MagicMock:
    app = MagicMock()
    app.bot.send_message = AsyncMock()
    return app


@pytest.mark.asyncio
async def test_start_command_sends_verify_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """/start creates a token and replies with the verify link."""
    monkeypatch.setenv("CHANNEL_ID", "100")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://singulr.example")
    get_settings.cache_clear()
    # The user has asked to join chat 100 recently.
    monkeypatch.setattr(
        "singulr.bot.handlers._own_verification_chats", AsyncMock(return_value={100})
    )

    user = User(id=5001, is_bot=False, first_name="Test")
    chat = Chat(id=5001, type=ChatType.PRIVATE)
    message = MagicMock()
    message.reply_text = AsyncMock()
    update = Update(update_id=1, message=message)
    update._effective_user = user
    update._effective_chat = chat
    context = MagicMock()

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session = AsyncMock()
        session.scalars = AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[])))
        session.scalar = AsyncMock(return_value=None)  # no ban on the account
        session_local.return_value.__aenter__ = AsyncMock(return_value=session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        with patch("singulr.bot.handlers.create_token", new_callable=AsyncMock, return_value="tok-abc"):
            await start_command(update, context)

    message.reply_text.assert_awaited_once()
    text = message.reply_text.await_args.args[0]
    assert "tok-abc" in text
    assert "https://singulr.example/verify" in text


@pytest.mark.asyncio
async def test_apply_verification_decision_approve_grants_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Approve decision grants channel access and notifies the user."""
    grant_access = AsyncMock()
    notify = AsyncMock()
    letting_in = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.notify_letting_in", letting_in)
    log_channel = AsyncMock()
    log_ops = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.grant_access", grant_access)
    monkeypatch.setattr("singulr.bot.handlers.notify_user_result", notify)
    monkeypatch.setattr("singulr.bot.handlers.log_to_channel", log_channel)
    monkeypatch.setattr("singulr.bot.handlers.log_to_ops_channel", log_ops)
    monkeypatch.setattr("singulr.bot.handlers._ban_history_for_fingerprint", AsyncMock(return_value=None))

    app = _mock_app()
    await apply_verification_decision(
        app,
        decision="approve",
        telegram_user_id=5002,
        channel_id=100,
    )

    grant_access.assert_awaited_once_with(app, 100, 5002)
    letting_in.assert_awaited_once_with(app, 100, 5002, by_admin=False, with_link=True)
    notify.assert_not_awaited()
    log_channel.assert_awaited_once()
    log_ops.assert_not_awaited()


@pytest.mark.usefixtures("app_db")
@pytest.mark.asyncio
async def test_apply_verification_decision_flag_admits_without_ban(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flag decision admits the user and sends the admins a note without banning."""
    ban_member = AsyncMock()
    grant_access = AsyncMock()
    notify = AsyncMock()
    letting_in = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.notify_letting_in", letting_in)
    log_channel = AsyncMock()
    log_ops = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.ban_member", ban_member)
    monkeypatch.setattr("singulr.bot.handlers.grant_access", grant_access)
    monkeypatch.setattr("singulr.bot.handlers.notify_user_result", notify)
    monkeypatch.setattr("singulr.bot.handlers.log_to_channel", log_channel)
    monkeypatch.setattr("singulr.bot.handlers.log_to_ops_channel", log_ops)
    monkeypatch.setattr("singulr.bot.handlers._ban_history_for_fingerprint", AsyncMock(return_value=None))

    app = _mock_app()
    await apply_verification_decision(
        app,
        decision="flag",
        telegram_user_id=5003,
        channel_id=100,
        reason="Elevated risk",
        risk_factors=["ip_velocity"],
    )

    ban_member.assert_not_awaited()
    grant_access.assert_awaited_once_with(app, 100, 5003)
    letting_in.assert_awaited_once_with(app, 100, 5003, by_admin=False, with_link=True)
    notify.assert_not_awaited()
    # The log chat's line goes with the note, which drops it when the note lands there.
    log_channel.assert_not_awaited()
    log_ops.assert_awaited_once()
    assert log_ops.await_args.kwargs["log_line"].startswith("⚠️ Let in with a note: ")


@pytest.mark.asyncio
@patch("singulr.bot.handlers.send_verification_dm", new_callable=AsyncMock)
@patch("singulr.bot.handlers.get_channel_title", new_callable=AsyncMock, return_value="Singulr")
@patch("singulr.bot.handlers.active_account_ban", new_callable=AsyncMock, return_value=None)
async def test_on_join_request_dms_verify_link(
    mock_ban: AsyncMock,
    mock_title: AsyncMock,
    mock_dm: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Join request sends a verification DM and restricts nobody."""
    monkeypatch.setenv("CHANNEL_ID", "-100200")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://singulr.example")
    get_settings.cache_clear()

    user = User(id=5004, is_bot=False, first_name="Joiner")
    request = MagicMock()
    request.from_user = user
    request.chat = Chat(id=-100200, type=ChatType.SUPERGROUP)
    update = MagicMock()
    update.chat_join_request = request
    context = MagicMock()
    context.application = _mock_app()
    context.application.bot.get_user_profile_photos = AsyncMock(
        return_value=MagicMock(total_count=0)
    )

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session = AsyncMock()
        session_local.return_value.__aenter__ = AsyncMock(return_value=session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        with patch(
            "singulr.bot.handlers.create_token",
            new_callable=AsyncMock,
            return_value="join-tok",
        ) as create:
            await on_join_request(update, context)

    context.application.bot.restrict_chat_member.assert_not_called()
    mock_dm.assert_awaited_once()
    assert "join-tok" in mock_dm.await_args.args[2]
    assert create.await_args.kwargs["join_has_profile_photo"] is False


@pytest.mark.asyncio
async def test_start_command_handles_token_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """/start replies gracefully when the user exceeds the token quota."""
    monkeypatch.setenv("CHANNEL_ID", "100")
    get_settings.cache_clear()
    # The user has asked to join chat 100 recently.
    monkeypatch.setattr(
        "singulr.bot.handlers._own_verification_chats", AsyncMock(return_value={100})
    )

    user = User(id=5005, is_bot=False, first_name="Test")
    chat = Chat(id=5005, type=ChatType.PRIVATE)
    message = MagicMock()
    message.reply_text = AsyncMock()
    update = Update(update_id=2, message=message)
    update._effective_user = user
    update._effective_chat = chat
    context = MagicMock()

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session = AsyncMock()
        session.scalars = AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[])))
        session.scalar = AsyncMock(return_value=None)  # no ban on the account
        session_local.return_value.__aenter__ = AsyncMock(return_value=session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        with patch(
            "singulr.bot.handlers.create_token",
            new_callable=AsyncMock,
            side_effect=TokenRateLimitError("quota"),
        ):
            await start_command(update, context)

    message.reply_text.assert_awaited_once()
    assert "too many" in message.reply_text.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_on_channel_message_logs_stylometry_profile(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Channel text messages update MessageLog and StylometryProfile for The Watcher."""
    monkeypatch.setenv("CHANNEL_ID", "-100300")
    get_settings.cache_clear()

    user = User(id=8001, is_bot=False, first_name="Poster")
    chat = Chat(id=-100300, type=ChatType.CHANNEL)
    message = MagicMock()
    message.message_id = 321
    message.text = "Hello this is a test message for the channel watcher today."
    update = MagicMock()
    update.effective_message = message
    update.effective_user = user
    update.effective_chat = chat
    context = MagicMock()

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_channel_message(update, context)

    log_count = await db_session.scalar(select(func.count()).select_from(MessageLog))
    log = await db_session.scalar(select(MessageLog))
    profile = await db_session.get(StylometryProfile, 8001)
    assert log_count == 1
    assert log is not None
    assert log.channel_id == -100300
    assert log.message_id == 321
    assert log.display_name_snapshot == "Poster"
    assert profile is not None
    assert profile.message_count == 1
    assert profile.feature_vector


@pytest.mark.asyncio
async def test_on_channel_message_logs_identity_change_once(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A changed username/display name is logged once and snapshots are updated."""
    monkeypatch.setenv("CHANNEL_ID", "-100300")
    get_settings.cache_clear()
    db_session.add(
        Profile(
            telegram_user_id=8005,
            channel_id=-100300,
            fingerprint_hash="0x" + "ab" * 32,
            keystroke_profile={},
            device_type="mobile",
            username_snapshot="old_name",
            display_name_snapshot="Old Name",
        )
    )
    await db_session.commit()

    user = User(
        id=8005,
        is_bot=False,
        first_name="New",
        last_name="Name",
        username="new_name",
    )
    chat = Chat(id=-100300, type=ChatType.CHANNEL)
    message = MagicMock(text="This message is long enough to build a style profile.")
    update = MagicMock(
        effective_message=message,
        effective_user=user,
        effective_chat=chat,
    )
    context = MagicMock()
    context.application = _mock_app()
    log_change = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.log_to_channel", log_change)

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_channel_message(update, context)
        await on_channel_message(update, context)

    log_change.assert_awaited_once()
    assert log_change.await_args.args[1] == "IDENTITY_CHANGE"
    body = log_change.await_args.kwargs["body"]
    assert "@old_name" in body
    assert "@new_name" in body
    profile = await db_session.scalar(
        select(Profile).where(Profile.telegram_user_id == 8005)
    )
    assert profile is not None
    assert profile.username_snapshot == "new_name"
    assert profile.display_name_snapshot == "New Name"


def _make_group_message_update(user_id: int, chat_id: int, text: str) -> MagicMock:
    user = User(id=user_id, is_bot=False, first_name="Member")
    chat = Chat(id=chat_id, type=ChatType.SUPERGROUP)
    message = MagicMock()
    message.text = text
    update = MagicMock()
    update.effective_message = message
    update.effective_user = user
    update.effective_chat = chat
    return update


@pytest.mark.asyncio
async def test_discussion_group_message_logs_stylometry(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Messages in the channel's linked discussion group feed The Watcher."""
    monkeypatch.setenv("CHANNEL_ID", "-100300")
    get_settings.cache_clear()

    update = _make_group_message_update(
        8002, -100999, "Members chat in the linked discussion group not the channel."
    )
    context = MagicMock()
    context.application.bot_data = {}
    context.bot.get_chat = AsyncMock(return_value=MagicMock(linked_chat_id=-100999))

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_channel_message(update, context)

    profile = await db_session.get(StylometryProfile, 8002)
    assert profile is not None
    context.bot.get_chat.assert_awaited_once_with(-100300)
    # Linked chat id is cached — a second message must not call get_chat again.
    update2 = _make_group_message_update(8002, -100999, "Second message reuses the cached id.")
    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_channel_message(update2, context)
    context.bot.get_chat.assert_awaited_once()
    profile = await db_session.get(StylometryProfile, 8002)
    assert profile.message_count == 2


@pytest.mark.asyncio
async def test_unrelated_group_message_is_ignored(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Messages from groups not linked to the configured channel are not logged."""
    monkeypatch.setenv("CHANNEL_ID", "-100300")
    get_settings.cache_clear()

    update = _make_group_message_update(8003, -100555, "Some other group the bot was added to.")
    context = MagicMock()
    context.application.bot_data = {}
    context.bot.get_chat = AsyncMock(return_value=MagicMock(linked_chat_id=-100999))

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_channel_message(update, context)

    assert await db_session.get(StylometryProfile, 8003) is None


@pytest.mark.asyncio
async def test_message_ignored_when_no_channel_configured(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F4: with nothing configured, the watcher fails closed and profiles no one."""
    monkeypatch.delenv("CHANNEL_ID", raising=False)
    monkeypatch.setattr(
        "singulr.config.Settings.model_config",
        {"env_file": None, "extra": "ignore"},
    )
    get_settings.cache_clear()

    update = _make_group_message_update(8004, -100777, "A message in some random group.")
    context = MagicMock()
    context.application.bot_data = {}
    context.bot.get_chat = AsyncMock(return_value=MagicMock(linked_chat_id=0))

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_channel_message(update, context)

    assert await db_session.get(StylometryProfile, 8004) is None
