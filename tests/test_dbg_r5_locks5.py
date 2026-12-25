"""Round 5: outside calls made while the database write lock is held."""

from __future__ import annotations


import httpx
import pytest
from httpx import ASGITransport

from singulr.api import verify
from singulr.config import get_settings
from singulr.db import get_session
from singulr.services import social_external
from singulr.services.channel_policy import upsert_channel_security_settings
from singulr.services.social_profile import SocialProfileProviderError, SocialProfileResult
from singulr.services.tokens import create_token
from tests.test_dbg_r1_chain import _WritingChain, _submit, file_db  # noqa: F401

CHAT = -1001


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
