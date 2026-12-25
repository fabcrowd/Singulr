"""Round 4 deep debugging: people who share a machine, and bans left behind."""

from __future__ import annotations

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import select

from singulr.config import VERIFICATION_SENTENCE
from singulr.db import SessionLocal
from singulr.main import app as web
from singulr.models import Ban, Profile
from singulr.services.bans import record_ban
from singulr.services.reverification import require_reverification
from singulr.services.tokens import create_token
from singulr.services.verify_session import compute_challenge_proof
from tests.test_dbg_r2_joinflow import CHAT, _bot_app, file_db  # noqa: F401
from tests.verify_helpers import drain_alerts

MEMBER, BANNED, ALICE, BROTHER, OTHER = 5001, 5002, 5003, 5004, 5005


def _keys(seed: int) -> list[dict]:
    """Different people type differently: no copied-sample hold between them."""
    keys, at = [], 0
    for index in range(60):
        at += 100 + ((index * (37 + seed * 12) + seed * 101) % 211)
        keys.append({"key": "abcdefgh"[index % 8], "down": at, "up": at + 60 + index % 40})
    return keys


async def _submit(client, user: int, visitor: str, device: str, seed: int) -> dict:
    async with SessionLocal() as session:
        token = await create_token(
            session,
            user,
            CHAT,
            join_display_name=f"Person {user}",
            join_username=f"person{user}",
            join_has_profile_photo=True,
        )
    pre = (
        await client.post(
            "/api/verify/precheck",
            json={"token": token, "visitor_id": visitor, "device_token": device},
        )
    ).json()
    if not pre.get("allowed"):
        await drain_alerts()
        return {"precheck": pre}
    proof = compute_challenge_proof(pre["challenge_secret"], token=token, visitor_id=visitor)
    response = await client.post(
        "/api/verify/submit",
        json={
            "token": token,
            "visitor_id": visitor,
            "device_token": device,
            "device_type": "desktop",
            "typed_text": VERIFICATION_SENTENCE,
            "keystrokes": _keys(seed),
            "privacy_accepted": True,
            "env_flags": {"plugins_count": 3, "languages_count": 2},
            "challenge_proof": proof,
        },
    )
    await drain_alerts()
    return response.json()


def _client():
    return httpx.AsyncClient(transport=ASGITransport(app=web), base_url="http://t")


@pytest.fixture
def bot(monkeypatch):
    app = _bot_app()
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: app)
    return app


async def _bans(user: int | None = None) -> list[tuple[int, str]]:
    async with SessionLocal() as session:
        rows = (await session.scalars(select(Ban).order_by(Ban.id))).all()
    return [(b.telegram_user_id, b.status) for b in rows if user in (None, b.telegram_user_id)]


async def _status(user: int) -> str:
    async with SessionLocal() as session:
        return await session.scalar(select(Profile.status).where(Profile.telegram_user_id == user))


async def _admin_bans(user: int) -> None:
    async with SessionLocal() as session:
        await record_ban(session, telegram_user_id=user, channel_id=CHAT)


# role-innocent-shared:0


async def _member_and_banned_colleague(client) -> None:
    """Two identical office machines on one address; the second one's user is banned."""
    await _submit(client, MEMBER, "office-pc", "a" * 32, 1)
    await _submit(client, BANNED, "office-pc", "b" * 32, 2)
    assert await _status(MEMBER) == await _status(BANNED) == "approved"
    await _admin_bans(BANNED)


async def test_reverifying_member_is_held_not_banned_for_their_own_machine(file_db, bot) -> None:  # noqa: F811
    async with _client() as client:
        await _member_and_banned_colleague(client)
        async with SessionLocal() as session:
            await require_reverification(session, MEMBER)
        await _submit(client, MEMBER, "office-pc", "a" * 32, 1)

    assert await _bans(MEMBER) == []
    bot.bot.ban_chat_member.assert_not_awaited()


async def test_banned_persons_second_account_on_that_machine_is_denied(file_db, bot) -> None:  # noqa: F811
    async with _client() as client:
        await _submit(client, BANNED, "office-pc", "b" * 32, 2)
        await _admin_bans(BANNED)
        # Storage cleared, so only the fingerprint and address are left.
        answer = await _submit(client, OTHER, "office-pc", "f" * 32, 3)

    assert answer["precheck"]["allowed"] is False
    assert await _bans(OTHER) == [(OTHER, "active")]
