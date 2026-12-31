"""Tests for the invite-to-setup onboarding flow (chat role assignment)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from telegram.error import BadRequest, Forbidden

from singulr.bot.chat_setup import (
    ROLE_CHANNEL,
    ROLE_LOG,
    ROLE_OPS,
    ROLE_PENDING,
    load_chat_roles_into_settings,
    on_chat_attach_callback,
    on_chat_setup_callback,
    on_my_chat_member,
)
from singulr.config import get_settings
from singulr.db import Base
from singulr.models import ChannelSecuritySettings, ChatRole
from tests.verify_helpers import drain_alerts


ADDER_ID = 777
CHANNEL_CHAT_ID = -1003753514391


def test_setup_prompt_discloses_shared_intel() -> None:
    """The install prompt tells admins about shared moderation intel + opt-out."""
    from singulr.bot.chat_setup import _prompt_text

    text = _prompt_text("My Channel")
    assert "shared" in text.lower()
    assert "/security" in text


@pytest_asyncio.fixture
async def session_factory():
    """Real in-memory SQLite session factory patched into chat_setup."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    with patch("singulr.bot.chat_setup.SessionLocal", factory):
        yield factory
    await engine.dispose()


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch: pytest.MonkeyPatch):
    """Isolate settings mutations between tests."""
    monkeypatch.delenv("CHANNEL_ID", raising=False)
    monkeypatch.delenv("ADMIN_OPS_CHAT_ID", raising=False)
    monkeypatch.delenv("LOG_CHANNEL_ID", raising=False)
    monkeypatch.setattr(
        "singulr.config.Settings.model_config",
        {"env_file": None, "extra": "ignore"},
    )
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _member_update(
    *,
    chat_id: int = CHANNEL_CHAT_ID,
    chat_type: str = "channel",
    title: str = "singulr public",
    old_status: str = "left",
    new_status: str = "administrator",
    adder_id: int | None = ADDER_ID,
) -> MagicMock:
    """Build a mocked my_chat_member update."""
    update = MagicMock()
    cmu = update.my_chat_member
    cmu.chat.id = chat_id
    cmu.chat.type = chat_type
    cmu.chat.title = title
    cmu.old_chat_member.status = old_status
    cmu.new_chat_member.status = new_status
    if adder_id is None:
        cmu.from_user = None
    else:
        cmu.from_user.id = adder_id
    return update


INVITE_LINK = "https://t.me/+abc123"


def _context() -> MagicMock:
    context = MagicMock()
    context.bot.send_message = AsyncMock()
    context.bot.create_chat_invite_link = AsyncMock(
        return_value=MagicMock(invite_link=INVITE_LINK)
    )
    context.bot.get_chat = AsyncMock(return_value=MagicMock(username=None))
    return context


def _callback_update(
    data: str, *, clicker_id: int = ADDER_ID, chat_admin: bool | None = None
) -> MagicMock:
    """Build a mocked callback query update for chatsetup buttons.

    Telegram lets only an administrator add a bot, so the adder is one by default.
    """
    if chat_admin is None:
        chat_admin = clicker_id == ADDER_ID
    update = MagicMock()
    query = update.callback_query
    query.data = data
    query.answer = AsyncMock()
    query.from_user.id = clicker_id
    status = "administrator" if chat_admin else "member"
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=MagicMock(status=status)
    )
    query.message.reply_text = AsyncMock()
    query.message.chat.type = "private"
    return update


def _replies(update: MagicMock) -> list[str]:
    return [c.args[0] for c in update.callback_query.message.reply_text.await_args_list]


def test_role_question_uses_plain_labels() -> None:
    from singulr.bot.chat_setup import _prompt_text, role_keyboard

    text = _prompt_text("Harbor")
    for line in (
        "Protect this chat: new members are checked before they get in",
        "Alerts group: I post here when something needs your decision",
        "Log chat: I post here a record of every decision",
        "Bans you make are shared with other communities that use me, so they are warned "
        "about the same people. You can turn this off in /security.",
    ):
        assert line in text
    assert "intel" not in text and "audit" not in text
    buttons = [b for row in role_keyboard(-5).inline_keyboard for b in row]
    assert [(b.text, b.callback_data) for b in buttons] == [
        ("🛡 Protect this chat", "chatsetup_channel_-5"),
        ("🛎 Alerts group", "chatsetup_ops_-5"),
        ("📋 Log chat", "chatsetup_log_-5"),
        ("Skip — not one of these", "chatsetup_skip_-5"),
    ]


async def _pending_harbor(session_factory) -> None:
    async with session_factory() as session:
        session.add(
            ChatRole(
                chat_id=CHANNEL_CHAT_ID,
                role=ROLE_PENDING,
                title="Harbor",
                chat_type="supergroup",
                assigned_by=ADDER_ID,
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_protect_tap_answers_once_with_the_invite_link(session_factory) -> None:
    await _pending_harbor(session_factory)
    update = _callback_update(f"chatsetup_channel_{CHANNEL_CHAT_ID}")
    context = _context()

    await on_chat_setup_callback(update, context)

    context.bot.create_chat_invite_link.assert_awaited_once_with(
        chat_id=CHANNEL_CHAT_ID, name="Singulr verified", creates_join_request=True
    )
    [text] = _replies(update)
    assert "Admin guide" in text and "/held" in text and "Keep my bans private" in text
    parts = [
        '"Harbor" is now protected.',
        INVITE_LINK,
        "Share this link. Everyone who uses it is checked before they get in.",
        "Anything that needs your decision comes to you here.",
        "Optional, any time:",
        "Alerts group",
        "Log chat",
        "/security changes how careful I am. It is now at Balanced.",
    ]
    positions = [text.index(part) for part in parts]
    assert positions == sorted(positions)
    assert "Still needed" not in text and "Setup complete" not in text
    assert len(text) < 4096
    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_protect_tap_without_invite_right_names_the_switch(session_factory) -> None:
    await _pending_harbor(session_factory)
    update = _callback_update(f"chatsetup_channel_{CHANNEL_CHAT_ID}")
    context = _context()
    context.bot.create_chat_invite_link.side_effect = BadRequest("Not enough rights")
    context.bot.get_me = AsyncMock(return_value=MagicMock(id=999))
    context.bot.get_chat_member = AsyncMock(
        return_value=MagicMock(
            status="administrator", can_invite_users=False, can_restrict_members=True
        )
    )

    await on_chat_setup_callback(update, context)

    [first] = _replies(update)
    assert first.startswith('"Harbor" is registered. One step is left before I can protect it.')
    assert "is now protected" not in first
    assert "I could not make the invite link" in first
    assert "Invite Users via Link" in first
    assert "Share this link" not in first
    assert "Anything that needs your decision comes to you here." in first
    assert first.count("I am missing: Invite Users via Link") == 1


@pytest.mark.asyncio
async def test_protect_tap_on_a_public_chat_still_warns(session_factory) -> None:
    await _pending_harbor(session_factory)
    update = _callback_update(f"chatsetup_channel_{CHANNEL_CHAT_ID}")
    context = _context()
    context.bot.get_chat.return_value = MagicMock(
        type="supergroup", username="harbor", join_by_request=None
    )

    await on_chat_setup_callback(update, context)

    first, warning = _replies(update)
    assert INVITE_LINK in first
    assert "@harbor" in warning


@pytest.mark.asyncio
async def test_protect_tap_in_the_group_does_not_post_the_link_there(session_factory) -> None:
    await _pending_harbor(session_factory)
    update = _callback_update(f"chatsetup_channel_{CHANNEL_CHAT_ID}")
    update.callback_query.message.chat.type = "supergroup"
    context = _context()

    await on_chat_setup_callback(update, context)

    context.bot.create_chat_invite_link.assert_not_awaited()
    [text] = _replies(update)
    assert '"Harbor" is now protected.' in text
    assert "private chat" in text and "/setup" in text


@pytest.mark.asyncio
async def test_added_to_chat_dms_adder_with_role_buttons(session_factory) -> None:
    """Being added to a chat DMs the adder a role prompt and stores a pending row."""
    update = _member_update()
    context = _context()

    await on_my_chat_member(update, context)

    context.bot.send_message.assert_awaited_once()
    call = context.bot.send_message.await_args
    assert call.kwargs["chat_id"] == ADDER_ID
    assert "singulr public" in call.kwargs["text"]
    buttons = [b for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
    payloads = {b.callback_data for b in buttons}
    assert f"chatsetup_channel_{CHANNEL_CHAT_ID}" in payloads
    assert f"chatsetup_ops_{CHANNEL_CHAT_ID}" in payloads
    assert f"chatsetup_log_{CHANNEL_CHAT_ID}" in payloads

    async with session_factory() as session:
        row = await session.get(ChatRole, CHANNEL_CHAT_ID)
    assert row is not None
    assert row.role == ROLE_PENDING
    assert row.assigned_by == ADDER_ID


@pytest.mark.asyncio
async def test_dm_failure_falls_back_to_group_prompt(session_factory) -> None:
    """When the adder can't be DMed, the prompt is posted in the group itself."""
    update = _member_update(chat_id=-200, chat_type="supergroup", title="singulr admin")
    context = _context()
    context.bot.send_message.side_effect = [Forbidden("no DM"), MagicMock()]

    await on_my_chat_member(update, context)

    assert context.bot.send_message.await_count == 2
    second = context.bot.send_message.await_args_list[1]
    assert second.kwargs["chat_id"] == -200
    assert second.kwargs.get("reply_markup") is not None


@pytest.mark.asyncio
async def test_dm_failure_in_channel_posts_setup_pointer(session_factory) -> None:
    """When the adder can't be DMed and the chat is a channel, post a /setup pointer."""
    update = _member_update()
    context = _context()
    context.bot.send_message.side_effect = [Forbidden("no DM"), MagicMock()]

    await on_my_chat_member(update, context)

    second = context.bot.send_message.await_args_list[1]
    assert second.kwargs["chat_id"] == CHANNEL_CHAT_ID
    assert "/setup" in second.kwargs["text"]


@pytest.mark.asyncio
async def test_readd_to_already_assigned_chat_does_not_prompt(session_factory) -> None:
    """Re-adding the bot to a chat that already has a role stays silent."""
    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=CHANNEL_CHAT_ID, role=ROLE_CHANNEL, assigned_by=ADDER_ID)
        )
        await session.commit()
    update = _member_update()
    context = _context()

    await on_my_chat_member(update, context)

    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_departure_removes_pending_row(session_factory) -> None:
    """When the bot is removed from a chat, pending setup rows are deleted."""
    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=CHANNEL_CHAT_ID, role=ROLE_PENDING, assigned_by=ADDER_ID)
        )
        await session.commit()
    update = _member_update(old_status="administrator", new_status="left")
    context = _context()

    with patch("singulr.bot.chat_setup.SessionLocal", session_factory):
        await on_my_chat_member(update, context)

    async with session_factory() as session:
        assert await session.get(ChatRole, CHANNEL_CHAT_ID) is None


@pytest.mark.asyncio
async def test_bot_departure_removes_channel_and_linked_chats(session_factory) -> None:
    """Leaving a protected channel purges its ops/log attachments from the database."""
    async with session_factory() as session:
        session.add(
            ChatRole(
                chat_id=-10,
                role=ROLE_CHANNEL,
                title="main",
                assigned_by=ADDER_ID,
            )
        )
        session.add(
            ChatRole(
                chat_id=-20,
                role=ROLE_OPS,
                title="ops",
                assigned_by=ADDER_ID,
                attached_channel_id=-10,
            )
        )
        session.add(
            ChatRole(
                chat_id=-30,
                role=ROLE_LOG,
                title="log",
                assigned_by=ADDER_ID,
                attached_channel_id=-10,
            )
        )
        await session.commit()
    update = _member_update(
        chat_id=-10,
        chat_type="supergroup",
        title="main",
        old_status="administrator",
        new_status="left",
    )
    context = _context()

    with patch("singulr.bot.chat_setup.SessionLocal", session_factory):
        await on_my_chat_member(update, context)

    async with session_factory() as session:
        assert await session.get(ChatRole, -10) is None
        assert await session.get(ChatRole, -20) is None
        assert await session.get(ChatRole, -30) is None


@pytest.mark.asyncio
async def test_bot_departure_from_ops_keeps_protected_channel(session_factory) -> None:
    """Removing the bot from an ops group only clears that attachment."""
    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=-10, role=ROLE_CHANNEL, title="main", assigned_by=ADDER_ID)
        )
        session.add(
            ChatRole(
                chat_id=-20,
                role=ROLE_OPS,
                title="ops",
                assigned_by=ADDER_ID,
                attached_channel_id=-10,
            )
        )
        await session.commit()
    update = _member_update(
        chat_id=-20,
        chat_type="supergroup",
        title="ops",
        old_status="administrator",
        new_status="kicked",
    )
    context = _context()

    with patch("singulr.bot.chat_setup.SessionLocal", session_factory):
        await on_my_chat_member(update, context)

    async with session_factory() as session:
        assert await session.get(ChatRole, -10) is not None
        assert await session.get(ChatRole, -20) is None


@pytest.mark.asyncio
async def test_promoting_admin_can_finish_someone_elses_pending_install(session_factory):
    await _pending_harbor(session_factory)
    context = _context()
    promoter = ADDER_ID + 1
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="administrator"))
    update = _member_update(old_status="member", adder_id=promoter, chat_type="supergroup")
    await on_my_chat_member(update, context)
    await on_my_chat_member(update, context)
    context.bot.send_message.assert_awaited_once()
    assert context.bot.send_message.await_args.kwargs["chat_id"] == promoter
    async with session_factory() as session:
        row = await session.get(ChatRole, CHANNEL_CHAT_ID)
        assert row.assigned_by == promoter and row.role == ROLE_PENDING


@pytest.mark.asyncio
async def test_private_role_refusal_distinguishes_bot_from_user(session_factory):
    await _pending_harbor(session_factory)
    context = _context()
    context.bot.get_me = AsyncMock(return_value=MagicMock(id=555))
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="administrator"))
    update = _callback_update(f"chatsetup_ops_{CHANNEL_CHAT_ID}", chat_admin=False)
    await on_chat_setup_callback(update, context)
    [reply] = _replies(update)
    assert "I am an administrator" in reply and "your account" in reply and "/setup" in reply


@pytest.mark.asyncio
async def test_promotion_to_admin_does_not_re_prompt(session_factory) -> None:
    """Member → administrator (e.g. granting admin rights) must not resend setup."""
    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=CHANNEL_CHAT_ID, role=ROLE_PENDING, assigned_by=ADDER_ID)
        )
        await session.commit()
    update = _member_update(old_status="member", new_status="administrator")
    context = _context()

    await on_my_chat_member(update, context)

    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_join_while_pending_does_not_re_prompt(session_factory) -> None:
    """A second join event while setup is still pending stays silent."""
    update = _member_update()
    context = _context()

    await on_my_chat_member(update, context)
    await on_my_chat_member(update, context)

    context.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_group_gets_ops_and_log_when_both_missing(session_factory) -> None:
    """After a protected channel exists, new groups can be ops or log."""
    async with session_factory() as session:
        session.add(
            ChatRole(
                chat_id=CHANNEL_CHAT_ID,
                role=ROLE_CHANNEL,
                title="Singulr-test-main",
                assigned_by=ADDER_ID,
            )
        )
        await session.commit()
    update = _member_update(chat_id=-200, chat_type="supergroup", title="Singulr-test-admin")
    context = _context()

    await on_my_chat_member(update, context)

    text = context.bot.send_message.await_args.kwargs["text"]
    assert "What role should" in text
    assert "Singulr-test-main" in text
    assert "alerts group" in text.lower()
    assert "log chat" in text.lower()
    buttons = [
        b
        for row in context.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        for b in row
    ]
    payloads = {b.callback_data for b in buttons}
    assert f"chatsetup_ops_{-200}" in payloads
    assert f"chatsetup_log_{-200}" in payloads
    # Seen live: an admin with one protected chat could not protect a second group.
    assert f"chatsetup_channel_{-200}" in payloads
    assert "Protect this chat too" in text


@pytest.mark.asyncio
async def test_group_gets_log_prompt_when_ops_already_set(session_factory) -> None:
    """A group can be assigned as log when admin alerts already exist."""
    async with session_factory() as session:
        session.add(
            ChatRole(
                chat_id=CHANNEL_CHAT_ID,
                role=ROLE_CHANNEL,
                title="Singulr-test-main",
                assigned_by=ADDER_ID,
            )
        )
        session.add(
            ChatRole(
                chat_id=-20,
                role=ROLE_OPS,
                title="admin",
                assigned_by=ADDER_ID,
                attached_channel_id=CHANNEL_CHAT_ID,
            )
        )
        await session.commit()
    update = _member_update(chat_id=-200, chat_type="supergroup", title="singulr-test-logs")
    context = _context()

    await on_my_chat_member(update, context)

    text = context.bot.send_message.await_args.kwargs["text"]
    assert "log chat" in text.lower()
    assert "Singulr-test-main" in text
    buttons = [
        b
        for row in context.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        for b in row
    ]
    payloads = {b.callback_data for b in buttons}
    assert f"chatsetup_log_{-200}" in payloads
    assert f"chatsetup_ops_{-200}" not in payloads


@pytest.mark.asyncio
async def test_reclick_protected_channel_shows_status_not_reregister(session_factory) -> None:
    """Clicking Protected channel again shows status instead of restarting setup."""
    async with session_factory() as session:
        session.add(
            ChatRole(
                chat_id=CHANNEL_CHAT_ID,
                role=ROLE_CHANNEL,
                title="Singulr-test-main",
                assigned_by=ADDER_ID,
            )
        )
        session.add(
            ChatRole(
                chat_id=-20,
                role=ROLE_OPS,
                assigned_by=ADDER_ID,
                attached_channel_id=CHANNEL_CHAT_ID,
            )
        )
        await session.commit()
    update = _callback_update(f"chatsetup_channel_{CHANNEL_CHAT_ID}")
    context = _context()

    await on_chat_setup_callback(update, context)

    text = update.callback_query.message.reply_text.await_args.args[0]
    assert "already your protected chat" in text
    assert "registered as your protected channel" not in text
    assert "Log chat" in text or "Log:" in text


@pytest.mark.asyncio
async def test_role_callback_assigns_role_and_updates_settings(session_factory) -> None:
    """Adder clicking a role button persists the role and updates live settings."""
    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=CHANNEL_CHAT_ID, role=ROLE_PENDING, assigned_by=ADDER_ID)
        )
        await session.commit()
    update = _callback_update(f"chatsetup_channel_{CHANNEL_CHAT_ID}")
    context = _context()

    await on_chat_setup_callback(update, context)

    async with session_factory() as session:
        row = await session.get(ChatRole, CHANNEL_CHAT_ID)
    assert row.role == ROLE_CHANNEL
    # The primary chat comes from configuration only; registering a chat never sets it.
    assert get_settings().channel_id == 0
    update.callback_query.message.reply_text.assert_awaited()


@pytest.mark.asyncio
async def test_role_callback_rejects_stranger(session_factory) -> None:
    """A clicker who is neither the adder nor a chat admin cannot assign roles."""
    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=CHANNEL_CHAT_ID, role=ROLE_PENDING, assigned_by=ADDER_ID)
        )
        await session.commit()
    update = _callback_update(
        f"chatsetup_channel_{CHANNEL_CHAT_ID}", clicker_id=999, chat_admin=False
    )
    context = _context()

    await on_chat_setup_callback(update, context)

    async with session_factory() as session:
        row = await session.get(ChatRole, CHANNEL_CHAT_ID)
    assert row.role == ROLE_PENDING
    assert get_settings().channel_id == 0


@pytest.mark.asyncio
async def test_role_callback_allows_chat_admin(session_factory) -> None:
    """A chat administrator who did not add the bot may still assign roles."""
    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=CHANNEL_CHAT_ID, role=ROLE_PENDING, assigned_by=ADDER_ID)
        )
        await session.commit()
    update = _callback_update(
        f"chatsetup_channel_{CHANNEL_CHAT_ID}", clicker_id=999, chat_admin=True
    )
    context = _context()

    await on_chat_setup_callback(update, context)

    async with session_factory() as session:
        row = await session.get(ChatRole, CHANNEL_CHAT_ID)
    assert row.role == ROLE_CHANNEL


@pytest.mark.asyncio
async def test_two_owners_can_each_register_a_channel(session_factory) -> None:
    """A second owner registering their own channel does not displace the first."""
    async with session_factory() as session:
        session.add(ChatRole(chat_id=-1, role=ROLE_CHANNEL, assigned_by=ADDER_ID))
        session.add(ChatRole(chat_id=CHANNEL_CHAT_ID, role=ROLE_PENDING, assigned_by=999))
        await session.commit()
    update = _callback_update(
        f"chatsetup_channel_{CHANNEL_CHAT_ID}", clicker_id=999, chat_admin=True
    )
    context = _context()

    await on_chat_setup_callback(update, context)

    async with session_factory() as session:
        rows = (await session.scalars(select(ChatRole).where(ChatRole.role == ROLE_CHANNEL))).all()
    assert sorted(r.chat_id for r in rows) == sorted([-1, CHANNEL_CHAT_ID])


@pytest.mark.asyncio
async def test_ops_assignment_auto_attaches_to_single_owned_channel(session_factory) -> None:
    """With one owned channel, an ops group attaches to it automatically."""
    async with session_factory() as session:
        session.add(ChatRole(chat_id=-10, role=ROLE_CHANNEL, title="my channel", assigned_by=ADDER_ID))
        session.add(ChatRole(chat_id=-20, role=ROLE_PENDING, assigned_by=ADDER_ID))
        await session.commit()
    update = _callback_update("chatsetup_ops_-20")
    context = _context()

    await on_chat_setup_callback(update, context)

    async with session_factory() as session:
        row = await session.get(ChatRole, -20)
    assert row.role == ROLE_OPS
    assert row.attached_channel_id == -10


@pytest.mark.asyncio
async def test_ops_assignment_without_channel_asks_to_register_first(session_factory) -> None:
    """An ops group cannot be assigned before any protected channel exists."""
    async with session_factory() as session:
        session.add(ChatRole(chat_id=-20, role=ROLE_PENDING, assigned_by=ADDER_ID))
        await session.commit()
    update = _callback_update("chatsetup_ops_-20")
    context = _context()

    await on_chat_setup_callback(update, context)

    text = update.callback_query.message.reply_text.await_args.args[0]
    assert "protected chat first" in text
    async with session_factory() as session:
        row = await session.get(ChatRole, -20)
    assert row.role == ROLE_PENDING


@pytest.mark.asyncio
async def test_ops_assignment_with_multiple_channels_prompts_pick(session_factory) -> None:
    """With several owned channels, the owner is asked which one the group serves."""
    async with session_factory() as session:
        session.add(ChatRole(chat_id=-10, role=ROLE_CHANNEL, title="chan A", assigned_by=ADDER_ID))
        session.add(ChatRole(chat_id=-11, role=ROLE_CHANNEL, title="chan B", assigned_by=ADDER_ID))
        session.add(ChatRole(chat_id=-20, role=ROLE_PENDING, assigned_by=ADDER_ID))
        await session.commit()
    update = _callback_update("chatsetup_ops_-20")
    context = _context()

    await on_chat_setup_callback(update, context)

    call = update.callback_query.message.reply_text.await_args
    buttons = [b for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
    payloads = {b.callback_data for b in buttons}
    assert payloads == {"chatattach_ops_-20_-10", "chatattach_ops_-20_-11"}

    attach_update = _callback_update("chatattach_ops_-20_-11")
    await on_chat_attach_callback(attach_update, context)

    async with session_factory() as session:
        row = await session.get(ChatRole, -20)
    assert row.role == ROLE_OPS
    assert row.attached_channel_id == -11


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ("chatsetup_ops_-30", "Alerts for my channel now go to Staff."),
        ("chatsetup_log_-30", "Staff is now the log chat for my channel."),
    ],
)
async def test_attaching_a_chat_confirms_in_one_sentence(session_factory, data, expected) -> None:
    async with session_factory() as session:
        session.add(ChatRole(chat_id=-10, role=ROLE_CHANNEL, title="my channel", assigned_by=ADDER_ID))
        session.add(
            ChatRole(chat_id=-30, role=ROLE_PENDING, title="Staff", assigned_by=ADDER_ID)
        )
        await session.commit()
    update = _callback_update(data)
    context = _context()

    await on_chat_setup_callback(update, context)

    assert _replies(update) == [expected]
    context.bot.create_chat_invite_link.assert_not_awaited()


@pytest.mark.asyncio
async def test_last_attachment_starts_no_wizard_and_sends_no_link(session_factory) -> None:
    async with session_factory() as session:
        session.add(ChatRole(chat_id=-10, role=ROLE_CHANNEL, title="my channel", assigned_by=ADDER_ID))
        session.add(
            ChatRole(chat_id=-20, role=ROLE_OPS, assigned_by=ADDER_ID, attached_channel_id=-10)
        )
        session.add(
            ChatRole(chat_id=-30, role=ROLE_PENDING, title="Audit", assigned_by=ADDER_ID)
        )
        await session.commit()
    update = _callback_update("chatsetup_log_-30")
    context = _context()

    await on_chat_setup_callback(update, context)

    assert _replies(update) == ["Audit is now the log chat for my channel."]
    context.bot.create_chat_invite_link.assert_not_awaited()
    assert not get_settings().log_channel_id  # no primary chat, so no global fallback


@pytest.mark.asyncio
async def test_skip_callback_removes_pending_row(session_factory) -> None:
    """Skip deletes the pending row so the chat is ignored."""
    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=CHANNEL_CHAT_ID, role=ROLE_PENDING, assigned_by=ADDER_ID)
        )
        await session.commit()
    update = _callback_update(f"chatsetup_skip_{CHANNEL_CHAT_ID}")
    context = _context()

    await on_chat_setup_callback(update, context)

    async with session_factory() as session:
        row = await session.get(ChatRole, CHANNEL_CHAT_ID)
    assert row is None


@pytest.mark.asyncio
async def test_ops_alerts_route_to_tenant_attachment(
    session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attached ops group first; the env fallback serves the primary channel."""
    from singulr.services.telegram_actions import resolve_admin_ops_chat_id

    monkeypatch.setenv("CHANNEL_ID", "-99")
    monkeypatch.setenv("ADMIN_OPS_CHAT_ID", "-900")
    get_settings.cache_clear()
    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=-20, role=ROLE_OPS, assigned_by=ADDER_ID, attached_channel_id=-10)
        )
        await session.commit()

    with patch("singulr.db.SessionLocal", session_factory):
        assert await resolve_admin_ops_chat_id(-10) == -20
        assert await resolve_admin_ops_chat_id(-99) == -900


@pytest.mark.asyncio
async def test_log_routes_to_tenant_log_channel(
    session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attached log chat first; the env fallback serves the primary channel."""
    from singulr.services.telegram_actions import log_to_channel

    monkeypatch.setenv("CHANNEL_ID", "-99")
    monkeypatch.setenv("LOG_CHANNEL_ID", "-901")
    get_settings.cache_clear()
    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=-30, role=ROLE_LOG, assigned_by=ADDER_ID, attached_channel_id=-10)
        )
        await session.commit()
    await drain_alerts()
    app = MagicMock()
    app.bot.send_message = AsyncMock()

    with patch("singulr.db.SessionLocal", session_factory):
        await log_to_channel(app, "APPROVED", "verified", channel_id=-10)
        await drain_alerts()
        assert app.bot.send_message.await_args.kwargs["chat_id"] == -30
        await log_to_channel(app, "APPROVED", "verified", channel_id=-99)
        await drain_alerts()
        assert app.bot.send_message.await_args.kwargs["chat_id"] == -901


@pytest.mark.asyncio
async def test_ops_alerts_not_leaked_to_other_tenant(
    session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A secondary tenant with no ops group of its own gets no cross-tenant fallback."""
    from singulr.services.telegram_actions import resolve_admin_ops_chat_id

    monkeypatch.setenv("CHANNEL_ID", "-10")
    monkeypatch.setenv("ADMIN_OPS_CHAT_ID", "-900")
    get_settings.cache_clear()
    async with session_factory() as session:
        session.add(ChatRole(chat_id=-10, role=ROLE_CHANNEL, assigned_by=ADDER_ID))
        session.add(ChatRole(chat_id=-11, role=ROLE_CHANNEL, assigned_by=999))
        session.add(
            ChatRole(chat_id=-20, role=ROLE_OPS, assigned_by=ADDER_ID, attached_channel_id=-10)
        )
        await session.commit()

    with patch("singulr.db.SessionLocal", session_factory):
        # Primary/env channel resolves to its own attached ops group.
        assert await resolve_admin_ops_chat_id(-10) == -20
        # Second owner's channel must NOT inherit the primary's -900 ops group.
        assert await resolve_admin_ops_chat_id(-11) is None


@pytest.mark.asyncio
async def test_log_not_leaked_to_other_tenant(
    session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Log events for a secondary tenant without its own log chat are dropped, not leaked."""
    from singulr.services.telegram_actions import log_to_channel

    monkeypatch.setenv("CHANNEL_ID", "-10")
    monkeypatch.setenv("LOG_CHANNEL_ID", "-901")
    get_settings.cache_clear()
    async with session_factory() as session:
        session.add(ChatRole(chat_id=-10, role=ROLE_CHANNEL, assigned_by=ADDER_ID))
        session.add(ChatRole(chat_id=-11, role=ROLE_CHANNEL, assigned_by=999))
        session.add(
            ChatRole(chat_id=-30, role=ROLE_LOG, assigned_by=ADDER_ID, attached_channel_id=-10)
        )
        await session.commit()
    app = MagicMock()
    app.bot.send_message = AsyncMock()

    with patch("singulr.db.SessionLocal", session_factory):
        await log_to_channel(app, "APPROVED", "verified", channel_id=-11)

    app.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_startup_loader_fills_unset_settings_only(
    session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DB roles fill empty settings at startup; env-set values win."""
    monkeypatch.setenv("CHANNEL_ID", "-555")
    get_settings.cache_clear()
    async with session_factory() as session:
        session.add(ChatRole(chat_id=-10, role=ROLE_CHANNEL, assigned_by=ADDER_ID))
        session.add(ChatRole(chat_id=-20, role=ROLE_OPS, assigned_by=ADDER_ID))
        session.add(ChatRole(chat_id=-30, role=ROLE_LOG, assigned_by=ADDER_ID))
        await session.commit()

    await load_chat_roles_into_settings()

    settings = get_settings()
    assert settings.channel_id == -555
    assert settings.admin_ops_chat_id == -20
    assert settings.log_channel_id == -30


def test_message_mentions_bot_detects_username_entity() -> None:
    """@username in entities counts as a bot mention."""
    from datetime import datetime, timezone

    from telegram import Chat, Message, MessageEntity

    from singulr.bot.chat_setup import message_mentions_bot

    message = Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=-100, type="channel"),
        text="@singulr_bot setup please",
        entities=[MessageEntity(type="mention", offset=0, length=12)],
    )
    assert message_mentions_bot(message, bot_id=99, bot_username="singulr_bot")


@pytest.mark.asyncio
async def test_setup_mention_dms_admin_for_that_chat(session_factory) -> None:
    """@mention in a channel DMs the admin setup buttons for that chat only."""

    from telegram import Chat, MessageEntity, User

    from singulr.bot.chat_setup import on_setup_mention

    message = MagicMock()
    message.text = "@singulr_bot help me set up"
    message.caption = None
    message.entities = [MessageEntity(type="mention", offset=0, length=12)]
    message.caption_entities = None
    message.reply_text = AsyncMock()
    message.from_user = User(id=ADDER_ID, is_bot=False, first_name="Admin")
    message.chat = Chat(id=CHANNEL_CHAT_ID, type="channel", title="singulr public")
    update = MagicMock()
    update.effective_message = message
    update.effective_user = message.from_user
    update.effective_chat = message.chat

    context = _context()
    context.bot.get_me = AsyncMock(
        return_value=MagicMock(id=8864627873, username="singulr_bot")
    )
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="creator"))

    with patch("singulr.bot.chat_setup.SessionLocal", session_factory):
        await on_setup_mention(update, context)

    context.bot.send_message.assert_awaited_once()
    assert context.bot.send_message.await_args.kwargs["chat_id"] == ADDER_ID
    dm_text = context.bot.send_message.await_args.kwargs["text"]
    assert "singulr public" in dm_text
    assert "/setup" in dm_text
    assert "/security" in dm_text
    assert "Setup help" in dm_text
    message.reply_text.assert_awaited_once()
    reply = message.reply_text.await_args.args[0]
    assert "DM" in reply
    assert "/setup" not in reply
    assert "/security" not in reply


@pytest.mark.asyncio
async def test_setup_mention_ignored_without_bot_tag(session_factory) -> None:
    """Plain channel posts without @mention do not trigger setup DMs."""
    from datetime import datetime, timezone

    from telegram import Chat, Message, User

    from singulr.bot.chat_setup import on_setup_mention

    message = Message(
        message_id=4,
        date=datetime.now(timezone.utc),
        chat=Chat(id=CHANNEL_CHAT_ID, type="channel", title="singulr public"),
        from_user=User(id=ADDER_ID, is_bot=False, first_name="Admin"),
        text="hello everyone",
    )
    update = MagicMock()
    update.effective_message = message
    update.effective_user = message.from_user
    update.effective_chat = message.chat

    context = _context()
    context.bot.get_me = AsyncMock(
        return_value=MagicMock(id=8864627873, username="singulr_bot")
    )

    with patch("singulr.bot.chat_setup.SessionLocal", session_factory):
        await on_setup_mention(update, context)

    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_setup_status_empty_explains_rediscovery() -> None:
    """Empty /setup explains Telegram cannot list chats after a DB reset."""
    from singulr.bot.chat_setup import format_setup_status

    text, keyboard = await format_setup_status([])
    assert "No chats configured yet" in text
    assert "@mention" in text
    assert "cannot list chats" in text
    assert keyboard is None


@pytest.mark.asyncio
async def test_setup_status_shows_remove_buttons_and_duplicate_ids(session_factory) -> None:
    """Setup status disambiguates duplicate titles and offers remove buttons."""
    from singulr.bot.chat_setup import ROLE_OPS, format_setup_status

    rows = [
        ChatRole(chat_id=-1, role=ROLE_CHANNEL, title="Singulr-test-main", assigned_by=ADDER_ID),
        ChatRole(chat_id=-2, role=ROLE_CHANNEL, title="Singulr-test-main", assigned_by=ADDER_ID),
        ChatRole(
            chat_id=-20,
            role=ROLE_OPS,
            title="admin",
            attached_channel_id=-1,
            assigned_by=ADDER_ID,
        ),
    ]
    with patch("singulr.bot.chat_setup.SessionLocal", session_factory):
        text, keyboard = await format_setup_status(rows)
    assert "id -1" in text
    assert "id -2" in text
    assert "Duplicate names" in text
    assert keyboard is not None
    payloads = {button.callback_data for row in keyboard.inline_keyboard for button in row}
    assert "setup_rm_-1" in payloads
    assert "setup_rm_-2" in payloads


@pytest.mark.asyncio
async def test_setup_status_shows_policy_controls_when_fully_configured(
    session_factory,
) -> None:
    """Fully configured installs show policy summary and manage buttons."""
    from datetime import datetime, timezone

    from singulr.bot.chat_setup import ROLE_LOG, ROLE_OPS, format_setup_status

    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=-10, role=ROLE_CHANNEL, title="main", assigned_by=ADDER_ID)
        )
        session.add(
            ChatRole(
                chat_id=-20,
                role=ROLE_OPS,
                title="ops",
                attached_channel_id=-10,
                assigned_by=ADDER_ID,
            )
        )
        session.add(
            ChatRole(
                chat_id=-30,
                role=ROLE_LOG,
                title="log",
                attached_channel_id=-10,
                assigned_by=ADDER_ID,
            )
        )
        session.add(
            ChannelSecuritySettings(
                channel_id=-10,
                security_preset="balanced",
                wizard_completed_at=datetime.now(timezone.utc),
                wizard_version=4,
            )
        )
        await session.commit()

    with patch("singulr.bot.chat_setup.SessionLocal", session_factory):
        text, keyboard = await format_setup_status(
            [
                ChatRole(chat_id=-10, role=ROLE_CHANNEL, title="main", assigned_by=ADDER_ID),
                ChatRole(
                    chat_id=-20,
                    role=ROLE_OPS,
                    title="ops",
                    attached_channel_id=-10,
                    assigned_by=ADDER_ID,
                ),
                ChatRole(
                    chat_id=-30,
                    role=ROLE_LOG,
                    title="log",
                    attached_channel_id=-10,
                    assigned_by=ADDER_ID,
                ),
            ]
        )

    assert "Current setup:" in text
    assert "Alerts: ops" in text and "Log chat: log" in text
    assert "Level: Balanced" in text
    assert keyboard is not None
    payloads = {button.callback_data for row in keyboard.inline_keyboard for button in row}
    assert "setup_pv_-10" in payloads
    assert "setup_ed_1_-10" in payloads
    assert "setup_rm_-10" in payloads


@pytest.mark.asyncio
async def test_setup_rows_for_user_only_shows_currently_administered_channels(
    session_factory,
) -> None:
    """/setup hides channels the user left, even if they registered or legacy orphans."""
    from singulr.bot.chat_setup import setup_rows_for_user

    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=-1, role=ROLE_CHANNEL, title="mine", assigned_by=ADDER_ID)
        )
        session.add(
            ChatRole(chat_id=-2, role=ROLE_CHANNEL, title="theirs", assigned_by=999)
        )
        session.add(
            ChatRole(chat_id=-3, role=ROLE_CHANNEL, title="legacy", assigned_by=0)
        )
        await session.commit()

    async def fake_get_chat_member(chat_id: int, user_id: int) -> MagicMock:
        if user_id == ADDER_ID:
            status = "administrator" if chat_id == -1 else "left"
        else:
            status = "administrator"
        return MagicMock(status=status)

    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=MagicMock(id=999))
    bot.get_chat_member = AsyncMock(side_effect=fake_get_chat_member)
    bot.get_chat_administrators = AsyncMock(return_value=[])

    with patch("singulr.bot.chat_setup.SessionLocal", session_factory):
        rows, purged = await setup_rows_for_user(bot, ADDER_ID)

    channel_ids = {row.chat_id for row in rows if row.role == ROLE_CHANNEL}
    assert channel_ids == {-1}
    assert purged == []


@pytest.mark.asyncio
async def test_reconcile_stale_installs_purges_when_bot_left(session_factory) -> None:
    """Setup reconciliation drops DB rows when the bot was removed while offline."""
    from singulr.bot.chat_setup import reconcile_stale_installs

    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=-10, role=ROLE_CHANNEL, title="main", assigned_by=ADDER_ID)
        )
        session.add(
            ChatRole(
                chat_id=-20,
                role=ROLE_OPS,
                title="ops",
                assigned_by=ADDER_ID,
                attached_channel_id=-10,
            )
        )
        await session.commit()

    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=MagicMock(id=999))

    async def fake_get_chat_member(chat_id: int, user_id: int) -> MagicMock:
        return MagicMock(status="left")

    bot.get_chat_member = AsyncMock(side_effect=fake_get_chat_member)

    with patch("singulr.bot.chat_setup.SessionLocal", session_factory):
        purged = await reconcile_stale_installs(bot, ADDER_ID)

    assert purged == ["main"]
    async with session_factory() as session:
        assert await session.get(ChatRole, -10) is None
        assert await session.get(ChatRole, -20) is None


@pytest.mark.asyncio
async def test_remove_requires_current_admin(session_factory) -> None:
    """Users who left a channel cannot remove its install."""
    from singulr.bot.chat_setup import user_can_remove_channel_install
    from singulr.bot.tenant_reset import clear_single_tenant

    channel = ChatRole(
        chat_id=CHANNEL_CHAT_ID,
        role=ROLE_CHANNEL,
        title="singulr public",
        assigned_by=ADDER_ID,
    )
    bot = MagicMock()
    bot.get_chat_member = AsyncMock(return_value=MagicMock(status="left"))
    bot.get_chat_administrators = AsyncMock(return_value=[])

    allowed, denial = await user_can_remove_channel_install(bot, ADDER_ID, channel)
    assert allowed is False
    assert denial is not None

    async with session_factory() as session:
        session.add(channel)
        await session.commit()

    with patch("singulr.bot.tenant_reset.SessionLocal", session_factory):
        removed, _left, _manual, error = await clear_single_tenant(
            bot, ADDER_ID, CHANNEL_CHAT_ID
        )

    assert removed is None
    assert error is not None
    async with session_factory() as session:
        assert await session.get(ChatRole, CHANNEL_CHAT_ID) is not None
