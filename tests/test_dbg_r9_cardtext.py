"""Round 9, card texts: what a card counts and names, what Deny & Ban records, /held in private."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.bot import handlers
from singulr.models import Ban
from singulr.services.telegram_actions import build_alert_card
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
