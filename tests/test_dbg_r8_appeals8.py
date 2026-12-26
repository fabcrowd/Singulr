"""Round 8 defects of /appeal: a decided request, the operator's appeals and the API unban."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import AppealRecord
from singulr.services.bans import record_ban
from tests import test_review_findings
from tests.test_ban_scoping import BANNED, CHANNEL_A, _add, _profile
from tests.test_e2e_findings import _appeal, _banned_in_a, _decide
from tests.test_review_findings import ADMIN_A, OPS_CHAT, _app, _channel, _sent

db = test_review_findings.db


def _week_on() -> str:
    until = datetime.now(UTC) + timedelta(days=7)
    return f"{until.day} {until:%B %Y}"


async def _appeals(db: AsyncSession) -> list[AppealRecord]:
    return list(await db.scalars(select(AppealRecord).order_by(AppealRecord.id)))


async def test_after_keep_ban_appeal_says_it_was_refused(db: AsyncSession) -> None:
    app, _ = await _banned_in_a(db)
    [appeal] = await _appeals(db)
    await _decide(f"apl_no_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)

    assert await _appeal(app) == [
        "The admins already answered your request: the ban stays. "
        f"You can ask again after {_week_on()}."
    ]


async def _operator_ban(db: AsyncSession) -> MagicMock:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED))
    await record_ban(db, telegram_user_id=BANNED, channel_id=0)
    return _app()


async def test_an_appeal_for_the_operator_is_logged_and_posted(
    db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    app = await _operator_ban(db)

    with caplog.at_level(logging.INFO):
        await _appeal(app)

    [appeal] = await _appeals(db)
    [line] = [r.getMessage() for r in caplog.records if r.name == "singulr.bot.appeals"]
    assert [r.levelname for r in caplog.records if r.name == "singulr.bot.appeals"] == ["WARNING"]
    assert f"Appeal {appeal.id} " in line and "GET /api/admin/appeals" in line
    assert str(BANNED) not in line and "Sam" not in line

    [(chat, notice)] = _sent(app)
    assert chat == OPS_CHAT
    assert f"appeal {appeal.id}" in notice.lower()
    assert "GET /api/admin/appeals" in notice and "POST /api/admin/unban" in notice
    assert f"ban_id {appeal.ban_id}" in notice
    assert str(BANNED) not in notice and "Sam" not in notice
