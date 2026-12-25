"""Round 4, cluster watchid: rename notices from linked groups."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from singulr.bot import handlers
from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.models import ChatRole, Profile
from singulr.services.outbound import sender

CHANNEL_B = -1001000000003
GROUP_B = -1001000000004
LOG_B = -1001000000009
MEMBER = 5000


def _context(linked: dict[int, int]) -> MagicMock:
    context = MagicMock()
    context.application.bot_data = {}
    context.application.bot.send_message = AsyncMock()

    async def get_chat(chat_id):
        return MagicMock(linked_chat_id=linked.get(chat_id))

    context.bot.get_chat = get_chat
    return context


def _update(chat_id: int) -> MagicMock:
    update = MagicMock()
    update.effective_chat.id = chat_id
    update.effective_user.id = MEMBER
    update.effective_user.username = "new_name"
    update.effective_user.first_name = "Singulr"
    update.effective_user.last_name = "Support"
    update.effective_message.text = "This message is long enough to build a style profile."
    update.effective_message.message_id = 1
    return update


async def test_a_rename_seen_in_the_linked_group_reaches_the_channels_log_chat(
    app_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_settings.cache_clear()
    async with SessionLocal() as session:
        session.add(ChatRole(chat_id=CHANNEL_B, role="channel", title="B", assigned_by=1))
        session.add(
            ChatRole(
                chat_id=LOG_B,
                role="log",
                title="B log",
                assigned_by=1,
                attached_channel_id=CHANNEL_B,
            )
        )
        session.add(
            Profile(
                telegram_user_id=MEMBER,
                channel_id=CHANNEL_B,
                fingerprint_hash="0x" + "ab" * 32,
                keystroke_profile={},
                device_type="mobile",
                username_snapshot="old_name",
                display_name_snapshot="Old Name",
            )
        )
        await session.commit()
    context = _context({CHANNEL_B: GROUP_B})

    await handlers.on_channel_message(_update(GROUP_B), context)
    await handlers.on_channel_message(_update(GROUP_B), context)

    await sender.drain()

    calls = context.application.bot.send_message.await_args_list
    assert [c.kwargs["chat_id"] for c in calls] == [LOG_B]
    assert "@old_name" in calls[0].kwargs["text"]
