"""IPv6 networks, the server's typing clock, key-down gaps, reloads and chat scope."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from singulr.config import VERIFICATION_SENTENCE, get_settings
from singulr.db import Base, _apply_schema_patches, get_session
from singulr.models import Ban, IPSession, Profile, StylometryProfile, VerificationToken
from singulr.services.hashing import hash_fingerprint, hash_ip, legacy_ip_hash
from singulr.services.identity import find_linked_members
from singulr.services.stylometry import extract_features, merge_feature_vectors
from singulr.services.tokens import create_token
from singulr.services.watcher import _corroborated_ban, find_watcher_matches
from tests.verify_helpers import challenge_proof_for

CHANNEL_A = -100111
CHANNEL_B = -100222
TRUSTED = -100333
REAL_ID = "realvisitor0001"
FALLBACK_ID = "fb_12345"
V6 = "2001:db8:1:2:aaaa:bbbb:cccc:dddd"
V6_SAME_NETWORK = "2001:db8:1:2:1111:2222:3333:4444"
INDEX = "ix_profiles_rhythm_pool"


@pytest.fixture
def settings_env(monkeypatch):
    """Set environment settings for one test."""

    def apply(**values: str | None) -> None:
        for name, value in values.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        get_settings.cache_clear()

    get_settings.cache_clear()
    yield apply
    monkeypatch.undo()
    get_settings.cache_clear()


def _sha(value: str) -> str:
    return "0x" + hashlib.sha256(value.encode()).hexdigest()


def _events(gaps: list[float] | None = None, *, flights: list[float] | None = None) -> list[dict]:
    """Key events with human-looking gaps unless the caller gives them."""
    gaps = gaps or [120 + 17 * ((i * 7) % 11) for i in range(40)]
    events, down = [], 0.0
    for index, gap in enumerate([0.0, *gaps]):
        down += gap
        flight = flights[index] if flights else (max(0.0, gap - 70) if index else 0.0)
        events.append({"key": "a", "down": down, "up": down + 70, "flight": flight})
    return events


def _body(token: str, proof: str, *, visitor_id: str = REAL_ID, events=None) -> dict:
    return {
        "token": token,
        "visitor_id": visitor_id,
        "device_type": "desktop",
        "typed_text": VERIFICATION_SENTENCE,
        "keystrokes": _events() if events is None else events,
        "privacy_accepted": True,
        "env_flags": {"plugins_count": 3, "languages_count": 2},
        "challenge_proof": proof,
    }


async def _token(db: AsyncSession, user: int = 700) -> str:
    return await create_token(
        db,
        telegram_user_id=user,
        channel_id=CHANNEL_A,
        join_username="joiner",
        join_display_name="Alex Morgan",
        join_has_profile_photo=True,
    )


async def _precheck(client, token: str, visitor_id: str = REAL_ID, address: str | None = None):
    headers = {"X-Forwarded-For": address} if address else {}
    return await client.post(
        "/api/verify/precheck",
        json={"token": token, "visitor_id": visitor_id},
        headers=headers,
    )


async def _verify(client, db, *, events=None, user: int = 700) -> httpx.Response:
    token = await _token(db, user)
    proof = await challenge_proof_for(client, token, visitor_id=REAL_ID)
    return await client.post("/api/verify/submit", json=_body(token, proof, events=events))


def _ban(**values) -> Ban:
    return Ban(
        **{
            "telegram_user_id": 9001,
            "channel_id": CHANNEL_A,
            "fingerprint_hash": hash_fingerprint("someone-else"),
            "reason": "banned",
        }
        | values
    )


# --- 1. IPv6 networks ---------------------------------------------------------


def test_addresses_are_normalized_before_hashing() -> None:
    assert hash_ip("203.0.113.7") == _sha("203.0.113.7")
    assert hash_ip("::ffff:203.0.113.7") == hash_ip("203.0.113.7")
    assert hash_ip(V6) == hash_ip(V6_SAME_NETWORK) == _sha("2001:db8:1:2::/64")
    assert hash_ip(V6) != hash_ip("2001:db8:1:3::1")
    assert hash_ip("testclient") == _sha("testclient")


def test_only_an_ipv6_client_has_an_older_hash() -> None:
    assert legacy_ip_hash(V6) == _sha(V6)
    assert legacy_ip_hash("::ffff:203.0.113.7") == _sha("::ffff:203.0.113.7")
    assert legacy_ip_hash("203.0.113.7") is None
    assert legacy_ip_hash("testclient") is None


@pytest.mark.parametrize(
    ("stored", "client_address"),
    [(_sha(V6), V6), (hash_ip(V6), V6_SAME_NETWORK)],
    ids=["ban-recorded-before", "other-half-of-the-network"],
)
async def test_fingerprint_and_ipv6_address_of_a_ban_deny(
    api_client, db_session, settings_env, stored, client_address
) -> None:
    settings_env(TRUSTED_PROXY_IPS="127.0.0.1")
    db_session.add(_ban(fingerprint_hash=hash_fingerprint(REAL_ID), ip_hash=stored))
    await db_session.commit()

    response = await _precheck(api_client, await _token(db_session), address=client_address)

    assert response.json()["allowed"] is False


async def test_a_ban_recorded_before_still_matches_by_address_alone(
    api_client, db_session, settings_env
) -> None:
    settings_env(TRUSTED_PROXY_IPS="127.0.0.1")
    db_session.add(_ban(ip_hash=_sha(V6)))
    await db_session.commit()
    token = await _token(db_session)
    headers = {"X-Forwarded-For": V6}
    pre = await _precheck(api_client, token, address=V6)
    proof = await _proof(pre, token, REAL_ID)

    response = await api_client.post(
        "/api/verify/submit", json=_body(token, proof), headers=headers
    )

    # R5: a recent ban's address is a note, which the API answers with "approve".
    assert response.status_code == 200, response.text
    session_row = (
        await db_session.scalars(select(IPSession).order_by(IPSession.id.desc()).limit(1))
    ).one()
    assert session_row.action == "flag"
    assert session_row.ip_hash == hash_ip(V6)


async def _proof(precheck_response: httpx.Response, token: str, visitor_id: str) -> str:
    from singulr.services.verify_session import compute_challenge_proof

    secret = precheck_response.json()["challenge_secret"]
    return compute_challenge_proof(secret, token=token, visitor_id=visitor_id)


# --- 2. the server's clock ----------------------------------------------------


async def test_a_submit_right_after_the_first_precheck_is_held(
    api_client, db_session, settings_env
) -> None:
    settings_env(MIN_VERIFY_ELAPSED_MS=None)
    assert get_settings().min_verify_elapsed_ms == 3000

    response = await _verify(api_client, db_session)

    assert response.json() == {"decision": "pending"}


async def test_no_typing_still_checks_server_time_consent_and_link_reuse(
    api_client, db_session, settings_env
) -> None:
    settings_env(MIN_VERIFY_ELAPSED_MS=None)
    token = await _token(db_session)
    pre = await _precheck(api_client, token)
    body = _body(token, await _proof(pre, token, REAL_ID))
    for field in ("keystrokes", "typed_text", "capture_method", "wpm", "error_count"):
        body.pop(field, None)
    url = "/api/verify/submit"
    refused = await api_client.post(url, json={**body, "privacy_accepted": False})
    assert refused.json()["detail"] == "privacy_required"
    invalid = await api_client.post(url, json={**body, "challenge_proof": "invalid"})
    assert invalid.json()["detail"] == "challenge_invalid"
    response = await api_client.post(url, json=body)
    assert response.json() == {"decision": "pending"}
    assert (await api_client.post(url, json=body)).status_code == 410


async def test_the_first_precheck_time_is_kept_and_counted(
    api_client, db_session, settings_env
) -> None:
    settings_env(MIN_VERIFY_ELAPSED_MS=None)
    token = await _token(db_session)
    await _precheck(api_client, token)
    row = await db_session.get(VerificationToken, token)
    assert row.first_precheck_at is not None
    earlier = datetime.now(UTC) - timedelta(seconds=10)
    row.first_precheck_at = earlier
    await db_session.commit()

    pre = await _precheck(api_client, token)
    await db_session.refresh(row)
    assert row.first_precheck_at.replace(tzinfo=UTC) == earlier
    response = await api_client.post(
        "/api/verify/submit", json=_body(token, await _proof(pre, token, REAL_ID))
    )

    assert response.json() == {"decision": "approve"}


async def test_a_token_without_a_precheck_time_is_not_flagged(
    api_client, db_session, settings_env
) -> None:
    settings_env(MIN_VERIFY_ELAPSED_MS=None)
    token = await _token(db_session)
    proof = await challenge_proof_for(api_client, token, visitor_id=REAL_ID, session=db_session)

    response = await api_client.post("/api/verify/submit", json=_body(token, proof))

    assert response.json() == {"decision": "approve"}


async def test_old_token_table_gains_the_precheck_time(tmp_path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("ALTER TABLE tokens DROP COLUMN first_precheck_at"))
        for _ in range(2):
            async with engine.begin() as conn:
                await _apply_schema_patches(conn)
        async with engine.connect() as conn:
            columns = (await conn.execute(text("PRAGMA table_info(tokens)"))).fetchall()
        assert "first_precheck_at" in {row[1] for row in columns}
    finally:
        await engine.dispose()


# --- 3. key-down gaps ---------------------------------------------------------


@pytest.mark.parametrize("with_flight", [True, False], ids=["noisy-flight", "no-flight"])
async def test_constant_key_down_gaps_are_held(api_client, db_session, with_flight) -> None:
    events = _events([150.0] * 40, flights=[float(10 + 13 * (i % 7)) for i in range(41)])
    if not with_flight:
        for event in events:
            del event["flight"]

    response = await _verify(api_client, db_session, events=events)

    assert response.json() == {"decision": "pending"}


async def test_constant_client_flights_are_still_held(api_client, db_session) -> None:
    events = _events(flights=[0.0, *[80.0] * 40])

    response = await _verify(api_client, db_session, events=events)

    assert response.json() == {"decision": "pending"}


async def test_several_characters_in_one_event_are_admitted(api_client, db_session) -> None:
    events, now = [], 0.0
    for index in range(25):
        gap = 0.0 if index == 0 else 200.0 + 90 * ((index * 5) % 7)
        now += gap
        events.append({"key": "input", "down": now, "up": now, "flight": gap})

    response = await _verify(api_client, db_session, events=events)

    assert response.json() == {"decision": "approve"}


@pytest.mark.parametrize(
    "change",
    [
        {"flight": -1.0},
        {"down": -1.0},
        {"up": -1.0},
        {"down": 500.0, "up": 400.0},
        {"down": 1.0, "up": 100_000.0},
    ],
    ids=["negative-flight", "negative-down", "negative-up", "up-before-down", "down-goes-back"],
)
async def test_impossible_timings_are_refused(api_client, db_session, change) -> None:
    events = _events()
    events[10] |= change

    response = await _verify(api_client, db_session, events=events)

    assert response.status_code == 422, response.text


# --- 4. reload with the fingerprint script blocked ----------------------------


async def _reload_blocked(client, db) -> httpx.Response:
    """A first visit with the real id, then a reload where only the fallback id is left."""
    token = await _token(db)
    for visitor_id in (FALLBACK_ID, REAL_ID, FALLBACK_ID):
        pre = await _precheck(client, token, visitor_id)
    assert pre.status_code == 200, pre.text
    if not pre.json()["allowed"]:
        return pre
    proof = await _proof(pre, token, FALLBACK_ID)
    return await client.post(
        "/api/verify/submit", json=_body(token, proof, visitor_id=FALLBACK_ID)
    )


@pytest.mark.parametrize("preset", ["balanced", "strict"])
async def test_a_reload_with_the_script_blocked_is_admitted(
    api_client, db_session, settings_env, preset
) -> None:
    settings_env(DEFAULT_SECURITY_PRESET=preset)

    response = await _reload_blocked(api_client, db_session)

    assert response.status_code == 200, response.text
    assert response.json() == {"decision": "approve"}
    profile = (await db_session.scalars(select(Profile))).one()
    assert profile.fingerprint_hash == hash_fingerprint(REAL_ID)


async def test_a_reload_still_checks_the_first_id_against_bans(api_client, db_session) -> None:
    token = await _token(db_session)
    await _precheck(api_client, token, REAL_ID)
    db_session.add(_ban(fingerprint_hash=hash_fingerprint(REAL_ID)))
    await db_session.commit()
    pre = await _precheck(api_client, token, FALLBACK_ID)
    proof = await _proof(pre, token, FALLBACK_ID)

    response = await api_client.post(
        "/api/verify/submit", json=_body(token, proof, visitor_id=FALLBACK_ID)
    )

    assert response.json() == {"decision": "pending"}


async def test_precheck_after_a_reload_checks_the_first_id(api_client, db_session) -> None:
    token = await _token(db_session)
    await _precheck(api_client, token, REAL_ID)
    db_session.add(
        _ban(fingerprint_hash=hash_fingerprint(REAL_ID), ip_hash=hash_ip("127.0.0.1"))
    )
    await db_session.commit()

    response = await _precheck(api_client, token, FALLBACK_ID)

    assert response.json()["allowed"] is False


# --- 5. chat scope in the watcher and linked members --------------------------

_MESSAGES = ["lol yeah", "nah idk", "whatever man", "yeah sure lol", "lol nah", "idk yeah"]


def _writer(user: int, messages: list[str]) -> StylometryProfile:
    vector = merge_feature_vectors([extract_features(message) for message in messages])
    return StylometryProfile(telegram_user_id=user, feature_vector=vector, message_count=6)


def _member(user: int, channel: int, **values) -> Profile:
    return Profile(
        **{
            "telegram_user_id": user,
            "channel_id": channel,
            "fingerprint_hash": hash_fingerprint(f"device-{user}"),
            "keystroke_profile": {},
            "device_type": "desktop",
        }
        | values
    )


async def _writers(db: AsyncSession, *, ban_channel: int, shared: bool) -> None:
    """Member 5000 of chat A writes like banned 9001; 25 others of chat A do not."""
    db.add(_ban(channel_id=ban_channel, shared=shared))
    db.add_all([_writer(9001, _MESSAGES), _writer(5000, _MESSAGES), _member(5000, CHANNEL_A)])
    for n in range(25):
        db.add_all([_writer(20_000 + n, ["word " * (60 + n)]), _member(20_000 + n, CHANNEL_A)])
    await db.commit()


@pytest.mark.parametrize("ban_channel", [0, TRUSTED], ids=["operator", "trusted"])
async def test_unshared_own_bans_reach_the_writing_watcher(
    db_session, settings_env, ban_channel
) -> None:
    settings_env(TRUSTED_CHANNEL_IDS=str(TRUSTED))
    await _writers(db_session, ban_channel=ban_channel, shared=False)

    matches = await find_watcher_matches(db_session)

    assert [(m["user_id"], m["channel_id"]) for m in matches] == [(5000, CHANNEL_A)]


@pytest.mark.parametrize("ban_channel", [0, TRUSTED], ids=["operator", "trusted"])
async def test_unshared_own_bans_corroborate_a_network_match(
    db_session, settings_env, ban_channel
) -> None:
    settings_env(TRUSTED_CHANNEL_IDS=str(TRUSTED))
    ban = _ban(channel_id=ban_channel, shared=False, device_token_hash=_sha("browser"))
    member = _member(5000, CHANNEL_A, device_token_hash=_sha("browser"))
    db_session.add_all([ban, member])
    await db_session.commit()

    assert await _corroborated_ban(db_session, member) is ban


async def test_writers_of_another_chat_do_not_hide_a_match(db_session) -> None:
    await _writers(db_session, ban_channel=CHANNEL_A, shared=False)
    db_session.add_all([_writer(30_000, _MESSAGES), _member(30_000, CHANNEL_B)])
    await db_session.commit()

    matches = await find_watcher_matches(db_session)

    assert (5000, CHANNEL_A) in [(m["user_id"], m["channel_id"]) for m in matches]


@pytest.mark.parametrize("ban_channel", [0, TRUSTED], ids=["operator", "trusted"])
async def test_operator_and_trusted_bans_list_linked_members(
    db_session, settings_env, ban_channel
) -> None:
    settings_env(TRUSTED_CHANNEL_IDS=str(TRUSTED))
    db_session.add_all(
        [
            _ban(channel_id=ban_channel, device_token_hash=_sha("browser")),
            _member(5000, CHANNEL_A, device_token_hash=_sha("browser")),
        ]
    )
    await db_session.commit()

    linked = await find_linked_members(db_session, 9001, CHANNEL_A)

    assert [row[0] for row in linked] == [5000]


# --- 6. the rhythm pool index -------------------------------------------------


async def test_the_rhythm_pool_index_exists_after_migration_and_is_used(tmp_path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text(f"DROP INDEX {INDEX}"))
        for _ in range(2):
            async with engine.begin() as conn:
                await _apply_schema_patches(conn)
        async with engine.connect() as conn:
            columns = (await conn.execute(text(f"PRAGMA index_info({INDEX})"))).fetchall()
            plan = (
                await conn.execute(
                    text(
                        "EXPLAIN QUERY PLAN SELECT * FROM profiles WHERE channel_id = -1 "
                        "AND status = 'approved' AND device_type = 'desktop' "
                        "ORDER BY created_at DESC LIMIT 160"
                    )
                )
            ).fetchall()
        assert [row[2] for row in columns] == [
            "channel_id",
            "status",
            "device_type",
            "created_at",
        ]
        assert INDEX in " ".join(str(row[-1]) for row in plan)
    finally:
        await engine.dispose()


async def test_the_sample_index_exists_after_migration_and_is_used(tmp_path) -> None:
    index = "ix_profiles_sample_written"
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text(f"DROP INDEX {index}"))
        for _ in range(2):
            async with engine.begin() as conn:
                await _apply_schema_patches(conn)
        async with engine.connect() as conn:
            columns = (await conn.execute(text(f"PRAGMA index_info({index})"))).fetchall()
            plan = (
                await conn.execute(
                    text(
                        "EXPLAIN QUERY PLAN SELECT keystroke_profile FROM profiles "
                        "WHERE channel_id = -1 AND held_at >= '2026-01-01' "
                        "ORDER BY held_at DESC LIMIT 100"
                    )
                )
            ).fetchall()
        assert [row[2] for row in columns] == ["channel_id", "held_at", "created_at"]
        assert index in " ".join(str(row[-1]) for row in plan)
    finally:
        await engine.dispose()


# --- 7. two submits of one link -----------------------------------------------


async def test_two_submits_of_one_link_record_one_decision(tmp_path) -> None:
    from singulr.main import app

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'two.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def own_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = own_session
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            async with sessions() as db:
                token = await _token(db)
            proof = await challenge_proof_for(client, token, visitor_id=REAL_ID)
            answers = await asyncio.gather(
                *(client.post("/api/verify/submit", json=_body(token, proof)) for _ in range(2))
            )
        async with sessions() as db:
            actions = (await db.scalars(select(IPSession.action))).all()
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()

    assert sorted(answer.status_code for answer in answers) == [200, 410]
    refused = next(answer for answer in answers if answer.status_code == 410)
    assert refused.json()["detail"]["code"] == "link_used"
    assert [action for action in actions if action != "opened"] == ["approve"]
