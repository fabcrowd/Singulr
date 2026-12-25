"""Round 2 debugging, cluster cleanup: the daily clean-up, the chain sweep, the client address."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from singulr.bot import handlers
from singulr.models import Ban, MessageLog, Profile
from singulr.services import retention
from singulr.services.chain_reconcile import reconcile_chain_writes
from singulr.services.client_ip import resolve_client_ip
from singulr.services.markers import owe_link, owed_link_recipient
from singulr.services.reinstatement import local_unban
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


# --- a ban lifted while the chain sweep is running ---------------------------------


async def test_the_sweep_follows_an_unban_made_during_a_write(db_session: AsyncSession) -> None:
    for suffix in ("1a", "2b"):
        db_session.add(
            Ban(telegram_user_id=5, fingerprint_hash="0x" + suffix * 32, channel_id=42, shared=True)
        )
    await db_session.commit()
    first, second = await db_session.scalars(select(Ban.id).order_by(Ban.id))
    written: list[str] = []
    chain = MagicMock(writes_available=True)
    # The record is not mined yet, so the registry has nothing to overturn.
    chain.overturn_ban = AsyncMock(return_value=None)

    async def record(fingerprint_hash, *args, **kwargs):
        written.append(fingerprint_hash)
        async with AsyncSession(db_session.bind, expire_on_commit=False) as admin:
            for ban_id in (first, second):
                await local_unban(admin, chain, ban_id=ban_id)
        return "0xrecord", 0

    chain.record_ban = record

    await reconcile_chain_writes(db_session, chain)

    assert written == ["0x" + "1a" * 32]
    chain.overturn_ban.return_value = "0xoverturn"
    await reconcile_chain_writes(db_session, chain)

    chain.overturn_ban.assert_awaited_once_with("0x" + "1a" * 32, 0, 42)
    query = select(Ban.status, Ban.chain_tx, Ban.chain_overturn_pending).order_by(Ban.id)
    rows = (await db_session.execute(query.execution_options(populate_existing=True))).all()
    assert [tuple(row) for row in rows] == [
        ("overturned", "0xoverturn", False),
        ("overturned", None, False),
    ]


# --- the client address behind a proxy ---------------------------------------------

PROXY, EDGE, VISITOR, FORGED = "10.0.0.1", "10.0.0.2", "203.0.113.9", "1.2.3.4"


def _address(*forwarded: str) -> str:
    headers = [(b"x-forwarded-for", value.encode()) for value in forwarded]
    request = Request({"type": "http", "headers": headers, "client": (PROXY, 1)})
    return resolve_client_ip(request, [PROXY, EDGE])


@pytest.mark.parametrize(
    "forwarded",
    [
        (f"{FORGED}, {VISITOR}",),
        (f"{FORGED}, {VISITOR}, {EDGE}",),
        (FORGED, VISITOR),
    ],
    ids=["appended", "two_proxies", "second_header_line"],
)
def test_what_the_visitor_forwarded_is_ignored_behind_an_appending_proxy(forwarded) -> None:
    assert _address(*forwarded) == VISITOR


# The shipped Caddy setups replace the header with the one address they saw.
@pytest.mark.parametrize("seen", [VISITOR, EDGE])
def test_an_overwritten_header_is_used_as_it_is(seen: str) -> None:
    assert _address(seen) == seen


def test_the_shipped_caddyfile_overwrites_the_header() -> None:
    caddyfile = Path(__file__).resolve().parents[1] / "deploy" / "Caddyfile.example"
    assert "header_up X-Forwarded-For {remote_host}" in caddyfile.read_text(encoding="utf-8")
