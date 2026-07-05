"""Tests for the invite-to-setup onboarding flow (chat role assignment)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from telegram.error import Forbidden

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
from singulr.models import ChatRole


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


def _context() -> MagicMock:
    context = MagicMock()
    context.bot.send_message = AsyncMock()
    return context


def _callback_update(data: str, *, clicker_id: int = ADDER_ID, chat_admin: bool = False) -> MagicMock:
    """Build a mocked callback query update for chatsetup buttons."""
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
    return update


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
    assert get_settings().channel_id == CHANNEL_CHAT_ID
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
    update = _callback_update(f"chatsetup_channel_{CHANNEL_CHAT_ID}", clicker_id=999)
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
    update = _callback_update("chatsetup_ops_-20", chat_admin=False)
    context = _context()

    await on_chat_setup_callback(update, context)

    text = update.callback_query.message.reply_text.await_args.args[0]
    assert "protected channel first" in text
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
async def test_final_assignment_sends_completion_steps(session_factory) -> None:
    """Attaching the last missing support chat sends the setup-complete next steps."""
    async with session_factory() as session:
        session.add(ChatRole(chat_id=-10, role=ROLE_CHANNEL, title="my channel", assigned_by=ADDER_ID))
        session.add(
            ChatRole(chat_id=-20, role=ROLE_OPS, assigned_by=ADDER_ID, attached_channel_id=-10)
        )
        session.add(ChatRole(chat_id=-30, role=ROLE_PENDING, assigned_by=ADDER_ID))
        await session.commit()
    update = _callback_update("chatsetup_log_-30")
    context = _context()

    await on_chat_setup_callback(update, context)

    text = update.callback_query.message.reply_text.await_args.args[0]
    assert "Setup complete" in text
    assert "/security" in text
    assert get_settings().log_channel_id == -30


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
    """Alerts for a channel go to its attached ops group; others use the env fallback."""
    from singulr.services.telegram_actions import resolve_admin_ops_chat_id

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
    """Log events for a channel go to its attached log chat; others use the env fallback."""
    from singulr.services.telegram_actions import log_to_channel

    monkeypatch.setenv("LOG_CHANNEL_ID", "-901")
    get_settings.cache_clear()
    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=-30, role=ROLE_LOG, assigned_by=ADDER_ID, attached_channel_id=-10)
        )
        await session.commit()
    app = MagicMock()
    app.bot.send_message = AsyncMock()

    with patch("singulr.db.SessionLocal", session_factory):
        await log_to_channel(app, "APPROVED", "verified", channel_id=-10)
        assert app.bot.send_message.await_args.kwargs["chat_id"] == -30
        await log_to_channel(app, "APPROVED", "verified", channel_id=-99)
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
