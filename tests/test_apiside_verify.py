"""Verify API outcomes: admission, holds, precheck denial, id mismatch, bad input."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import VERIFICATION_SENTENCE
from singulr.models import Ban, Profile, VerificationToken
from singulr.services.hashing import hash_device_token, hash_fingerprint
from singulr.services.matching import Decision, MatchResult
from singulr.services.tokens import create_token
from verify_helpers import challenge_proof_for

_VISITOR = "visitor-apiside"
_DEVICE_TOKEN = "apiside-device-token-0001"
_EVENTS = [
    {"key": "a", "down": i * 500, "up": i * 500 + 80, "flight": 100 + i * 37}
    for i in range(10)
]


def _body(token: str, proof: str, **overrides: object) -> dict:
    """Submit payload as the real page sends it."""
    body: dict = {
        "token": token,
        "visitor_id": _VISITOR,
        "device_token": _DEVICE_TOKEN,
        "device_type": "desktop",
        "typed_text": VERIFICATION_SENTENCE,
        "keystrokes": _EVENTS,
        "privacy_accepted": True,
        "env_flags": {"webdriver": False, "headless_ua": False},
        "challenge_proof": proof,
    }
    body.update(overrides)
    return body


async def _submit(
    client: httpx.AsyncClient,
    session: AsyncSession,
    user_id: int,
    **overrides: object,
) -> httpx.Response:
    """Issue a token and submit it with a bound challenge."""
    token = await create_token(session, telegram_user_id=user_id, channel_id=42)
    proof = await challenge_proof_for(client, token, visitor_id=_VISITOR, session=session)
    return await client.post("/api/verify/submit", json=_body(token, proof, **overrides))


async def _profiles(session: AsyncSession, user_id: int) -> list[Profile]:
    rows = await session.scalars(
        select(Profile)
        .where(Profile.telegram_user_id == user_id)
        .execution_options(populate_existing=True)
    )
    return list(rows.all())


async def _bans(session: AsyncSession, user_id: int) -> list[Ban]:
    rows = await session.scalars(select(Ban).where(Ban.telegram_user_id == user_id))
    return list(rows.all())


@pytest_asyncio.fixture
async def lenient_client(
    api_client: httpx.AsyncClient,
) -> AsyncGenerator[httpx.AsyncClient, None]:
    """Client that reports an unhandled server error as a 500 response."""
    from singulr.main import app

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# --- FLAG is an admission ---


@pytest.mark.asyncio
@pytest.mark.parametrize(("bot_says", "page_says"), [("flag", "approve"), ("pending", "pending")])
@patch("singulr.api.verify._chain.register_fingerprint", new_callable=AsyncMock)
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
@patch("singulr.api.verify.check_known_bad", new_callable=AsyncMock)
async def test_flag_is_registered_and_notified_as_flag(
    mock_check: AsyncMock,
    mock_notify: AsyncMock,
    mock_register: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    bot_says: str,
    page_says: str,
) -> None:
    mock_check.return_value = MatchResult(Decision.FLAG, "Elevated risk", ["ip_hash_match"])
    mock_notify.return_value = bot_says

    response = await _submit(api_client, db_session, 6001)

    assert response.json() == {"decision": page_says}
    [profile] = await _profiles(db_session, 6001)
    assert profile.status == "approved"
    assert profile.identity_id
    mock_register.assert_awaited_once()
    mock_notify.assert_awaited_once()
    payload = mock_notify.await_args.args[0]
    assert payload["decision"] == "flag"
    assert payload["reason"] == "Elevated risk"
    assert payload["risk_factors"] == ["ip_hash_match"]


# --- a held user's evidence is kept ---


@pytest.mark.asyncio
@patch("singulr.api.verify._chain.register_fingerprint", new_callable=AsyncMock)
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
@patch("singulr.api.verify.check_known_bad", new_callable=AsyncMock)
async def test_pending_stores_held_profile_before_notifying(
    mock_check: AsyncMock,
    mock_notify: AsyncMock,
    mock_register: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    mock_check.return_value = MatchResult(Decision.PENDING, "Review", ["x"])
    seen_at_notify: list[str] = []

    async def _record(_payload: dict) -> str:
        seen_at_notify.extend(p.status for p in await _profiles(db_session, 6002))
        return "pending"

    mock_notify.side_effect = _record

    response = await _submit(api_client, db_session, 6002, fingerprint_confidence=0.6)

    assert response.json() == {"decision": "pending"}
    assert seen_at_notify == ["held"]
    [profile] = await _profiles(db_session, 6002)
    assert profile.fingerprint_hash == hash_fingerprint(_VISITOR)
    assert profile.device_token_hash == hash_device_token(_DEVICE_TOKEN)
    assert profile.keystroke_profile["keystroke_count"] == len(_EVENTS)
    assert profile.device_type == "desktop"
    assert profile.ip_hash
    assert profile.fingerprint_confidence == pytest.approx(0.6)
    assert profile.channel_id == 42
    mock_register.assert_not_awaited()


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
@patch("singulr.api.verify.check_known_bad", new_callable=AsyncMock)
async def test_pending_does_not_overwrite_approved_profile(
    mock_check: AsyncMock,
    _mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    mock_check.return_value = MatchResult(Decision.PENDING, "Review", ["x"])
    db_session.add(
        Profile(
            telegram_user_id=6003,
            fingerprint_hash="0x" + "cd" * 32,
            keystroke_profile={},
            device_type="desktop",
            status="approved",
        )
    )
    await db_session.commit()

    await _submit(api_client, db_session, 6003)

    [profile] = await _profiles(db_session, 6003)
    assert profile.status == "approved"
    assert profile.fingerprint_hash == "0x" + "cd" * 32


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
@patch("singulr.api.verify.check_known_bad", new_callable=AsyncMock)
async def test_later_admission_promotes_held_profile(
    mock_check: AsyncMock,
    _mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    mock_check.return_value = MatchResult(Decision.PENDING, "Review", ["x"])
    await _submit(api_client, db_session, 6004)
    mock_check.return_value = MatchResult(Decision.APPROVE, "Clean", [])

    await _submit(api_client, db_session, 6004)

    [profile] = await _profiles(db_session, 6004)
    assert profile.status == "approved"


# --- precheck denies like submit denies ---


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_precheck_block_spends_link_bans_and_notifies_once(
    mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    db_session.add(
        Ban(
            telegram_user_id=6005,
            fingerprint_hash="0x" + "a" * 64,
            reason="spam",
            channel_id=42,
        )
    )
    await db_session.commit()
    token = await create_token(db_session, telegram_user_id=6005, channel_id=42)
    request = {"token": token, "visitor_id": _VISITOR, "device_token": _DEVICE_TOKEN}

    first = await api_client.post("/api/verify/precheck", json=request)

    assert first.json() == {"allowed": False, "reason": "unavailable"}
    mock_notify.assert_awaited_once()
    payload = mock_notify.await_args.args[0]
    assert payload["decision"] == "block"
    assert payload["reason"] == "Known banned user ID"
    assert payload["risk_factors"] == ["exact_user_id_match"]
    row = await db_session.scalar(
        select(VerificationToken)
        .where(VerificationToken.token == token)
        .execution_options(populate_existing=True)
    )
    assert row.used is True
    bans = await _bans(db_session, 6005)
    assert len(bans) == 2
    new_ban = next(b for b in bans if b.fingerprint_hash == hash_fingerprint(_VISITOR))
    assert new_ban.device_token_hash == hash_device_token(_DEVICE_TOKEN)

    second = await api_client.post("/api/verify/precheck", json=request)

    assert second.status_code == 410
    mock_notify.assert_awaited_once()
    assert len(await _bans(db_session, 6005)) == 2


# --- both visitor ids are checked ---


async def _submit_swapped(
    client: httpx.AsyncClient, session: AsyncSession, user_id: int
) -> httpx.Response:
    token = await create_token(session, telegram_user_id=user_id, channel_id=42)
    proof = await challenge_proof_for(
        client,
        token,
        visitor_id=_VISITOR,
        session=session,
        bound_visitor_id="visitor-bound",
    )
    return await client.post("/api/verify/submit", json=_body(token, proof))


@pytest.mark.asyncio
@pytest.mark.parametrize("banned_visitor", [_VISITOR, "visitor-bound"])
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_mismatch_with_either_id_banned_blocks(
    mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    banned_visitor: str,
) -> None:
    db_session.add(
        Ban(
            telegram_user_id=1,
            fingerprint_hash=hash_fingerprint(banned_visitor),
            reason="prior",
            channel_id=42,
        )
    )
    await db_session.commit()

    response = await _submit_swapped(api_client, db_session, 6006)

    assert response.json() == {"decision": "block"}
    assert mock_notify.await_args.args[0]["risk_factors"] == ["exact_fingerprint_match"]


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
@patch("singulr.api.verify.check_known_bad", new_callable=AsyncMock)
async def test_mismatch_holds_with_the_more_severe_result(
    mock_check: AsyncMock,
    mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    mock_check.side_effect = [
        MatchResult(Decision.APPROVE, "Clean", []),
        MatchResult(Decision.FLAG, "Elevated risk", ["ip_hash_match"]),
    ]

    response = await _submit_swapped(api_client, db_session, 6007)

    assert response.json() == {"decision": "pending"}
    checked = {call.kwargs["fingerprint_hash"] for call in mock_check.await_args_list}
    assert checked == {hash_fingerprint(_VISITOR), hash_fingerprint("visitor-bound")}
    payload = mock_notify.await_args.args[0]
    assert payload["decision"] == "pending"
    assert payload["risk_factors"] == ["ip_hash_match", "visitor_id_mismatch"]


# --- telemetry the real page always sends ---


@pytest.mark.asyncio
async def test_submit_requires_env_flags(
    api_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    token = await create_token(db_session, telegram_user_id=6008, channel_id=42)
    body = _body(token, "unused")
    del body["env_flags"]

    response = await api_client.post("/api/verify/submit", json=body)

    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("keystrokes", [[], [{}], [{"key": "a"}]])
async def test_submit_without_typing_events_is_refused(
    api_client: httpx.AsyncClient, db_session: AsyncSession, keystrokes: list
) -> None:
    response = await _submit(api_client, db_session, 6009, keystrokes=keystrokes)

    assert response.status_code == 400
    assert response.json()["detail"] == "typing_required"


@pytest.mark.asyncio
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_submit_accepts_a_single_typing_event(
    _mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    response = await _submit(
        api_client,
        db_session,
        6010,
        capture_method="input_timing",
        keystrokes=[{"key": "input", "down": 0, "up": 0, "flight": 0}],
    )

    assert response.status_code == 200


# --- client values pass through unchanged ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("confidence", "device_type", "capture_method"),
    [(0.01, "mobile", "input_timing"), (1.0, "desktop", "key_events")],
)
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
@patch("singulr.api.verify.check_known_bad", new_callable=AsyncMock)
async def test_client_values_are_passed_through_and_never_soften_a_block(
    mock_check: AsyncMock,
    mock_notify: AsyncMock,
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    confidence: float,
    device_type: str,
    capture_method: str,
) -> None:
    mock_check.return_value = MatchResult(Decision.BLOCK, "Known banned user ID", ["x"])

    response = await _submit(
        api_client,
        db_session,
        6011,
        fingerprint_confidence=confidence,
        device_type=device_type,
        capture_method=capture_method,
    )

    assert response.json() == {"decision": "block"}
    kwargs = mock_check.await_args.kwargs
    assert kwargs["fingerprint_confidence"] == confidence
    assert kwargs["env_flags"]["device_type"] == device_type
    assert kwargs["keystroke_profile"]["device_type"] == device_type
    assert kwargs["keystroke_profile"]["capture_method"] == capture_method
    assert mock_notify.await_args.args[0]["decision"] == "block"


# --- oversize and malformed input ---

_MALFORMED = {
    "ten_thousand_events": {"keystrokes": _EVENTS * 1000},
    "megabyte_text": {"typed_text": "a" * 1_000_000},
    "event_not_object": {"keystrokes": ["a", 1]},
    "text_times": {"keystrokes": [{"down": "x", "up": "y", "flight": "z"}]},
    "object_time": {"keystrokes": [{"down": {}, "up": 1, "flight": 0}]},
    "huge_int_time": {"keystrokes": [{"down": 0, "up": 10**400, "flight": 10**400}]},
    "nan_time": {"keystrokes": [{"down": 0, "up": float("nan"), "flight": 0}]},
    "negative_wpm": {"wpm": -5},
    "huge_wpm": {"wpm": 1e308},
    "infinite_wpm": {"wpm": float("inf")},
    "nan_confidence": {"fingerprint_confidence": float("nan")},
    "surrogate_visitor": {"visitor_id": "\ud800"},
    "surrogate_token": {"token": "\ud800"},
    "surrogate_proof": {"challenge_proof": "\ud800"},
    "non_ascii_proof": {"challenge_proof": "\u00e9"},
    "surrogate_request_id": {"request_id": "\ud800"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_MALFORMED))
async def test_malformed_submit_is_a_4xx(
    lenient_client: httpx.AsyncClient, db_session: AsyncSession, name: str
) -> None:
    token = await create_token(db_session, telegram_user_id=6012, channel_id=42)
    proof = await challenge_proof_for(
        lenient_client, token, visitor_id=_VISITOR, session=db_session
    )
    body = _body(token, proof)
    body.update(_MALFORMED[name])

    response = await lenient_client.post(
        "/api/verify/submit",
        content=json.dumps(body),
        headers={"Content-Type": "application/json"},
    )

    assert 400 <= response.status_code < 500, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["token", "visitor_id", "device_type", "typed_text", "keystrokes"])
async def test_missing_field_is_a_4xx(
    lenient_client: httpx.AsyncClient, field: str
) -> None:
    body = _body("t", "p", wpm=float("nan"))
    del body[field]

    response = await lenient_client.post(
        "/api/verify/submit",
        content=json.dumps(body),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [{"device_token": "bad token <>\u00e9\ud800padpadpad"}, {"error_count": 10**400}],
)
@patch("singulr.api.verify._notify_bot", new_callable=AsyncMock)
async def test_odd_but_tolerated_values_do_not_500(
    _mock_notify: AsyncMock,
    lenient_client: httpx.AsyncClient,
    db_session: AsyncSession,
    overrides: dict,
) -> None:
    token = await create_token(db_session, telegram_user_id=6013, channel_id=42)
    proof = await challenge_proof_for(
        lenient_client, token, visitor_id=_VISITOR, session=db_session
    )

    response = await lenient_client.post(
        "/api/verify/submit",
        content=json.dumps(_body(token, proof, **overrides)),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code < 500, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides", [{"visitor_id": "\ud800"}, {"token": "\ud800"}, {"request_id": "\ud800"}]
)
async def test_malformed_precheck_is_a_4xx(
    lenient_client: httpx.AsyncClient, db_session: AsyncSession, overrides: dict
) -> None:
    token = await create_token(db_session, telegram_user_id=6014, channel_id=42)
    body = {"token": token, "visitor_id": _VISITOR, **overrides}

    response = await lenient_client.post(
        "/api/verify/precheck",
        content=json.dumps(body),
        headers={"Content-Type": "application/json"},
    )

    assert 400 <= response.status_code < 500, response.text


# --- the link survives a page reload ---


@pytest.mark.asyncio
async def test_reload_after_fingerprint_bind_is_accepted(
    api_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """The page precheck is always fb_ first, then the FingerprintJS id."""
    token = await create_token(db_session, telegram_user_id=6015, channel_id=42)

    for visitor in ("fb_123", "real-fingerprint", "fb_123", "real-fingerprint"):
        response = await api_client.post(
            "/api/verify/precheck", json={"token": token, "visitor_id": visitor}
        )
        assert response.status_code == 200, f"{visitor}: {response.text}"

    row = await db_session.scalar(
        select(VerificationToken).where(VerificationToken.token == token)
    )
    assert row.bound_visitor_id == "real-fingerprint"
