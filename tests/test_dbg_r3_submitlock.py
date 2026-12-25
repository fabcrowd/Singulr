"""A failing outside risk service is asked before submit claims the link, not under the lock."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import select

from singulr.config import VERIFICATION_SENTENCE, get_settings
from singulr.db import get_session
from singulr.models import IPSession
from singulr.services import social_external
from singulr.services.channel_policy import upsert_channel_security_settings
from singulr.services.social_profile import SocialProfileProviderError
from singulr.services.tokens import create_token
from singulr.services.verify_session import compute_challenge_proof
from tests.test_dbg_r1_chain import _WritingChain, _keystrokes, file_db  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_id", "submit_id"),
    [
        ("visitor42", "visitor42"),
        ("visitor42", "visitor43"),  # both ids are checked against bans
        ("visitor42", "fb_reload"),  # reloaded with the script blocked: also both
    ],
)
@pytest.mark.parametrize("fail_mode", ["fail_open", "fail_closed"])
async def test_submit_asks_a_failing_service_once_and_without_the_write_lock(
    file_db,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    first_id: str,
    submit_id: str,
    fail_mode: str,
) -> None:
    from singulr.api import verify
    from singulr.main import app

    monkeypatch.setattr(get_settings(), "social_api_url", "http://social.invalid/x")
    monkeypatch.setattr(get_settings(), "default_social_api_fail_mode", fail_mode)
    async with file_db() as session:
        await upsert_channel_security_settings(
            session,
            channel_id=-1001,
            preset="balanced",
            evasion_mode="high_only",
            admin_ops_chat_id=None,
            social_external_api_enabled=True,
        )
        await session.commit()

    other = _WritingChain(file_db)

    async def down(self, ctx):
        await other._other_write()
        raise SocialProfileProviderError("down")

    async def sessions():
        async with file_db() as session:
            yield session

    monkeypatch.setattr(social_external.ExternalApiProvider, "analyze", down)
    monkeypatch.setattr(verify, "_chain", _WritingChain(file_db))
    monkeypatch.setattr(verify, "_hand_off", AsyncMock(side_effect=lambda p, t: p["decision"]))
    app.dependency_overrides[get_session] = sessions
    try:
        async with file_db() as session:
            token = await create_token(session, 42, -1001)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            start = await client.post(
                "/api/verify/precheck", json={"token": token, "visitor_id": first_id}
            )
            other.reads = other.locked = 0
            response = await client.post(
                "/api/verify/submit",
                json={
                    "token": token,
                    "visitor_id": submit_id,
                    "device_type": "desktop",
                    "typed_text": VERIFICATION_SENTENCE,
                    "keystrokes": _keystrokes(),
                    "privacy_accepted": True,
                    "env_flags": {},
                    "challenge_proof": compute_challenge_proof(
                        start.json()["challenge_secret"], token=token, visitor_id=submit_id
                    ),
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert (other.reads, other.locked) == (1, 0)
    async with file_db() as session:
        actions = list(await session.scalars(select(IPSession.action)))
    # The outage still decides as it did: held when the operator fails closed, and a changed
    # id is held by its own rule.
    assert ("pending" in actions) is (fail_mode == "fail_closed" or submit_id == "visitor43")
