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
