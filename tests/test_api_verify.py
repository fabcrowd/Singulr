"""API tests for /api/verify precheck and submit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import VERIFICATION_SENTENCE, get_settings
from singulr.models import Ban, Profile, VerificationToken
from singulr.services.hashing import hash_fingerprint, hash_ip
from singulr.services.blockchain import ChainUnavailableError
from singulr.services.matching import Decision, MatchResult
from singulr.services.tokens import create_token
from verify_helpers import challenge_proof_for

_SAMPLE_KEYSTROKES = [
    {"key": "W", "down": 0, "up": 90, "flight": 0},
    {"key": "e", "down": 180, "up": 260, "flight": 90},
    {"key": "l", "down": 420, "up": 500, "flight": 160},
    {"key": "c", "down": 900, "up": 980, "flight": 400},
    {"key": "o", "down": 1500, "up": 1580, "flight": 520},
    {"key": "m", "down": 2400, "up": 2480, "flight": 820},
    {"key": "e", "down": 3200, "up": 3280, "flight": 720},
]


_VISITOR_ID = "visitor-api-test"


def _submit_body(
    token: str,
    *,
    challenge_proof: str,
    typed_text: str | None = None,
    privacy_accepted: bool = True,
    env_flags: dict | None = None,
    visitor_id: str = _VISITOR_ID,
    keystrokes: list[dict] | None = None,
) -> dict:
    """Build a valid submit payload with optional overrides."""
    body = {
        "token": token,
        "visitor_id": visitor_id,
        "device_type": "desktop",
        "typed_text": typed_text if typed_text is not None else VERIFICATION_SENTENCE,
        "keystrokes": keystrokes if keystrokes is not None else _SAMPLE_KEYSTROKES,
        "privacy_accepted": privacy_accepted,
        "challenge_proof": challenge_proof,
    }
    body["env_flags"] = env_flags if env_flags is not None else {}
    return body


@pytest.mark.asyncio
async def test_precheck_blocks_when_ban_exists(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Precheck returns allowed=false when the telegram user id is banned."""
    token = await create_token(db_session, telegram_user_id=111, channel_id=42)
    db_session.add(
        Ban(
            telegram_user_id=111,
            fingerprint_hash="0x" + "a" * 64,
            reason="spam",
        )
    )
    await db_session.commit()

    response = await api_client.post(
        "/api/verify/precheck",
        json={"token": token, "visitor_id": "visitor-precheck-block"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["allowed"] is False
    assert body["reason"] == "unavailable"


@pytest.mark.asyncio
async def test_precheck_blocks_banned_fingerprint_new_account(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Precheck blocks evasion: new user id, banned device fingerprint and IP."""
    visitor_id = "evasion-device-fingerprint"
    banned_fp = hash_fingerprint(visitor_id)
    db_session.add(
        Ban(
            telegram_user_id=9001,
            ip_hash=hash_ip("127.0.0.1"),
            fingerprint_hash=banned_fp,
            reason="prior_ban",
        )
    )
    await db_session.commit()

    token = await create_token(db_session, telegram_user_id=9002, channel_id=42)

    response = await api_client.post(
        "/api/verify/precheck",
        json={"token": token, "visitor_id": visitor_id},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["allowed"] is False
    assert body["reason"] == "unavailable"


@pytest.mark.asyncio
async def test_precheck_returns_challenge_secret(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Allowed precheck issues a challenge secret for submit binding."""
    token = await create_token(db_session, telegram_user_id=112, channel_id=42)

    response = await api_client.post(
        "/api/verify/precheck",
        json={"token": token, "visitor_id": "visitor-challenge"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["allowed"] is True
    assert body.get("challenge_secret")
    assert len(body["challenge_secret"]) >= 32


@pytest.mark.asyncio
@patch("singulr.api.verify.check_known_bad", new_callable=AsyncMock)
async def test_precheck_omits_ip_flagged_from_response(
    mock_check: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Precheck JSON does not leak ip_flagged oracle to the verify client."""
    mock_check.return_value = MatchResult(
        Decision.FLAG,
        "Elevated risk",
        ["ip_hash_match"],
    )
    token = await create_token(db_session, telegram_user_id=113, channel_id=42)

    response = await api_client.post(
        "/api/verify/precheck",
        json={"token": token, "visitor_id": "visitor-no-oracle"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["allowed"] is True
    assert "ip_flagged" not in body


@pytest.mark.asyncio
@patch("singulr.api.verify.allow_verify_request")
async def test_precheck_honors_trusted_proxy_for_client_ip(
    mock_allow: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """X-Forwarded-For is used only when the direct peer is a trusted proxy."""
    mock_allow.return_value = True
    # A guessed link: only requests without a valid one are limited by address.
    body = {"token": "guessed", "visitor_id": "visitor-proxy"}
    headers = {"X-Forwarded-For": "203.0.113.55"}

    with patch("singulr.api.verify.get_settings") as mock_settings:
        mock_settings.return_value.verify_rate_limit_per_minute = 30
        mock_settings.return_value.verify_precheck_per_token_per_minute = 100
        mock_settings.return_value.trusted_proxy_ip_list = []
        await api_client.post("/api/verify/precheck", json=body, headers=headers)

    assert mock_allow.call_args.args[0] == "127.0.0.1"

    mock_allow.reset_mock()
    with patch("singulr.api.verify.get_settings") as mock_settings:
        mock_settings.return_value.verify_rate_limit_per_minute = 30
        mock_settings.return_value.verify_precheck_per_token_per_minute = 100
        mock_settings.return_value.trusted_proxy_ip_list = ["127.0.0.1"]
        await api_client.post("/api/verify/precheck", json=body, headers=headers)

    assert mock_allow.call_args.args[0] == "203.0.113.55"


@pytest.mark.asyncio
async def test_submit_rejects_invalid_challenge(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Submit without valid challenge proof is rejected."""
    token = await create_token(db_session, telegram_user_id=224, channel_id=42)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(token, challenge_proof="not-valid"),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "challenge_invalid"


@pytest.mark.asyncio
async def test_precheck_rejects_visitor_id_change_after_bind(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Second precheck with a different visitor_id is rejected."""
    token = await create_token(db_session, telegram_user_id=225, channel_id=42)

    first = await api_client.post(
        "/api/verify/precheck",
        json={"token": token, "visitor_id": "visitor-first"},
    )
    assert first.status_code == 200

    second = await api_client.post(
        "/api/verify/precheck",
        json={"token": token, "visitor_id": "visitor-second"},
    )

    assert second.status_code == 400
    assert second.json()["detail"] == "visitor_id_mismatch"


@pytest.mark.asyncio
async def test_precheck_allows_fallback_to_fingerprint_visitor_upgrade(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Precheck may upgrade from fallback fb_ visitor id to FingerprintJS id."""
    token = await create_token(db_session, telegram_user_id=226, channel_id=42)

    first = await api_client.post(
        "/api/verify/precheck",
        json={"token": token, "visitor_id": "fb_12345"},
    )
    assert first.status_code == 200

    second = await api_client.post(
        "/api/verify/precheck",
        json={"token": token, "visitor_id": "fingerprint-real-id"},
    )

    assert second.status_code == 200


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_visitor_id_mismatch_forces_pending(
    mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Submit with visitor_id different from bound token value forces pending."""
    token = await create_token(db_session, telegram_user_id=227, channel_id=42)
    proof = await challenge_proof_for(
        api_client,
        token,
        visitor_id="visitor-submit",
        session=db_session,
        bound_visitor_id="visitor-bound",
    )

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(
            token,
            challenge_proof=proof,
            visitor_id="visitor-submit",
        ),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "pending"
    mock_notify.assert_awaited_once()
    notify_payload = mock_notify.await_args.args[0]
    assert "visitor_id_mismatch" in notify_payload.get("risk_factors", [])


def _uniform_keystrokes(count: int = 20, flight: float = 50.0) -> list[dict]:
    return [
        {"key": "a", "down": i * flight, "up": i * flight + 40, "flight": flight}
        for i in range(count)
    ]


def _fast_keystrokes(count: int = 20) -> list[dict]:
    return [
        {"key": "a", "down": i * 10, "up": i * 10 + 8, "flight": 10}
        for i in range(count)
    ]


@pytest.mark.asyncio
async def test_submit_rejects_too_many_keystrokes(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Submit rejects payloads exceeding the keystroke event cap."""
    token = await create_token(db_session, telegram_user_id=228, channel_id=42)
    proof = await challenge_proof_for(api_client, token)
    oversized = [{"key": "a", "down": 0, "up": 1, "flight": 0}] * 501

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(token, challenge_proof=proof, keystrokes=oversized),
    )

    assert response.status_code == 422


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_flags_synthetic_keystroke_rhythm(
    mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Uniform keystroke rhythm is held as synthetic (R9c)."""
    token = await create_token(db_session, telegram_user_id=229, channel_id=42)
    proof = await challenge_proof_for(api_client, token)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(
            token,
            challenge_proof=proof,
            keystrokes=_uniform_keystrokes(),
        ),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "pending"
    mock_notify.assert_awaited_once()
    notify_payload = mock_notify.await_args.args[0]
    assert notify_payload["decision"] == "pending"
    assert "synthetic_keystroke" in notify_payload.get("risk_factors", [])


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_flags_too_fast_typing(
    mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Very fast typing sessions are held."""
    token = await create_token(db_session, telegram_user_id=230, channel_id=42)
    proof = await challenge_proof_for(api_client, token)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(
            token,
            challenge_proof=proof,
            keystrokes=_fast_keystrokes(),
        ),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "pending"
    mock_notify.assert_awaited_once()
    notify_payload = mock_notify.await_args.args[0]
    assert notify_payload["decision"] == "pending"
    assert "too_fast_verify" in notify_payload.get("risk_factors", [])


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_rejects_reused_token(
    _mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Second submit with the same token returns link_used (410)."""
    token = await create_token(db_session, telegram_user_id=223, channel_id=42)
    proof = await challenge_proof_for(api_client, token)

    first = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(token, challenge_proof=proof),
    )
    assert first.status_code == 200

    second = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(token, challenge_proof=proof),
    )
    assert second.status_code == 410
    detail = second.json()["detail"]
    assert detail["code"] == "link_used"
    assert detail["channel_title"] == "the chat"


@pytest.mark.asyncio
async def test_submit_rejects_when_privacy_not_accepted(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Submit returns 400 when privacy checkbox is not accepted."""
    token = await create_token(db_session, telegram_user_id=224, channel_id=42)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(
            token,
            challenge_proof="unused",
            privacy_accepted=False,
        ),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "privacy_required"


@pytest.mark.asyncio
async def test_precheck_returns_410_for_expired_token(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Precheck rejects expired verification tokens."""
    token = await create_token(db_session, telegram_user_id=225, channel_id=42)
    row = await db_session.scalar(
        select(VerificationToken).where(VerificationToken.token == token)
    )
    assert row is not None
    row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.commit()

    response = await api_client.post(
        "/api/verify/precheck",
        json={"token": token, "visitor_id": _VISITOR_ID, "request_id": "req-1"},
    )

    assert response.status_code == 410
    detail = response.json()["detail"]
    assert detail["code"] == "link_expired"
    assert detail["channel_title"] == "the chat"


@pytest.mark.asyncio
async def test_precheck_returns_channel_context_for_used_token(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Used tokens return expired payload with channel title and, for a member, deep link."""
    bot = MagicMock()
    bot.bot.get_chat = AsyncMock(return_value=MagicMock(username=None))
    bot.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="member"))
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: bot)
    token = await create_token(
        db_session,
        telegram_user_id=226,
        channel_id=-1004328894858,
        join_channel_title="Singulr-test-main",
    )
    row = await db_session.scalar(
        select(VerificationToken).where(VerificationToken.token == token)
    )
    assert row is not None
    row.used = True
    await db_session.commit()

    response = await api_client.post(
        "/api/verify/precheck",
        json={"token": token, "visitor_id": _VISITOR_ID, "request_id": "req-used"},
    )

    assert response.status_code == 410
    detail = response.json()["detail"]
    assert detail["code"] == "link_used"
    assert detail["channel_title"] == "Singulr-test-main"
    assert detail["channel_url"] == "https://t.me/c/4328894858"


@pytest.mark.asyncio
async def test_submit_rejects_wrong_sentence(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Submit rejects when typed text does not match the verification sentence."""
    token = await create_token(db_session, telegram_user_id=222, channel_id=42)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(
            token,
            challenge_proof="unused",
            typed_text="I am definitely not reading the rules.",
        ),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "sentence_mismatch"


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_approves_clean_user(
    mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Submit approves a user with no ban signals."""
    token = await create_token(db_session, telegram_user_id=333, channel_id=99)
    proof = await challenge_proof_for(api_client, token)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(token, challenge_proof=proof),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "approve"
    mock_notify.assert_awaited_once()
    notify_payload = mock_notify.await_args.args[0]
    assert notify_payload["telegram_user_id"] == 333
    assert notify_payload["channel_id"] == 99


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_verification_sessions_stamped_with_fingerprint(
    _mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Precheck and submit both log the attempt with the device fingerprint."""
    from singulr.models import IPSession

    token = await create_token(db_session, telegram_user_id=336, channel_id=42)
    proof = await challenge_proof_for(api_client, token)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(token, challenge_proof=proof),
    )

    assert response.status_code == 200
    sessions = (
        await db_session.scalars(
            select(IPSession).where(IPSession.telegram_user_id == 336)
        )
    ).all()
    assert len(sessions) >= 2  # opened (precheck) + decision (submit)
    assert all(s.fingerprint_hash for s in sessions)
    assert all(s.shared is True for s in sessions)


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_stamps_profile_with_token_channel(
    _mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Approved verification records which channel the profile was verified for."""
    token = await create_token(
        db_session,
        telegram_user_id=334,
        channel_id=-1002000000111,
        join_username="known_handle",
        join_display_name="Known Person",
    )
    proof = await challenge_proof_for(api_client, token)
    body = _submit_body(token, challenge_proof=proof)
    body["fingerprint_confidence"] = 0.83

    response = await api_client.post(
        "/api/verify/submit",
        json=body,
    )

    assert response.status_code == 200
    assert response.json()["decision"] == "approve"
    profile = await db_session.scalar(
        select(Profile).where(Profile.telegram_user_id == 334)
    )
    assert profile is not None
    assert profile.channel_id == -1002000000111
    assert profile.username_snapshot == "known_handle"
    assert profile.display_name_snapshot == "Known Person"
    assert profile.fingerprint_confidence == pytest.approx(0.83)


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_assigns_identity_to_profile(
    _mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Approved verification clusters the profile under an internal identity."""
    token = await create_token(db_session, telegram_user_id=337, channel_id=42)
    proof = await challenge_proof_for(api_client, token)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(token, challenge_proof=proof),
    )

    assert response.status_code == 200
    assert response.json()["decision"] == "approve"
    profile = await db_session.scalar(
        select(Profile).where(Profile.telegram_user_id == 337)
    )
    assert profile is not None
    await db_session.refresh(profile)
    assert profile.identity_id


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_reverify_updates_legacy_profile_channel(
    _mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-verification backfills channel_id on profiles created before channel scoping."""
    monkeypatch.setenv("CHANNEL_ID", "-1002000000222")
    get_settings.cache_clear()
    db_session.add(
        Profile(
            telegram_user_id=335,
            fingerprint_hash="0x" + "ab" * 32,
            keystroke_profile={},
            device_type="desktop",
        )
    )
    await db_session.commit()

    token = await create_token(db_session, telegram_user_id=335, channel_id=-1002000000222)
    proof = await challenge_proof_for(api_client, token)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(token, challenge_proof=proof),
    )

    assert response.status_code == 200
    profile = await db_session.scalar(
        select(Profile).where(Profile.telegram_user_id == 335)
    )
    assert profile is not None
    await db_session.refresh(profile)
    assert profile.channel_id == -1002000000222
    get_settings.cache_clear()


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_accepts_env_flags(
    mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Submit accepts env_flags and approves when signals are clean."""
    token = await create_token(db_session, telegram_user_id=444, channel_id=99)
    proof = await challenge_proof_for(api_client, token)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(
            token,
            challenge_proof=proof,
            env_flags={"webdriver": False, "headless_ua": False},
        ),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "approve"
    mock_notify.assert_awaited_once()


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_flags_env_anomaly_when_webdriver(
    mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Submit holds and records env_anomaly when navigator.webdriver is reported."""
    token = await create_token(db_session, telegram_user_id=555, channel_id=99)
    proof = await challenge_proof_for(api_client, token)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(
            token,
            challenge_proof=proof,
            env_flags={"webdriver": True, "headless_ua": False},
        ),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "pending"
    mock_notify.assert_awaited_once()
    notify_payload = mock_notify.await_args.args[0]
    assert notify_payload["decision"] == "pending"
    assert any("env_anomaly" in factor for factor in notify_payload["risk_factors"])


@pytest.mark.asyncio
@patch("singulr.api.verify.check_known_bad", new_callable=AsyncMock)
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_returns_pending_with_channel_policy(
    mock_notify: AsyncMock,
    mock_check: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Submit maps PENDING matching result to pending bot payload with security_preset."""
    mock_check.return_value = MatchResult(
        Decision.PENDING,
        "Possible ban evasion — keystroke_similarity",
        ["keystroke_similarity:0.87"],
        matched_ban_id=5,
    )
    token = await create_token(db_session, telegram_user_id=900, channel_id=42)
    proof = await challenge_proof_for(
        api_client, token, session=db_session
    )

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(token, challenge_proof=proof),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "pending"
    mock_check.assert_awaited_once()
    assert mock_check.await_args.kwargs["channel_id"] == 42
    assert mock_check.await_args.kwargs["policy"].security_preset == "balanced"
    mock_notify.assert_awaited_once()
    notify_payload = mock_notify.await_args.args[0]
    assert notify_payload["decision"] == "pending"
    assert notify_payload["security_preset"] == "balanced"
    assert notify_payload["matched_ban_id"] == 5


@pytest.mark.asyncio
@patch("singulr.api.verify.check_known_bad", new_callable=AsyncMock)
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_block_ban_evasion_auto_deny_not_pending(
    mock_notify: AsyncMock,
    mock_check: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Submit maps BLOCK ban-evasion to block bot payload, not pending."""
    mock_check.return_value = MatchResult(
        Decision.BLOCK,
        "Ban evasion — high keystroke similarity",
        ["keystroke_similarity:0.95"],
        matched_ban_id=3,
    )
    token = await create_token(db_session, telegram_user_id=901, channel_id=42)
    proof = await challenge_proof_for(
        api_client, token, session=db_session
    )

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(token, challenge_proof=proof),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "block"
    assert body["decision"] != "pending"
    mock_notify.assert_awaited_once()
    notify_payload = mock_notify.await_args.args[0]
    assert notify_payload["decision"] == "block"
    assert notify_payload["security_preset"] == "balanced"


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_approves_when_chain_unavailable_with_admin_note(
    mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Chain RPC failure does not hold a clean user; admins get the warning factor."""
    chain = MagicMock()
    chain.is_banned = AsyncMock(side_effect=ChainUnavailableError("rpc down"))
    chain.get_reputation = AsyncMock()
    chain.register_fingerprint = AsyncMock(return_value=None)

    token = await create_token(db_session, telegram_user_id=902, channel_id=42)
    proof = await challenge_proof_for(api_client, token, session=db_session)

    with patch("singulr.api.verify._chain", chain):
        response = await api_client.post(
            "/api/verify/submit",
            json=_submit_body(token, challenge_proof=proof),
        )

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "approve"
    mock_notify.assert_awaited_once()
    notify_payload = mock_notify.await_args.args[0]
    assert notify_payload["decision"] == "approve"
    assert "chain_unavailable" in notify_payload.get("risk_factors", [])


@pytest.mark.asyncio
@patch("singulr.api.verify._chain.register_fingerprint", new_callable=AsyncMock)
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_approve_registers_fingerprint_on_chain(
    mock_notify: AsyncMock,
    mock_register: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Approve path registers fingerprint when network registry is enabled."""
    token = await create_token(db_session, telegram_user_id=1001, channel_id=42)
    proof = await challenge_proof_for(api_client, token)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(token, challenge_proof=proof),
    )

    assert response.status_code == 200
    assert response.json()["decision"] == "approve"
    mock_register.assert_awaited_once()
    fingerprint_arg = mock_register.await_args.args[0]
    assert fingerprint_arg.startswith("0x")
    mock_notify.assert_awaited_once()


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_without_typing(
    mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Submit approves a user with no ban signals."""
    token = await create_token(db_session, telegram_user_id=333, channel_id=99)
    proof = await challenge_proof_for(api_client, token)

    response = await api_client.post(
        "/api/verify/submit",
        json={k: v for k, v in _submit_body(token, challenge_proof=proof).items()
              if k not in {"typed_text", "keystrokes", "capture_method", "error_count", "wpm"}},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == "approve"
    mock_notify.assert_awaited_once()
    notify_payload = mock_notify.await_args.args[0]
    assert notify_payload["telegram_user_id"] == 333
    assert notify_payload["channel_id"] == 99
