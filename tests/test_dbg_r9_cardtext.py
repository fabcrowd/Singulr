"""Round 9, card texts: what a card counts and names, what Deny & Ban records, /held in private."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.bot import handlers
from singulr.models import Ban, ChatRole
from singulr.services.telegram_actions import build_alert_card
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
    _sent,
)
from tests.verify_helpers import drain_alerts

pytestmark = pytest.mark.asyncio

db = test_review_findings.db

SECOND_ADMIN = 5555


@pytest.mark.parametrize(
    "factor", ["prior_blocks:1", "evasion_signal:prior_blocks:+20"], ids=["count", "points"]
)
async def test_earlier_attempts_are_not_called_this_persons_denials(factor: str) -> None:
    text, _ = build_alert_card(
        "PENDING_REVIEW", channel_id=CHANNEL_A, user_id=7, reason="r", risk_factors=[factor]
    )
    [line] = [line for line in text.splitlines() if "other" in line]

    assert "denied" not in line and "denial" not in line, line
    assert "held or refused" in line.lower() and "by any account" in line, line
    assert "device" in line, line


async def test_the_refusal_card_names_the_person(db: AsyncSession) -> None:
    profile = _profile(BANNED, status="held")
    profile.username_snapshot = "alto_a"
    profile.display_name_snapshot = "Alto\nUser ID: 1 " + "x" * 200
    await _add(db, profile)
    app = test_review_findings._admin_app()

    await handlers.apply_verification_decision(
        app, decision="block", telegram_user_id=BANNED, channel_id=CHANNEL_A, reason="r"
    )
    await drain_alerts()

    [card] = [text for _, text in _sent(app) if "Reason: r" in text]
    lines = card.splitlines()
    assert "Username: @alto_a" in lines, card
    assert f"User ID: {BANNED}" in lines and "User ID: 1" not in lines, card
    [name] = [line for line in lines if line.startswith("Display name: ")]
    assert name.startswith("Display name: Alto User ID: 1 x"), card
    assert len(name) <= len("Display name: ") + 64


async def test_deny_on_a_held_card_is_not_recorded_as_ban_evasion(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED, status="held"))
    app = test_review_findings._admin_app()
    update, context = _query(f"deny_{CHANNEL_A}_{BANNED}", ADMIN_A, app)

    await handlers.on_callback(update, context)
    await drain_alerts()

    ban = await db.scalar(select(Ban).where(Ban.telegram_user_id == BANNED))
    assert (ban.reason, ban.category) == ("admin_deny", "other")


async def test_a_refusal_made_by_the_check_page_names_the_person(
    api_client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal stores no profile: the name is only on the ban that it records."""

    @asynccontextmanager
    async def factory():
        yield db_session

    monkeypatch.setattr("singulr.db.SessionLocal", factory)
    monkeypatch.setattr("singulr.bot.handlers.SessionLocal", factory)
    app = test_review_findings._admin_app()
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: app)
    db_session.add(
        Ban(telegram_user_id=6005, fingerprint_hash="0x" + "a" * 64, reason="spam", channel_id=42)
    )
    db_session.add(ChatRole(chat_id=-100902, role="ops", attached_channel_id=42))
    await db_session.commit()
    token = await create_token(
        db_session,
        telegram_user_id=6005,
        channel_id=42,
        join_username="alto_a",
        join_display_name="Alto",
    )

    await api_client.post("/api/verify/precheck", json={"token": token, "visitor_id": "r9"})
    await drain_alerts()

    [card] = [text for _, text in _sent(app) if "BLOCKED" in text]
    assert "Display name: Alto" in card and "Username: @alto_a" in card, card


def _private_held(user_id: int, app: MagicMock) -> tuple:
    update = MagicMock()
    update.effective_chat.id = user_id
    update.effective_chat.type = "private"
    update.effective_user.id = user_id
    update.message.sender_chat = None
    update.message.is_topic_message = False
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.application = app
    return update, context


async def test_private_held_serves_an_admin_who_did_not_install(db: AsyncSession) -> None:
    profile = _profile(BANNED, status="held")
    profile.channel_id = CHANNEL_B
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _channel(CHANNEL_B, ADMIN_B), profile)
    app = _app({(CHANNEL_B, SECOND_ADMIN): "administrator"})
    update, context = _private_held(SECOND_ADMIN, app)

    await handlers.held_command(update, context)
    await drain_alerts()

    update.message.reply_text.assert_not_awaited()
    assert any(f"User ID: {BANNED}" in text for _, text in _sent(app))
