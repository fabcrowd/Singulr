"""Debug round 2: the watcher's chats, linked groups and edited messages."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy import update as sql_update
from telegram import Chat, Message, Update, User

from singulr.bot import handlers
from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.models import Ban, ChatRole, MessageLog, StylometryProfile
from singulr.services.identity import is_known_in_chat
from singulr.services.retention import purge_old_data
from singulr.services.stylometry import extract_features, merge_feature_vectors
from singulr.services.watcher import find_watcher_matches

CHANNEL_A = -1001000000001
CHANNEL_B = -1001000000002
GROUP_B = -1001000000003
WRITER = 5000
BANNED = 9001

_TEXTS = ["lol yeah", "nah idk", "whatever man", "yeah sure lol", "lol nah", "idk yeah"]


@pytest_asyncio.fixture
async def two_chats(app_db, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_ID", str(CHANNEL_A))
    get_settings.cache_clear()
    async with SessionLocal() as session:
        session.add(ChatRole(chat_id=CHANNEL_B, role="channel"))
        await session.commit()
    yield
    get_settings.cache_clear()


def _context(linked: dict[int, int] | None = None) -> MagicMock:
    """A bot whose get_chat reports each channel's linked group from ``linked``."""
    linked = linked if linked is not None else {}
    context = MagicMock()
    context.application.bot_data = {}
    context.bot.get_chat = AsyncMock(
        side_effect=lambda chat_id: MagicMock(linked_chat_id=linked.get(chat_id))
    )
    return context


def _update(chat_id: int, text: str, *, edited: bool = False) -> Update:
    message = Message(
        message_id=10,
        date=datetime.now(UTC),
        chat=Chat(id=chat_id, type="supergroup"),
        from_user=User(id=WRITER, is_bot=False, first_name="W"),
        text=text,
    )
    key = "edited_message" if edited else "message"
    return Update(update_id=1, **{key: message})


async def _ban_and_pool(ban_channel: int) -> None:
    """An unshared ban of one chat whose author writes like WRITER, and a pool of others."""
    vector = merge_feature_vectors([extract_features(text) for text in _TEXTS])
    async with SessionLocal() as session:
        session.add(
            Ban(
                telegram_user_id=BANNED,
                fingerprint_hash="0x" + "aa" * 32,
                reason="banned",
                channel_id=ban_channel,
                shared=False,
            )
        )
        session.add(StylometryProfile(telegram_user_id=BANNED, feature_vector=vector, message_count=6))
        session.add_all(
            StylometryProfile(
                telegram_user_id=20_000 + n,
                feature_vector=merge_feature_vectors([extract_features("word " * (60 + n))]),
                message_count=6,
            )
            for n in range(25)
        )
        await session.commit()


async def _matches() -> list[tuple[int, int | None]]:
    async with SessionLocal() as session:
        found = await find_watcher_matches(session, chain=MagicMock(reads_required=False))
    return [(m["user_id"], m["channel_id"]) for m in found]


@pytest.mark.parametrize("written_in", [CHANNEL_B, GROUP_B])
@pytest.mark.parametrize(
    ("ban_channel", "expected"),
    [(CHANNEL_A, []), (CHANNEL_B, [(WRITER, CHANNEL_B)])],
)
async def test_a_writer_with_no_profile_is_judged_where_they_wrote(
    two_chats, written_in: int, ban_channel: int, expected: list
) -> None:
    context = _context({CHANNEL_B: GROUP_B})
    for text in _TEXTS:
        await handlers.on_channel_message(_update(written_in, text), context)
    await _ban_and_pool(ban_channel)

    assert await _matches() == expected


async def test_a_group_linked_after_the_first_lookup_is_watched(
    two_chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    linked: dict[int, int] = {}
    context = _context(linked)
    real, later = time.monotonic, [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: real() + later[0])

    await handlers.on_channel_message(_update(GROUP_B, _TEXTS[0]), context)
    linked[CHANNEL_B] = GROUP_B
    later[0] = 600.0
    await handlers.on_channel_message(_update(GROUP_B, _TEXTS[1]), context)

    async with SessionLocal() as session:
        assert await session.scalar(select(func.count()).select_from(MessageLog)) == 1


async def test_an_edited_message_is_not_counted_again(
    two_chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:" + "A" * 35)
    get_settings.cache_clear()
    app = handlers.build_bot_application()
    handler = next(
        h
        for group in app.handlers.values()
        for h in group
        if getattr(h, "callback", None) is handlers.on_channel_message
    )
    context = _context()

    edits = [_update(CHANNEL_B, text, edited=True) for text in _TEXTS[1:]]
    for update in [_update(CHANNEL_B, _TEXTS[0]), *edits]:
        if handler.check_update(update):
            await handler.callback(update, context)

    async with SessionLocal() as session:
        assert (await session.get(StylometryProfile, WRITER)).message_count == 1
        assert await session.scalar(select(func.count()).select_from(MessageLog)) == 1


async def test_a_writer_is_still_judged_where_they_wrote_after_old_messages_are_removed(
    two_chats,
) -> None:
    context = _context()
    for text in _TEXTS:
        await handlers.on_channel_message(_update(CHANNEL_B, text), context)
    async with SessionLocal() as session:
        old = datetime.now(UTC) - timedelta(days=31)
        await session.execute(sql_update(MessageLog).values(timestamp=old))
        await session.commit()
    await _ban_and_pool(CHANNEL_A)

    removed = await purge_old_data()

    assert removed["messages"] == len(_TEXTS) - 1
    assert await _matches() == []


async def test_a_message_stored_under_the_group_id_counts_for_the_channel(
    two_chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with SessionLocal() as session:
        session.add_all(
            MessageLog(telegram_user_id=WRITER, channel_id=GROUP_B, message_features={"a": 1})
            for _ in _TEXTS
        )
        vector = merge_feature_vectors([extract_features(text) for text in _TEXTS])
        session.add(
            StylometryProfile(telegram_user_id=WRITER, feature_vector=vector, message_count=6)
        )
        await session.commit()
    await _ban_and_pool(CHANNEL_B)
    send = AsyncMock()
    monkeypatch.setattr(handlers, "log_to_ops_channel", send)

    await handlers.run_watcher_job(_context({CHANNEL_B: GROUP_B}))

    told = [(c.kwargs["user_id"], c.kwargs["channel_id"]) for c in send.await_args_list]
    assert told == [(WRITER, CHANNEL_B)]


async def test_a_failed_refresh_still_files_the_group_under_its_channel(
    two_chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handlers, "LINKED_CHAT_CACHE_SECONDS", 0)
    context = _context({CHANNEL_B: GROUP_B})
    await handlers.on_channel_message(_update(GROUP_B, _TEXTS[0]), context)
    context.bot.get_chat.side_effect = RuntimeError("down")

    await handlers.on_channel_message(_update(GROUP_B, _TEXTS[1]), context)

    async with SessionLocal() as session:
        filed = (await session.scalars(select(MessageLog.channel_id))).all()
    assert filed == [CHANNEL_B, CHANNEL_B]


async def test_a_protected_discussion_group_keeps_its_own_messages(two_chats) -> None:
    async with SessionLocal() as session:
        session.add(ChatRole(chat_id=GROUP_B, role="channel"))
        await session.commit()
    context = _context({CHANNEL_B: GROUP_B})
    # A message from elsewhere looks the links up.
    await handlers.on_channel_message(_update(-1009999999999, _TEXTS[0]), context)

    await handlers.on_channel_message(_update(GROUP_B, _TEXTS[1]), context)

    async with SessionLocal() as session:
        assert await is_known_in_chat(session, WRITER, GROUP_B)
