"""Round 4, cluster watchid: rename notices from linked groups and names in watcher alerts."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from singulr.bot import handlers
from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.models import Ban, ChatRole, MessageLog, Profile, StylometryProfile
from singulr.services.outbound import sender
from singulr.services.stylometry import extract_features, merge_feature_vectors

CHANNEL_A = -1001000000001
CHANNEL_B = -1001000000003
GROUP_B = -1001000000004
LOG_B = -1001000000009
MEMBER = 5000
BANNED = 9001
TEXTS = ["lol yeah", "nah idk", "whatever man", "yeah sure lol", "lol nah", "idk yeah"]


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


def _vector() -> dict[str, float]:
    return merge_feature_vectors([extract_features(text) for text in TEXTS])


async def _seed_watcher(*ban_chats: int) -> None:
    """One banned writer, one member of B writing alike, and others who write less alike."""
    async with SessionLocal() as session:
        session.add(ChatRole(chat_id=CHANNEL_A, role="channel", title="A", assigned_by=1))
        session.add(ChatRole(chat_id=CHANNEL_B, role="channel", title="B", assigned_by=2))
        for n, chat in enumerate(ban_chats):
            session.add(
                Ban(
                    telegram_user_id=BANNED,
                    fingerprint_hash="0x" + f"{n:02x}" * 32,
                    reason="admin_ban",
                    channel_id=chat,
                    shared=True,
                    username_snapshot="alice_real_name",
                    display_name_snapshot="Alice Example",
                )
            )
        for user_id in (BANNED, MEMBER):
            session.add(
                StylometryProfile(
                    telegram_user_id=user_id, feature_vector=_vector(), message_count=6
                )
            )
        for n in range(25):
            session.add(
                StylometryProfile(
                    telegram_user_id=20_000 + n,
                    feature_vector=merge_feature_vectors(
                        [extract_features("word " * (60 + n))]
                    ),
                    message_count=6,
                )
            )
        for user_id in [MEMBER, *range(20_000, 20_025)]:
            session.add(
                MessageLog(
                    telegram_user_id=user_id, channel_id=CHANNEL_B, message_features={"x": 1}
                )
            )
        await session.commit()


async def _alert_reasons(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str]]:
    sent = AsyncMock()
    monkeypatch.setattr(handlers, "log_to_ops_channel", sent)
    await handlers.run_watcher_job(_context({}))
    return [(c.kwargs["channel_id"], c.kwargs["reason"]) for c in sent.await_args_list]


async def test_a_watcher_alert_does_not_name_a_person_banned_elsewhere(
    app_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_settings.cache_clear()
    await _seed_watcher(CHANNEL_A)

    ((chat, reason),) = await _alert_reasons(monkeypatch)

    assert chat == CHANNEL_B
    assert "alice_real_name" not in reason
    assert "Alice Example" not in reason


@pytest.mark.parametrize(
    "ban_chats", [(CHANNEL_B,), (0,), (CHANNEL_A, CHANNEL_B)], ids=["own", "operator", "both"]
)
async def test_a_watcher_alert_names_the_account_this_community_banned(
    app_db, monkeypatch: pytest.MonkeyPatch, ban_chats: tuple[int, ...]
) -> None:
    get_settings.cache_clear()
    await _seed_watcher(*ban_chats)

    ((chat, reason),) = await _alert_reasons(monkeypatch)

    assert chat == CHANNEL_B
    assert "@alice_real_name / Alice Example" in reason
