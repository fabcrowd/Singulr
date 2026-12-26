"""Round 5: outside calls made while the database write lock is held."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import select

from singulr.api import verify
from singulr.config import get_settings
from singulr.db import get_session
from singulr.domain.chain_mapping import channel_id_to_chain
from singulr.models import AppealClearance, Ban, IPSession
from singulr.services import social_external
from singulr.services.chain_reconcile import reconcile_chain_writes
from singulr.services.channel_policy import upsert_channel_security_settings
from singulr.services.hashing import hash_fingerprint, hash_ip
from singulr.services.reinstatement import local_unban
from singulr.services.social_profile import SocialProfileProviderError, SocialProfileResult
from singulr.services.tokens import create_token
from tests.test_dbg_r1_chain import _WritingChain, _submit, file_db  # noqa: F401

CHAT = -1001
FP = "0x" + "5a" * 32


@pytest.mark.asyncio
async def test_reload_precheck_reads_the_chain_without_holding_the_database(
    file_db,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first name check fails, the reload's succeeds and is cached before the chain is read."""
    from singulr.main import app

    monkeypatch.setattr(get_settings(), "social_api_url", "http://social.invalid/x")
    async with file_db() as session:
        await upsert_channel_security_settings(
            session,
            channel_id=CHAT,
            preset="balanced",
            evasion_mode="high_only",
            admin_ops_chat_id=None,
            social_external_api_enabled=True,
        )
        await session.commit()
    asked = []

    async def analyze(self, ctx):
        asked.append(1)
        if len(asked) == 1:
            raise SocialProfileProviderError("down")
        return SocialProfileResult(sources=["external"])

    monkeypatch.setattr(social_external.ExternalApiProvider, "analyze", analyze)
    chain = _WritingChain(file_db)
    monkeypatch.setattr(verify, "_chain", chain)

    async def sessions():
        async with file_db() as session:
            yield session

    app.dependency_overrides[get_session] = sessions
    try:
        async with file_db() as session:
            token = await create_token(session, 42, CHAT)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post(
                "/api/verify/precheck", json={"token": token, "visitor_id": "visitor42"}
            )
            chain.reads = chain.locked = 0
            reload = await client.post(
                "/api/verify/precheck", json={"token": token, "visitor_id": "fb_reload"}
            )
    finally:
        app.dependency_overrides.clear()

    assert reload.json().get("allowed") is True, reload.text
    assert (chain.reads, chain.locked) == (2, 0)


class _ListedChain(_WritingChain):
    """The fingerprint is listed, by this chat's entry alone."""

    async def is_banned(self, fingerprint_hash):
        await self._other_write()
        return True

    async def get_reputation(self, fingerprint_hash):
        await self._other_write()
        return {"score": 50, "active_bans": 1}

    async def get_ban_history(self, fingerprint_hash):
        return [
            {
                "status": "active",
                "channel_id": channel_id_to_chain(CHAT),
                "category": "other",
                "severity": "medium",
            }
        ]


@pytest.mark.asyncio
async def test_cleared_appellant_submit_reads_the_chain_without_holding_the_database(
    file_db,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with file_db() as session:
        ban = Ban(
            telegram_user_id=7,
            channel_id=CHAT,
            fingerprint_hash=hash_fingerprint("visitor42"),
            reason="admin_ban",
            category="other",
            severity="medium",
            status="active",
            chain_tx="0x1",
            shared=True,
            ip_hash=hash_ip("127.0.0.1"),
        )
        session.add(ban)
        await session.commit()
        session.add(AppealClearance(telegram_user_id=42, channel_id=CHAT, ban_id=ban.id))
        await session.commit()
    chain = _ListedChain(file_db)

    body, _ = await _submit(file_db, chain, monkeypatch)

    assert chain.locked == 0
    # Cleared, and the only registry entry is the cleared ban's: admitted with a note.
    assert body == {"decision": "approve"}
    async with file_db() as session:
        assert "flag" in set(await session.scalars(select(IPSession.action)))


def _chain_ban(**kwargs) -> Ban:
    values = {
        "telegram_user_id": 7,
        "channel_id": CHAT,
        "fingerprint_hash": FP,
        "reason": "admin_ban",
        "category": "other",
        "severity": "medium",
        "status": "active",
        "chain_tx": "0xrecord",
        "shared": True,
    }
    return Ban(**{**values, **kwargs})


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", ["0xoverturn", None], ids=["sent", "not_sent"])
async def test_unban_sends_the_overturn_after_saving_and_without_the_write_lock(
    file_db,  # noqa: F811
    sent: str | None,
) -> None:
    async with file_db() as session:
        session.add_all([_chain_ban(), _chain_ban(fingerprint_hash="0x" + "5b" * 32)])
        await session.commit()
    other = _WritingChain(file_db)
    stored = []

    async def overturn(fingerprint_hash, ban_index, channel_id=None):
        await other._other_write()
        async with file_db() as reader:
            row = await reader.get(Ban, len(stored) + 1)
            stored.append((row.status, row.chain_overturn_pending))
        return sent

    chain = AsyncMock()
    chain.overturn_ban = AsyncMock(side_effect=overturn)

    async with file_db() as session:
        lifted = await local_unban(session, chain, telegram_user_id=7)

    assert (other.reads, other.locked) == (2, 0)
    assert stored == [("overturned", True), ("overturned", True)]
    assert lifted is not None and lifted.status == "overturned"
    async with file_db() as session:
        first = await session.get(Ban, 1)
    # A failed overturn stays owed to the sweep.
    assert (first.chain_tx, first.chain_overturn_pending) == (
        (sent, False) if sent else ("0xrecord", True)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", ["0xoverturn", None], ids=["sent", "not_sent"])
async def test_sweep_during_the_unban_send_does_not_send_the_overturn_again(
    file_db,  # noqa: F811
    sent: str | None,
) -> None:
    async with file_db() as session:
        session.add(_chain_ban())
        await session.commit()
    calls = []
    chain = AsyncMock()
    chain.writes_available = True

    async def overturn(fingerprint_hash, ban_index, channel_id=None):
        calls.append(fingerprint_hash)
        if len(calls) == 1:
            async with file_db() as sweep:
                await reconcile_chain_writes(sweep, chain)
        return sent

    chain.overturn_ban = AsyncMock(side_effect=overturn)

    async with file_db() as session:
        await local_unban(session, chain, telegram_user_id=7)

    assert len(calls) == 1
    # Once that send is over, one that failed is the sweep's to send.
    async with file_db() as session:
        await reconcile_chain_writes(session, chain)
    assert len(calls) == (1 if sent else 2)
