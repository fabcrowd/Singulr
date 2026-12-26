"""Round 8 defects of /appeal: a decided request, the operator's appeals and the API unban."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import AppealRecord
from tests import test_review_findings
from tests.test_ban_scoping import CHANNEL_A
from tests.test_e2e_findings import _appeal, _banned_in_a, _decide
from tests.test_review_findings import ADMIN_A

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
