"""Setup defects found in debugging round 1."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

from singulr.bot import chat_setup
from singulr.db import SessionLocal
from singulr.models import ChannelSecuritySettings, ChatRole

pytestmark = pytest.mark.asyncio

INSTALLER_A, INSTALLER_B, STRANGER = 1, 2, 555
CHAT_A, OPS_A, CHAT_B = -100, -101, -200


def _row(chat_id: int, role: str, by: int, attached: int | None = None) -> ChatRole:
    return ChatRole(
        chat_id=chat_id,
        role=role,
        title=f"c{chat_id}",
        chat_type="supergroup",
        assigned_by=by,
        attached_channel_id=attached,
    )


async def _add(*rows) -> None:
    async with SessionLocal() as session:
        session.add_all(rows)
        await session.commit()


async def _chat_ids() -> set[int]:
    async with SessionLocal() as session:
        return set((await session.scalars(select(ChatRole.chat_id))).all())


async def _send_setup(bot, user_id: int) -> list[str]:
    """Run /setup in private and return what the sender was told."""
    message = MagicMock()
    message.reply_text = AsyncMock()
    update = MagicMock(message=message)
    update.effective_chat.type = "private"
    update.effective_user.id = user_id
    await chat_setup.setup_command(update, MagicMock(bot=bot))
    calls = message.reply_text.await_args_list
    return [call.args[0] if call.args else call.kwargs["text"] for call in calls]


def _bot(**membership) -> MagicMock:
    """A bot whose get_chat_member behaves as given."""
    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=MagicMock(id=999, username="b"))
    bot.get_chat_member = AsyncMock(**membership)
    bot.get_chat_administrators = AsyncMock(return_value=[])
    return bot


async def _two_communities() -> None:
    await _add(
        _row(CHAT_A, "channel", INSTALLER_A),
        _row(OPS_A, "ops", INSTALLER_A, CHAT_A),
        _row(CHAT_B, "channel", INSTALLER_B),
        ChannelSecuritySettings(channel_id=CHAT_A, security_preset="strict"),
    )


# --- only a definite answer from Telegram removes an install --------------------


@pytest.mark.parametrize(
    "error",
    [TimedOut(), NetworkError("502 Bad Gateway"), RetryAfter(5), BadRequest("Member list is inaccessible")],
    ids=["timeout", "network", "flood", "other_bad_request"],
)
@pytest.mark.parametrize("call", ["get_chat_member", "get_me"])
async def test_a_failed_membership_check_keeps_the_install(app_db, error, call) -> None:
    await _two_communities()
    bot = _bot(side_effect=error)
    if call == "get_me":
        bot.get_me = AsyncMock(side_effect=error)

    await _send_setup(bot, INSTALLER_A)

    assert await _chat_ids() == {CHAT_A, OPS_A, CHAT_B}
    async with SessionLocal() as session:
        assert await session.get(ChannelSecuritySettings, CHAT_A) is not None


@pytest.mark.parametrize(
    "answer",
    [
        {"side_effect": Forbidden("bot was kicked from the supergroup chat")},
        {"side_effect": BadRequest("Chat not found")},
        {"return_value": MagicMock(status="left")},
        {"return_value": MagicMock(status="kicked")},
    ],
    ids=["forbidden", "chat_not_found", "left", "kicked"],
)
async def test_a_definite_answer_removes_the_install(app_db, answer) -> None:
    await _add(_row(CHAT_A, "channel", INSTALLER_A))

    await _send_setup(_bot(**answer), INSTALLER_A)

    assert await _chat_ids() == set()


# --- /setup only tidies, and only names, the caller's own installs --------------


async def test_a_strangers_setup_neither_removes_nor_names_other_installs(app_db) -> None:
    await _two_communities()
    bot = _bot(side_effect=Forbidden("bot is not a member of the channel chat"))

    told = await _send_setup(bot, STRANGER)

    assert not any("c-100" in text or "c-200" in text for text in told), told
    assert await _chat_ids() == {CHAT_A, OPS_A, CHAT_B}


async def test_setup_removes_and_names_only_the_callers_own_install(app_db) -> None:
    await _two_communities()
    bot = _bot(side_effect=Forbidden("bot is not a member of the channel chat"))

    told = await _send_setup(bot, INSTALLER_B)

    assert "c-200" in told[0] and "c-100" not in told[0]
    assert await _chat_ids() == {CHAT_A, OPS_A}
