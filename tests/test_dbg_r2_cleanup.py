"""Round 2 debugging, cluster cleanup: the daily clean-up, the chain sweep, the client address."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.bot import handlers
from singulr.models import MessageLog, Profile
from singulr.services import retention
from singulr.services.markers import owe_link, owed_link_recipient
from tests import test_review_findings
from tests.test_ban_scoping import CHANNEL_A, _add, _profile, _SessionContext
from tests.test_review_findings import ADMIN_A, _app, _channel, _sent

db = test_review_findings.db

MEMBER = 41


# --- the daily clean-up and a hold of someone already in the chat -------------------


@pytest.mark.parametrize("member_status", ["approved", "reverification_required"])
async def test_the_close_does_not_approve_a_members_held_device(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, member_status: str
) -> None:
    admitted = AsyncMock()
    monkeypatch.setattr(handlers, "record_admission", admitted)
    joined = datetime.now(UTC) - timedelta(days=60)
    held = datetime.now(UTC) - timedelta(days=15)
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        _profile(MEMBER, status=member_status, device_type="mobile", created_at=joined),
        _profile(MEMBER, status="held", device_type="desktop", held_at=held, created_at=held),
    )
    app = _app()
    app.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))

    await retention.close_old_requests(app, lambda: _SessionContext(db))

    query = select(Profile.device_type, Profile.status).execution_options(populate_existing=True)
    assert dict((await db.execute(query)).all()) == {"mobile": member_status, "desktop": "left"}
    admitted.assert_not_awaited()
    app.bot.decline_chat_join_request.assert_not_awaited()
    assert _sent(app) == []


# --- the daily purge and an invite link still owed ---------------------------------


async def test_the_purge_keeps_an_invite_link_still_owed(db: AsyncSession) -> None:
    await owe_link(db, CHANNEL_A, ADMIN_A)
    mark = await db.scalar(select(MessageLog))
    mark.timestamp = datetime.now(UTC) - timedelta(days=31)
    await db.commit()

    await retention.purge_old_data(lambda: _SessionContext(db))

    assert await owed_link_recipient(db, CHANNEL_A, 0) == ADMIN_A
