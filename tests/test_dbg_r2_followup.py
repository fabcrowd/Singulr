"""Round 2 deep debugging: follow-ups from round 1."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import RetryAfter

from singulr import db
from singulr.bot import handlers
from singulr.config import get_settings
from singulr.copy.member import ADMIT_FAILED_DM
from singulr.models import Profile
from singulr.services.outbound import sender

CHAT = -1001234567890


def _app_behind_a_flood_limit(refused_reads: int, wait: int) -> MagicMock:
    """The approval takes effect; the next ``refused_reads`` membership reads are refused."""
    app = MagicMock()
    app.bot = AsyncMock()
    app.bot.id = 999
    app.bot_data = {}
    app.job_queue = None
    app.bot.get_chat.return_value = SimpleNamespace(title="T", username=None)
    state = {"in": False, "refused": refused_reads}

    async def member(*args, **kwargs):
        user_id = kwargs.get("user_id", args[1] if len(args) > 1 else None)
        status = "administrator" if user_id == app.bot.id else "left"
        if user_id != app.bot.id and state["in"]:
            if state["refused"]:
                state["refused"] -= 1
                raise RetryAfter(wait)
            status = "member"
        user = SimpleNamespace(username="x", first_name="x", last_name=None, language_code=None)
        return SimpleNamespace(status=status, user=user)

    async def approve(**_kwargs):
        state["in"] = True

    app.bot.get_chat_member.side_effect = member
    app.bot.approve_chat_join_request.side_effect = approve
    return app


async def _approve(app, monkeypatch) -> tuple[str, list[str], list[float]]:
    monkeypatch.setattr(get_settings(), "channel_id", CHAT)
    monkeypatch.setattr(handlers, "ADMIT_CHECK_DELAYS", (0, 0))
    slept: list[float] = []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(handlers.asyncio, "sleep", sleep)
    async with db.SessionLocal() as session:
        session.add(
            Profile(
                telegram_user_id=77,
                channel_id=CHAT,
                device_type="desktop",
                keystroke_profile={},
                status="approved",
                fingerprint_hash="a" * 64,
            )
        )
        await session.commit()
    decision = await handlers.apply_verification_decision(
        app, decision="approve", telegram_user_id=77, channel_id=CHAT
    )
    await sender.drain()
    return decision, [c.kwargs["text"] for c in app.bot.send_message.await_args_list], slept


@pytest.mark.asyncio
@pytest.mark.parametrize("refused_reads", [2, 3])
async def test_flood_limit_after_the_approval_still_admits(app_db, monkeypatch, refused_reads):
    app = _app_behind_a_flood_limit(refused_reads, wait=4)

    decision, sent, slept = await _approve(app, monkeypatch)

    assert decision == "approve"
    assert ADMIT_FAILED_DM not in sent
    assert not any("could not let them in" in text for text in sent)
    # Each refusal of a repeated read is waited out for the time Telegram states.
    assert slept[: refused_reads - 1] == [4] * (refused_reads - 1)


@pytest.mark.asyncio
async def test_a_long_flood_wait_is_not_waited_out(app_db, monkeypatch):
    app = _app_behind_a_flood_limit(10, wait=60)

    decision, sent, slept = await _approve(app, monkeypatch)

    assert decision == "pending"
    assert ADMIT_FAILED_DM in sent
    assert 60 not in slept
