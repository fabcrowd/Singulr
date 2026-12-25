"""Regression tests for stable device fingerprinting and ban association."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import VERIFICATION_SENTENCE
from singulr.models import Ban, Profile
from singulr.services.hashing import hash_fingerprint
from singulr.services.matching import Decision, MatchResult, check_known_bad
from singulr.services.tokens import create_token
from verify_helpers import challenge_proof_for


def test_hash_fingerprint_ignores_request_id() -> None:
    """Device identity must be stable across FingerprintJS request sessions."""
    base = hash_fingerprint("visitor-stable")
    with_request = hash_fingerprint("visitor-stable", "req-session-1")
    other_request = hash_fingerprint("visitor-stable", "req-session-2")
    assert base == with_request == other_request
    assert hash_fingerprint("visitor-other") != base


@pytest.mark.asyncio
async def test_known_bad_blocks_same_visitor_across_request_ids(
    db_session: AsyncSession,
) -> None:
    """Ban on visitor hash must match later verifies that send a new request_id."""
    visitor = "same-phone-visitor"
    banned_fp = hash_fingerprint(visitor, "first-request")
    db_session.add(
        Ban(
            telegram_user_id=1001,
            fingerprint_hash=banned_fp,
            reason="prior ban",
            status="active",
            channel_id=42,
            shared=True,
        )
    )
    await db_session.commit()

    chain = AsyncMock()
    chain.is_banned = AsyncMock(return_value=False)
    chain.get_reputation = AsyncMock(return_value={"active_bans": 0, "score": 0})

    result = await check_known_bad(
        db_session,
        chain,
        telegram_user_id=2002,
        fingerprint_hash=hash_fingerprint(visitor, "later-request"),
        ip_hash=None,
        channel_id=42,
    )
    assert result.decision == Decision.PENDING
    assert "exact_fingerprint_match" in result.risk_factors


@pytest.mark.asyncio
async def test_low_confidence_fingerprint_match_requires_review(
    db_session: AsyncSession,
) -> None:
    """A low-confidence mobile collision must not auto-ban an innocent user."""
    fp = hash_fingerprint("possible-ios-collision")
    db_session.add(
        Ban(
            telegram_user_id=1002,
            fingerprint_hash=fp,
            reason="prior ban",
            status="active",
            channel_id=42,
            shared=True,
        )
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        AsyncMock(),
        telegram_user_id=2003,
        fingerprint_hash=fp,
        fingerprint_confidence=0.42,
        ip_hash=None,
        channel_id=42,
    )

    assert result.decision == Decision.PENDING
    assert "exact_fingerprint_match" in result.risk_factors


@pytest.mark.asyncio
async def test_known_bad_holds_second_account_on_approved_device(
    db_session: AsyncSession,
) -> None:
    """New Telegram account on a device already approved for someone else is held."""
    fp = hash_fingerprint("shared-phone")
    db_session.add(
        Profile(
            telegram_user_id=3001,
            fingerprint_hash=fp,
            device_token_hash="0x" + "7d" * 32,
            keystroke_profile={},
            device_type="mobile",
            status="approved",
            channel_id=42,
        )
    )
    await db_session.commit()

    chain = AsyncMock()
    chain.is_banned = AsyncMock(return_value=False)
    chain.get_reputation = AsyncMock(return_value={"active_bans": 0, "score": 0})

    result = await check_known_bad(
        db_session,
        chain,
        telegram_user_id=3002,
        fingerprint_hash=fp,
        device_token_hash="0x" + "7d" * 32,
        ip_hash=None,
        channel_id=42,
    )
    assert result.decision == Decision.PENDING
    assert "multi_account_fingerprint" in result.risk_factors


@pytest.mark.asyncio
async def test_known_bad_blocks_banned_device_token(
    db_session: AsyncSession,
) -> None:
    """Banned localStorage device token blocks a new Telegram account."""
    from singulr.services.hashing import hash_device_token

    token_hash = hash_device_token("durable-browser-token-abc123")
    db_session.add(
        Ban(
            telegram_user_id=5001,
            fingerprint_hash=hash_fingerprint("unrelated-visitor"),
            device_token_hash=token_hash,
            reason="prior ban",
            status="active",
            channel_id=42,
            shared=True,
        )
    )
    await db_session.commit()

    chain = AsyncMock()
    chain.is_banned = AsyncMock(return_value=False)
    chain.get_reputation = AsyncMock(return_value={"active_bans": 0, "score": 0})

    result = await check_known_bad(
        db_session,
        chain,
        telegram_user_id=5002,
        fingerprint_hash=hash_fingerprint("brand-new-visitor"),
        ip_hash=None,
        channel_id=42,
        device_token_hash=token_hash,
    )
    assert result.decision == Decision.BLOCK
    assert "exact_device_token_match" in result.risk_factors


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
@patch("singulr.api.verify.check_known_bad", new_callable=AsyncMock)
async def test_submit_block_stores_device_fingerprint_not_user_hash(
    mock_check: AsyncMock,
    _mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Auto-BLOCK must ban the submitting device fingerprint for rejoin defense."""
    mock_check.return_value = MatchResult(
        Decision.BLOCK,
        "Automation signals detected",
        ["automation_score:80"],
    )
    visitor = "device-to-ban"
    token = await create_token(db_session, telegram_user_id=4001, channel_id=42)
    proof = await challenge_proof_for(
        api_client, token, visitor_id=visitor, session=db_session
    )

    response = await api_client.post(
        "/api/verify/submit",
        json={
            "token": token,
            "visitor_id": visitor,
            "request_id": "req-should-not-matter",
            "device_token": "durable-token-for-ban-test01",
            "device_type": "mobile",
            "typed_text": VERIFICATION_SENTENCE,
            "keystrokes": [{"key": "a", "down": 0, "up": 40, "flight": 0}],
            "wpm": 30.0,
            "error_count": 0,
            "privacy_accepted": True,
            "env_flags": {"webdriver": False, "headless_ua": False},
            "challenge_proof": proof,
        },
    )
    assert response.status_code == 200
    assert response.json()["decision"] == "block"

    from singulr.services.hashing import hash_device_token

    expected_fp = hash_fingerprint(visitor, "req-should-not-matter")
    ban = await db_session.scalar(select(Ban).where(Ban.telegram_user_id == 4001))
    assert ban is not None
    assert ban.fingerprint_hash == expected_fp
    assert ban.fingerprint_hash != hash_fingerprint(str(4001))
    assert ban.device_token_hash == hash_device_token("durable-token-for-ban-test01")
