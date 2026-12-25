"""Tests for /reset tenant teardown flow."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from telegram import Chat, User
from telegram.constants import ChatType

from singulr.bot.tenant_reset import (
    clear_user_tenants,
    on_reset_callback,
    reset_command,
)
from singulr.db import Base
from singulr.models import ChannelSecuritySettings, ChatRole
from singulr.bot.chat_setup import ROLE_CHANNEL, ROLE_OPS
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

USER_ID = 7944340169
CHANNEL_A = -1003753514391
OPS_CHAT = -5567418641


@pytest_asyncio.fixture
async def session_factory():
    """In-memory DB for reset tests."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    with patch("singulr.bot.tenant_reset.SessionLocal", factory):
        yield factory
    await engine.dispose()


@pytest.fixture
def private_update() -> MagicMock:
    """Private-chat update with message."""
    update = MagicMock()
    update.effective_user = User(id=USER_ID, is_bot=False, first_name="Admin")
    update.effective_chat = Chat(id=USER_ID, type=ChatType.PRIVATE)
    update.message = MagicMock()
    update.message.reply_text = AsyncMock()
    return update


@pytest.mark.asyncio
async def test_reset_shows_warning_when_user_owns_channels(
    session_factory, private_update: MagicMock
) -> None:
    """Reset lists owned channels and asks for confirmation."""
    async with session_factory() as session:
        session.add(
            ChatRole(
                chat_id=CHANNEL_A,
                role=ROLE_CHANNEL,
                title="singulr public",
                assigned_by=USER_ID,
            )
        )
        await session.commit()

    context = MagicMock()
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="creator"))

    await reset_command(private_update, context)

    private_update.message.reply_text.assert_awaited_once()
    text = private_update.message.reply_text.await_args.args[0]
    assert "Are you sure" in text
    assert "singulr public" in text
    assert private_update.message.reply_text.await_args.kwargs.get("reply_markup") is not None


@pytest.mark.asyncio
async def test_reset_cancel_leaves_database_unchanged(
    session_factory,
) -> None:
    """Cancel callback does not delete tenant rows."""
    async with session_factory() as session:
        session.add(
            ChatRole(
                chat_id=CHANNEL_A,
                role=ROLE_CHANNEL,
                title="singulr public",
                assigned_by=USER_ID,
            )
        )
        session.add(ChannelSecuritySettings(channel_id=CHANNEL_A))
        await session.commit()

    query = MagicMock()
    query.data = "reset_cancel"
    query.answer = AsyncMock()
    query.from_user = User(id=USER_ID, is_bot=False, first_name="Admin")
    query.message = MagicMock()
    query.message.chat = Chat(id=USER_ID, type=ChatType.PRIVATE)
    query.edit_message_text = AsyncMock()
    update = MagicMock()
    update.callback_query = query
    context = MagicMock()

    await on_reset_callback(update, context)

    async with session_factory() as session:
        assert await session.get(ChatRole, CHANNEL_A) is not None
        assert await session.get(ChannelSecuritySettings, CHANNEL_A) is not None
    query.edit_message_text.assert_awaited_once()
    assert "cancelled" in query.edit_message_text.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_reset_confirm_deletes_tenant_rows_and_leaves_chats(
    session_factory,
) -> None:
    """Confirm removes chat roles, security settings, and calls leave_chat."""
    async with session_factory() as session:
        session.add(
            ChatRole(
                chat_id=CHANNEL_A,
                role=ROLE_CHANNEL,
                title="singulr public",
                assigned_by=USER_ID,
            )
        )
        session.add(
            ChatRole(
                chat_id=OPS_CHAT,
                role=ROLE_OPS,
                title="admin group",
                assigned_by=USER_ID,
                attached_channel_id=CHANNEL_A,
            )
        )
        session.add(ChannelSecuritySettings(channel_id=CHANNEL_A))
        await session.commit()

    bot = MagicMock()
    bot.get_chat_member = AsyncMock(return_value=MagicMock(status="creator"))
    bot.leave_chat = AsyncMock()

    channels, left, manual, failed = await clear_user_tenants(bot, USER_ID)

    assert len(channels) == 1
    assert failed == []
    assert bot.leave_chat.await_count == 2
    async with session_factory() as session:
        assert await session.get(ChatRole, CHANNEL_A) is None
        assert await session.get(ChatRole, OPS_CHAT) is None
        assert await session.get(ChannelSecuritySettings, CHANNEL_A) is None


@pytest.mark.asyncio
async def test_clear_single_tenant_removes_channel_and_attachments(session_factory) -> None:
    """Removing one install deletes its ops row but not another channel."""
    from singulr.bot.tenant_reset import clear_single_tenant

    async with session_factory() as session:
        session.add(
            ChatRole(chat_id=CHANNEL_A, role=ROLE_CHANNEL, title="main", assigned_by=USER_ID)
        )
        session.add(
            ChatRole(
                chat_id=OPS_CHAT,
                role=ROLE_OPS,
                title="ops",
                attached_channel_id=CHANNEL_A,
                assigned_by=USER_ID,
            )
        )
        session.add(
            ChatRole(chat_id=-99, role=ROLE_CHANNEL, title="other", assigned_by=USER_ID)
        )
        await session.commit()

    bot = MagicMock()
    bot.get_chat_member = AsyncMock(return_value=MagicMock(status="administrator"))
    bot.get_chat_administrators = AsyncMock(return_value=[])
    bot.leave_chat = AsyncMock()
    channel, _left, _manual, error = await clear_single_tenant(bot, USER_ID, CHANNEL_A)

    assert error is None
    assert channel is not None
    async with session_factory() as session:
        assert await session.get(ChatRole, CHANNEL_A) is None
        assert await session.get(ChatRole, OPS_CHAT) is None
        assert await session.get(ChatRole, -99) is not None
