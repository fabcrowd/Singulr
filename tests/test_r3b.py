"""R3b of tests/e2e/EXPECTATIONS.md: a fingerprint shared with members holds, not denies."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import Ban, Profile
from singulr.services.hashing import hash_fingerprint, hash_ip
from singulr.services.telegram_actions import format_pending_review_body
from singulr.services.tokens import create_token
from tests.test_apiside_verify import _VISITOR, _bans, _profiles, _submit
from tests.test_engine_rules import (
    BANNED_USER,
    DENY,
    FP,
    HOLD,
    IP,
    OTHER_CHANNEL,
    OTHER_TOKEN,
    PRESETS,
    TOKEN,
    _add,
    _ban,
    _check,
    _member,
)

R3 = "Known banned device fingerprint and IP address"
R3B = "Fingerprint and IP address match a ban; members here have the same device fingerprint"
CLIENT_IP = "127.0.0.1"
JOINER_ID = 6100
MEMBER_ID = 6101


@pytest.mark.parametrize(
    ("preset", "expected", "reason"),
    [("open", HOLD, R3B), ("balanced", HOLD, R3B), ("strict", DENY, R3)],
)
async def test_member_shares_the_fingerprint(
    db_session: AsyncSession, preset: str, expected: object, reason: str
) -> None:
    await _add(db_session, _ban(), _member(fingerprint_hash=FP))
    result = await _check(db_session, preset, fingerprint_hash=FP, ip_hash=IP)
    assert (result.decision, result.reason) == (expected, reason)
    assert result.matched_ban_id is not None
    assert ("shared_fingerprint_with_member" in result.risk_factors) is (expected == HOLD)


@pytest.mark.parametrize("preset", PRESETS)
@pytest.mark.parametrize(
    "profile",
    [
        None,
        {"user_id": BANNED_USER},
        {"channel_id": OTHER_CHANNEL},
        {"status": "held"},
    ],
    ids=["no-member", "only-the-banned-account", "other-community", "held-not-admitted"],
)
async def test_without_a_sharing_member_it_still_denies(
    db_session: AsyncSession, preset: str, profile: dict | None
) -> None:
    await _add(db_session, _ban())
    if profile is not None:
        await _add(db_session, _member(fingerprint_hash=FP, **profile))
    result = await _check(db_session, preset, fingerprint_hash=FP, ip_hash=IP)
    assert (result.decision, result.reason) == (DENY, R3)


@pytest.mark.parametrize("preset", PRESETS)
@pytest.mark.parametrize(
    "evidence",
    [{"telegram_user_id": BANNED_USER}, {"device_token_hash": TOKEN}],
    ids=["r1-banned-account", "r2-banned-browser"],
)
async def test_r1_and_r2_deny_beside_a_sharing_member(
    db_session: AsyncSession, preset: str, evidence: dict
) -> None:
    await _add(db_session, _ban(), _member(fingerprint_hash=FP, device_token_hash=OTHER_TOKEN))
    result = await _check(db_session, preset, fingerprint_hash=FP, ip_hash=IP, **evidence)
    assert result.decision == DENY


@pytest.mark.parametrize("preset", PRESETS)
@pytest.mark.parametrize("member", [False, True])
async def test_weak_id_is_unchanged(
    db_session: AsyncSession, preset: str, member: bool
) -> None:
    await _add(db_session, _ban())
    if member:
        await _add(db_session, _member(fingerprint_hash=FP))
    result = await _check(
        db_session, preset, fingerprint_hash=FP, ip_hash=IP, fingerprint_weak=True
    )
    assert (result.decision, result.reason) == (
        HOLD,
        "Fallback fingerprint and IP address match a ban",
    )


async def _seed_shared_phone(session: AsyncSession) -> None:
    """A ban and an admitted member with the fingerprint and address the page will send."""
    shared = hash_fingerprint(_VISITOR)
    await _add(
        session,
        _ban(channel_id=42, fingerprint_hash=shared, ip_hash=hash_ip(CLIENT_IP)),
        _member(MEMBER_ID, channel_id=42, fingerprint_hash=shared),
    )


@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_precheck_does_not_decline_or_ban(
    mock_notify: AsyncMock, api_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_shared_phone(db_session)
    token = await create_token(db_session, telegram_user_id=JOINER_ID, channel_id=42)

    response = await api_client.post(
        "/api/verify/precheck", json={"token": token, "visitor_id": _VISITOR}
    )

    assert response.json()["allowed"] is True
    mock_notify.assert_not_awaited()
    assert await _bans(db_session, JOINER_ID) == []
    assert len((await db_session.scalars(select(Ban))).all()) == 1


@patch("singulr.api.verify._chain.register_fingerprint", new_callable=AsyncMock)
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock, return_value="pending")
async def test_submit_holds_without_a_ban(
    mock_notify: AsyncMock,
    mock_register: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    await _seed_shared_phone(db_session)

    response = await _submit(api_client, db_session, JOINER_ID)

    assert response.json() == {"decision": "pending"}
    mock_notify.assert_awaited_once()
    payload = mock_notify.await_args.args[0]
    assert (payload["decision"], payload["reason"]) == ("pending", R3B)
    assert await _bans(db_session, JOINER_ID) == []
    [profile] = await _profiles(db_session, JOINER_ID)
    assert isinstance(profile, Profile) and profile.status == "held"
    mock_register.assert_not_awaited()

    alert = format_pending_review_body(
        user_id=JOINER_ID,
        reason=payload["reason"],
        risk_factors=payload["risk_factors"],
        matched_ban_id=payload["matched_ban_id"],
    )
    assert f"Reason: {R3B}" in alert
    assert "Same device model as an admitted member" in alert
