"""R5b (device profile with a banned address) and the remembered browser tokens of a ban."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import create_async_engine

import singulr.api.verify as verify_api
from singulr.bot.handlers import _stored_evidence
from singulr.config import VERIFICATION_SENTENCE, get_settings
from singulr.db import Base, SessionLocal, _apply_schema_patches
from singulr.domain.ban_taxonomy import BanCategory
from singulr.models import Ban, BanDeviceToken, IPSession, Profile
from singulr.services import bans, matching
from singulr.services.bans import TELEGRAM_BAN_REASON, record_ban
from singulr.services.blockchain import ChainClient
from singulr.services.channel_policy import get_effective_channel_policy
from singulr.services.chat_migration import move_chat
from singulr.services.hashing import (
    hash_device_profile,
    hash_device_token,
    hash_fingerprint,
    hash_ip,
)
from singulr.services.identity import find_linked_members
from singulr.services.matching import check_known_bad
from singulr.services.tokens import create_token
from singulr.services.verify_session import compute_challenge_proof

A, B = -1001, -1002
IP, OTHER_IP = "1.1.1.1", "2.2.2.2"
TOK1, TOK2, TOK3 = "tok-one-aaaaaaaaaaaa", "tok-two-bbbbbbbbbbbb", "tok-three-cccccccccc"
MACHINE = {
    "screen_w": 2560,
    "screen_h": 1440,
    "pixel_ratio": 1.5,
    "color_depth": 24,
    "time_zone": "Europe/Berlin",
    "platform": "Win32",
    "touch_points": 0,
}
OTHER_MACHINE = {**MACHINE, "screen_w": 1920, "screen_h": 1080}
PROFILE = hash_device_profile(MACHINE)


# --- hashing ------------------------------------------------------------------


def test_equal_numbers_hash_alike_and_zero_is_a_value() -> None:
    as_floats = {k: float(v) if isinstance(v, int) else v for k, v in MACHINE.items()}
    assert PROFILE is not None and PROFILE.startswith("0x") and len(PROFILE) == 66
    assert hash_device_profile(as_floats) == PROFILE
    assert hash_device_profile({**MACHINE, "pixel_ratio": 1.5000001}) == PROFILE
    assert hash_device_profile({**MACHINE, "pixel_ratio": 1.51}) != PROFILE


@pytest.mark.parametrize("key", sorted(MACHINE))
def test_every_value_counts_and_a_missing_one_gives_no_hash(key: str) -> None:
    changed = "other" if isinstance(MACHINE[key], str) else MACHINE[key] + 1
    assert hash_device_profile({**MACHINE, key: changed}) != PROFILE
    for empty in (None, ""):
        assert hash_device_profile({**MACHINE, key: empty}) is None
    assert hash_device_profile({k: v for k, v in MACHINE.items() if k != key}) is None


def test_no_object_gives_no_hash() -> None:
    assert hash_device_profile(None) is None
    assert hash_device_profile({}) is None


# --- R5b in the engine --------------------------------------------------------


async def _ban(session, *, age_days: float = 0, account: int = 1, channel: int = A,
               fingerprint: str = "banned", ip: str = IP, profile: str | None = PROFILE) -> Ban:
    await record_ban(
        session,
        telegram_user_id=account,
        channel_id=channel,
        fingerprint_hash=hash_fingerprint(fingerprint),
        ip_hash=hash_ip(ip),
        device_profile_hash=profile,
    )
    ban = await session.scalar(
        select(Ban).where(Ban.telegram_user_id == account, Ban.channel_id == channel)
    )
    ban.banned_at = datetime.now(UTC) - timedelta(days=age_days)
    await session.commit()
    return ban


async def _check(session, preset: str = "balanced", *, ip: str = IP,
                 profile: str | None = PROFILE, token: str | None = None):
    policy = replace(await get_effective_channel_policy(session, A), security_preset=preset)
    return await check_known_bad(
        session,
        ChainClient(),
        telegram_user_id=900,
        fingerprint_hash=hash_fingerprint("another-browser"),
        ip_hash=hash_ip(ip),
        channel_id=A,
        policy=policy,
        device_profile_hash=profile,
        device_token_hash=hash_device_token(token) if token else None,
    )


@pytest.mark.parametrize("age", [1, 10, 25])
@pytest.mark.parametrize(
    ("preset", "expected"), [("open", "flag"), ("balanced", "pending"), ("strict", "pending")]
)
async def test_same_machine_on_the_banned_address(db_session, preset, expected, age) -> None:
    ban = await _ban(db_session, age_days=age)

    result = await _check(db_session, preset)

    assert result.decision.value == expected
    assert result.matched_ban_id == ban.id
    assert "device_profile_match" in result.risk_factors
    assert "evasion_signal:device_profile_ban_match:+35" in result.risk_factors
    assert "evasion_score:70" in result.risk_factors


@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
async def test_nothing_after_thirty_days(db_session, preset) -> None:
    await _ban(db_session, age_days=31)

    result = await _check(db_session, preset)

    assert result.decision.value == "approve"
    assert "device_profile_match" not in result.risk_factors


async def test_same_profile_on_another_address_decides_nothing(db_session) -> None:
    await _ban(db_session)

    result = await _check(db_session, ip=OTHER_IP)

    assert result.decision.value == "approve"
    assert result.risk_factors == []


@pytest.mark.parametrize(("age", "expected"), [(1, "flag"), (10, "approve")])
@pytest.mark.parametrize(
    ("banned", "joiner"),
    [
        (PROFILE, hash_device_profile(OTHER_MACHINE)),
        (None, PROFILE),
        (PROFILE, None),
        (None, None),
    ],
    ids=["different", "old-ban-without-value", "joiner-without-value", "neither"],
)
async def test_without_a_match_only_the_address_counts(
    db_session, banned, joiner, age, expected
) -> None:
    await _ban(db_session, age_days=age, profile=banned)

    result = await _check(db_session, profile=joiner)

    assert result.decision.value == expected
    assert "device_profile_match" not in result.risk_factors


async def test_every_ban_on_the_address_is_looked_at(db_session) -> None:
    older = await _ban(db_session, age_days=20, account=1, fingerprint="first")
    await _ban(
        db_session, age_days=10, account=2, fingerprint="second",
        profile=hash_device_profile(OTHER_MACHINE),
    )

    result = await _check(db_session)

    assert result.decision.value == "pending"
    assert result.matched_ban_id == older.id


async def test_the_profile_must_be_on_the_ban_with_that_address(db_session) -> None:
    await _ban(db_session, age_days=10, account=1, fingerprint="first", profile=None)
    await _ban(db_session, age_days=10, account=2, fingerprint="second", ip=OTHER_IP)

    result = await _check(db_session)

    assert result.decision.value == "approve"


async def test_a_ban_of_another_community_never_counts(db_session) -> None:
    await _ban(db_session, channel=B)

    result = await _check(db_session)

    assert result.decision.value == "approve"
    assert "device_profile_match" not in result.risk_factors


# --- whose ban counts as the first ---------------------------------------------


async def _record(session, channel: int, fingerprint: str) -> None:
    await record_ban(
        session, telegram_user_id=1, channel_id=channel,
        fingerprint_hash=hash_fingerprint(fingerprint),
        ip_hash=hash_ip(IP), device_profile_hash=PROFILE,
    )


async def _lift(session, channel: int) -> None:
    ban = await session.scalar(select(Ban).where(Ban.channel_id == channel))
    ban.status = "overturned"
    await session.commit()


@pytest.mark.parametrize("earlier", [0, B], ids=["operator", "trusted-chat"])
async def test_a_chats_own_first_ban_keeps_the_profile_after_another_ban(
    db_session, monkeypatch, earlier
) -> None:
    monkeypatch.setattr(get_settings(), "trusted_channel_ids", str(B))
    await _record(db_session, earlier, "banned")
    await _record(db_session, A, "banned")
    await _lift(db_session, earlier)

    result = await _check(db_session)

    assert result.decision.value == "pending"
    assert "device_profile_match" in result.risk_factors


async def test_the_operators_first_ban_keeps_the_profile_after_a_chats(
    db_session, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "trusted_channel_ids", str(B))
    await _record(db_session, B, "banned")
    await _record(db_session, 0, "banned")

    stored = select(Ban.device_profile_hash).where(Ban.channel_id == 0)
    assert await db_session.scalar(stored) == PROFILE


async def test_the_operators_further_record_has_no_profile(db_session) -> None:
    await _record(db_session, 0, "banned")
    await _record(db_session, 0, "another")

    stored = select(Ban.device_profile_hash).where(
        Ban.fingerprint_hash == hash_fingerprint("another")
    )
    assert await db_session.scalar(stored) is None


# --- API, page and storage ----------------------------------------------------


@pytest.fixture
def address(monkeypatch):
    def set_ip(ip: str) -> None:
        monkeypatch.setattr(verify_api, "_client_ip", lambda request: ip)

    set_ip(IP)
    return set_ip


def _submit_body(token: str, proof: str, visitor: str, **extra) -> dict:
    keys = [
        {
            "key": "a",
            "down": i * 200 + (i % 7) * 31,
            "up": i * 200 + (i % 7) * 31 + 60,
            "flight": 0 if i == 0 else 80 + (i * 37) % 130,
        }
        for i in range(40)
    ]
    return {
        "token": token,
        "challenge_proof": proof,
        "visitor_id": visitor,
        "device_type": "desktop",
        "typed_text": VERIFICATION_SENTENCE,
        "keystrokes": keys,
        "privacy_accepted": True,
        "env_flags": {"plugins_count": 3, "languages_count": 2},
        **extra,
    }


async def _link(session, account: int) -> str:
    return await create_token(
        session, account, A, join_username=f"u{account}", join_display_name="Name",
        join_has_profile_photo=True,
    )


async def _visit(client, session, account: int, visitor: str, **extra) -> str:
    """Precheck then submit, as the page does; the decision the page is given."""
    token = await _link(session, account)
    shared = {k: v for k, v in extra.items() if k in ("device_token", "device_profile")}
    pre = (
        await client.post(
            "/api/verify/precheck", json={"token": token, "visitor_id": visitor, **shared}
        )
    ).json()
    if not pre.get("allowed"):
        return "denied at precheck"
    proof = compute_challenge_proof(pre["challenge_secret"], token=token, visitor_id=visitor)
    response = await client.post(
        "/api/verify/submit", json=_submit_body(token, proof, visitor, **extra)
    )
    assert response.status_code == 200, response.text
    return response.json()["decision"]


async def test_the_value_is_stored_with_session_profile_and_ban(
    api_client, db_session, address
) -> None:
    assert await _visit(api_client, db_session, 1, "first", device_profile=MACHINE) == "approve"

    sessions = (await db_session.scalars(select(IPSession.device_profile_hash))).all()
    assert sessions == [PROFILE, PROFILE]
    assert await db_session.scalar(select(Profile.device_profile_hash)) == PROFILE
    assert (await _stored_evidence(db_session, 1, A))["device_profile_hash"] == PROFILE

    await record_ban(db_session, telegram_user_id=1, channel_id=A)

    assert await db_session.scalar(select(Ban.device_profile_hash)) == PROFILE


async def test_evidence_without_a_profile_takes_the_session_value(
    api_client, db_session, address
) -> None:
    token = await _link(db_session, 1)
    await api_client.post(
        "/api/verify/precheck",
        json={"token": token, "visitor_id": "first", "device_profile": MACHINE},
    )

    assert (await _stored_evidence(db_session, 1, A))["device_profile_hash"] == PROFILE


async def test_another_browser_on_the_banned_machine_is_held(
    api_client, db_session, address
) -> None:
    await _visit(api_client, db_session, 1, "first", device_profile=MACHINE, device_token=TOK1)
    await record_ban(db_session, telegram_user_id=1, channel_id=A)

    decision = await _visit(
        api_client, db_session, 2, "second", device_profile=MACHINE, device_token=TOK2
    )

    assert decision == "pending"
    held = await db_session.scalar(select(Profile).where(Profile.telegram_user_id == 2))
    assert held.device_profile_hash == PROFILE


async def test_precheck_and_submit_decide_alike(
    api_client, db_session, address, monkeypatch
) -> None:
    await _ban(db_session, age_days=10)
    seen = []

    async def spy(*args, **kwargs):
        result = await check_known_bad(*args, **kwargs)
        seen.append((result.decision.value, "device_profile_match" in result.risk_factors))
        return result

    monkeypatch.setattr(verify_api, "check_known_bad", spy)

    await _visit(api_client, db_session, 2, "second", device_profile=MACHINE)

    assert seen == [("pending", True), ("pending", True)]


async def test_an_auto_deny_stores_the_value_on_the_ban(api_client, db_session, address) -> None:
    await record_ban(
        db_session, telegram_user_id=1, channel_id=A, device_token_hash=hash_device_token(TOK1)
    )

    decision = await _visit(
        api_client, db_session, 2, "second", device_token=TOK1, device_profile=MACHINE
    )

    assert decision == "denied at precheck"
    ban = await db_session.scalar(select(Ban).where(Ban.telegram_user_id == 2))
    assert ban.device_profile_hash == PROFILE


async def _refused_for_a_ban_elsewhere(api_client, session, monkeypatch, source: int) -> None:
    """Account 1, banned by the operator or a trusted chat, tries chat A and is refused."""
    monkeypatch.setattr(get_settings(), "trusted_channel_ids", str(B))
    await record_ban(session, telegram_user_id=1, channel_id=source)
    decision = await _visit(
        api_client, session, 1, "first", device_profile=MACHINE, device_token=TOK1
    )
    assert decision == "denied at precheck"


def _record_of_a(column):
    return select(column).where(Ban.telegram_user_id == 1, Ban.channel_id == A)


@pytest.mark.parametrize("source", [0, B], ids=["operator", "trusted-chat"])
async def test_a_refusal_for_an_existing_ban_stores_no_profile(
    api_client, db_session, address, monkeypatch, source
) -> None:
    await _refused_for_a_ban_elsewhere(api_client, db_session, monkeypatch, source)

    assert await db_session.scalar(_record_of_a(Ban.ip_hash)) == hash_ip(IP)
    assert await db_session.scalar(_record_of_a(Ban.device_profile_hash)) is None
    stranger = await _check(db_session)
    assert stranger.decision.value != "pending"
    assert "device_profile_match" not in stranger.risk_factors


@pytest.mark.parametrize(
    "decision",
    [{"reason": "admin_ban"}, {"reason": TELEGRAM_BAN_REASON, "share": False}],
    ids=["button", "telegram"],
)
@pytest.mark.parametrize("source", [0, B], ids=["operator", "trusted-chat"])
async def test_an_admins_ban_after_that_refusal_stores_the_profile(
    api_client, db_session, address, monkeypatch, source, decision
) -> None:
    await _refused_for_a_ban_elsewhere(api_client, db_session, monkeypatch, source)

    evidence = await _stored_evidence(db_session, 1, A)
    await record_ban(db_session, telegram_user_id=1, channel_id=A, **decision, **evidence)

    assert await db_session.scalar(_record_of_a(Ban.device_profile_hash)) == PROFILE


def test_matching_and_bans_share_the_refusal_reason() -> None:
    assert matching.EXISTING_BAN_REASON is bans.EXISTING_BAN_REASON
    source = Path(matching.__file__).read_text(encoding="utf-8")
    assert bans.EXISTING_BAN_REASON not in source


@pytest.mark.parametrize(
    ("decision", "category"),
    [
        ({"reason": "admin_ban", "category": BanCategory.SPAM}, "spam"),
        ({"reason": TELEGRAM_BAN_REASON, "share": False}, "other"),
    ],
    ids=["button", "telegram"],
)
async def test_an_admins_ban_takes_over_the_refusal_record(
    api_client, db_session, address, monkeypatch, decision, category
) -> None:
    await _refused_for_a_ban_elsewhere(api_client, db_session, monkeypatch, 0)
    assert not await bans._banned_by_this_source(db_session, 1, A)

    evidence = await _stored_evidence(db_session, 1, A)
    await record_ban(db_session, telegram_user_id=1, channel_id=A, **decision, **evidence)

    assert await db_session.scalar(_record_of_a(Ban.reason)) == decision["reason"]
    assert await db_session.scalar(_record_of_a(Ban.category)) == category
    assert await bans._banned_by_this_source(db_session, 1, A)

    later = {**evidence, "device_profile_hash": hash_device_profile(OTHER_MACHINE)}
    await record_ban(db_session, telegram_user_id=1, channel_id=A, **decision, **later)

    assert await db_session.scalar(_record_of_a(Ban.device_profile_hash)) == PROFILE


@pytest.mark.parametrize(
    "extra",
    [{}, {"device_profile": None}, {"device_profile": {}},
     {"device_profile": dict.fromkeys(MACHINE)}],
    ids=["absent", "null", "empty", "all-null"],
)
async def test_a_body_without_the_values_stays_valid(
    api_client, db_session, address, extra
) -> None:
    assert await _visit(api_client, db_session, 1, "first", **extra) == "approve"
    assert await db_session.scalar(select(Profile.device_profile_hash)) is None


@pytest.mark.parametrize(
    "change",
    [
        {"screen_w": -1},
        {"screen_h": 100_001},
        {"pixel_ratio": 16.5},
        {"color_depth": "deep"},
        {"touch_points": float("inf")},
        {"pixel_ratio": float("nan")},
        {"time_zone": "x" * 65},
        {"platform": "\ud800"},
        {"gpu": "extra"},
    ],
    ids=lambda change: next(iter(change)),
)
async def test_bad_values_are_refused(api_client, db_session, address, change) -> None:
    token = await _link(db_session, 1)
    body = {"token": token, "visitor_id": "first", "device_profile": {**MACHINE, **change}}

    response = await api_client.post(
        "/api/verify/precheck",
        content=json.dumps(body),
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 422, response.text


def test_the_page_sends_the_seven_values() -> None:
    page = (Path(__file__).resolve().parents[1] / "static" / "verify.js").read_text(
        encoding="utf-8"
    )
    for name in MACHINE:
        assert f"{name}: readDeviceValue(" in page
    assert page.count("device_profile: ") == 3


# --- remembered browser tokens ------------------------------------------------


async def _remembered(session) -> set[str]:
    return set((await session.scalars(select(BanDeviceToken.device_token_hash))).all())


async def _evidence(session) -> dict[str, tuple]:
    rows = (await session.scalars(select(Ban))).all()
    return {ban.fingerprint_hash: (ban.ip_hash, ban.device_profile_hash) for ban in rows}


async def _remember(session, token: str, *, channel: int = A, account: int = 1) -> Ban:
    """A ban whose own token is TOK1, and one further browser of the banned account."""
    for seen in (TOK1, token):
        await record_ban(
            session, telegram_user_id=account, channel_id=channel,
            fingerprint_hash=hash_fingerprint("banned"),
            device_token_hash=hash_device_token(seen),
        )
    return await session.scalar(
        select(Ban).where(Ban.telegram_user_id == account, Ban.channel_id == channel)
    )


async def test_banned_retry_drops_new_device_token(api_client, db_session, address) -> None:
    """The reviewer's probe: every browser the banned account returns in is remembered."""
    await _visit(api_client, db_session, 1, "realfp", device_token=TOK1)
    await record_ban(db_session, telegram_user_id=1, channel_id=A)
    first = await _evidence(db_session)

    address(OTHER_IP)
    await _visit(api_client, db_session, 1, "new-browser", device_token=TOK2)
    second = await _evidence(db_session)
    # A new fingerprint gives a second record; the first is as it was.
    assert second == {**first, hash_fingerprint("new-browser"): (hash_ip(OTHER_IP), None)}

    address("3.3.3.3")
    retry = await _visit(
        api_client, db_session, 1, "new-browser", device_token=TOK3, device_profile=MACHINE
    )

    assert retry == "denied at precheck"
    # A later attempt changes no active record's address, fingerprint or machine.
    assert await _evidence(db_session) == second
    assert await _remembered(db_session) == {hash_device_token(TOK3)}
    address("4.4.4.4")
    assert (
        await _visit(api_client, db_session, 5, "otherfp", device_token=TOK3)
        == "denied at precheck"
    )


async def test_the_rows_own_token_is_not_stored_again(api_client, db_session, address) -> None:
    await _visit(api_client, db_session, 1, "realfp", device_token=TOK1)
    await record_ban(db_session, telegram_user_id=1, channel_id=A)

    await _visit(api_client, db_session, 1, "realfp", device_token=TOK1)

    assert await _remembered(db_session) == set()


async def test_a_ban_recorded_again_remembers_the_new_token(db_session) -> None:
    for token in (TOK1, TOK2, TOK2):
        await record_ban(
            db_session, telegram_user_id=1, channel_id=A,
            fingerprint_hash=hash_fingerprint("banned"),
            device_token_hash=hash_device_token(token),
        )

    assert await db_session.scalar(select(Ban.device_token_hash)) == hash_device_token(TOK1)
    assert await _remembered(db_session) == {hash_device_token(TOK2)}


async def test_at_most_twenty_tokens_per_ban(db_session) -> None:
    for number in range(22):
        await record_ban(
            db_session, telegram_user_id=1, channel_id=A,
            fingerprint_hash=hash_fingerprint("banned"),
            device_token_hash=f"0x{number:064x}",
        )

    assert await db_session.scalar(select(func.count()).select_from(BanDeviceToken)) == 20
    assert f"0x{21:064x}" not in await _remembered(db_session)


async def test_a_remembered_token_denies_until_the_ban_is_overturned(db_session) -> None:
    ban = await _remember(db_session, TOK2)

    blocked = await _check(db_session, ip=OTHER_IP, token=TOK2)
    assert blocked.decision.value == "block"
    assert blocked.risk_factors == ["exact_device_token_match"]
    assert blocked.matched_ban_id == ban.id

    ban.status = "overturned"
    await db_session.commit()

    assert (await _check(db_session, ip=OTHER_IP, token=TOK2)).decision.value == "approve"


@pytest.mark.parametrize(
    ("preset", "expected"), [("open", "flag"), ("balanced", "pending"), ("strict", "pending")]
)
async def test_a_remembered_token_of_a_shared_foreign_ban_is_r10(
    db_session, preset, expected
) -> None:
    ban = await _remember(db_session, TOK2, channel=B)
    ban.shared = True
    await db_session.commit()

    result = await _check(db_session, preset, ip=OTHER_IP, token=TOK2)

    assert result.decision.value == expected
    assert result.risk_factors == ["other_community_ban:other"]
    assert result.matched_ban_id == ban.id


async def test_a_remembered_token_of_an_unshared_foreign_ban_gives_nothing(db_session) -> None:
    ban = await _remember(db_session, TOK2, channel=B)
    ban.shared = False
    await db_session.commit()

    result = await _check(db_session, "strict", ip=OTHER_IP, token=TOK2)

    assert result.decision.value == "approve"
    assert result.risk_factors == []


async def test_remembered_tokens_are_read_once_per_request(db_session) -> None:
    await _remember(db_session, TOK2, channel=B)
    statements: list[str] = []

    def note(conn, cursor, statement, *args) -> None:
        statements.append(statement)

    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", note)
    try:
        await _check(db_session, ip=OTHER_IP, token=TOK3)
    finally:
        event.remove(engine, "before_cursor_execute", note)

    assert sum("ban_device_tokens" in statement for statement in statements) == 1


async def test_a_member_in_a_remembered_browser_is_listed_as_linked(db_session) -> None:
    await _remember(db_session, TOK2)
    db_session.add(
        Profile(
            telegram_user_id=2, device_type="desktop", channel_id=A, status="approved",
            fingerprint_hash=hash_fingerprint("member"),
            device_token_hash=hash_device_token(TOK2), keystroke_profile={},
        )
    )
    await db_session.commit()

    assert await find_linked_members(db_session, 1, A) == [(2, None, "same browser")]


# --- a chat that moves -------------------------------------------------------


async def _tokens_by_ban(session) -> dict[int, set[str]]:
    found: dict[int, set[str]] = {}
    for row in await session.scalars(select(BanDeviceToken)):
        found.setdefault(row.ban_id, set()).add(row.device_token_hash)
    return found


async def _banned_in_both(session, old_tokens: list[str], new_tokens: list[str]) -> None:
    """The same account and fingerprint banned under the old and the new chat id."""
    for channel, tokens in ((A, old_tokens), (B, new_tokens)):
        for token in tokens:
            await record_ban(
                session, telegram_user_id=1, channel_id=channel,
                fingerprint_hash=hash_fingerprint("banned"), device_token_hash=token,
            )


async def test_a_moved_chat_keeps_the_tokens_on_the_ban_that_stays(app_db) -> None:
    async with SessionLocal() as session:
        await _banned_in_both(session, ["own-old", "both", "old"], ["own-new", "both", "new"])

    await move_chat(A, B)

    async with SessionLocal() as session:
        [ban] = (await session.scalars(select(Ban))).all()
        assert ban.device_token_hash == "own-old"
        assert await _tokens_by_ban(session) == {ban.id: {"both", "old", "own-new", "new"}}


async def test_a_moved_chat_does_not_repeat_the_kept_bans_own_token(app_db) -> None:
    async with SessionLocal() as session:
        await _banned_in_both(session, ["same"], ["same"])

    await move_chat(A, B)

    async with SessionLocal() as session:
        [ban] = (await session.scalars(select(Ban))).all()
        assert ban.device_token_hash == "same"
        assert await _tokens_by_ban(session) == {}


async def test_a_moved_chat_keeps_at_most_twenty_tokens(app_db) -> None:
    async with SessionLocal() as session:
        await _banned_in_both(
            session,
            [f"old{number}" for number in range(16)],
            [f"new{number}" for number in range(16)],
        )

    await move_chat(A, B)

    async with SessionLocal() as session:
        [ban] = (await session.scalars(select(Ban))).all()
        found = await _tokens_by_ban(session)
        assert list(found) == [ban.id] and len(found[ban.id]) == 20
        # The dropped row's own browser is handed over before its remembered ones.
        assert "new0" in found[ban.id]


async def test_a_moved_chat_does_not_revive_an_overturned_bans_tokens(app_db) -> None:
    async with SessionLocal() as session:
        await _banned_in_both(session, ["own-old", "old"], ["own-new", "new"])
        lifted = await session.scalar(select(Ban).where(Ban.channel_id == B))
        lifted.status = "overturned"
        await session.commit()

    await move_chat(A, B)

    async with SessionLocal() as session:
        [ban] = (await session.scalars(select(Ban))).all()
        assert await _tokens_by_ban(session) == {ban.id: {"old"}}


@pytest.mark.parametrize(
    ("statuses", "stays", "kept"),
    [
        (("active", "active", "active"), 0, {"a", "b", "c", "both"}),
        (("active", "overturned", "active"), 0, {"a", "c", "both"}),
        (("overturned", "active", "active"), 1, {"b", "c", "both"}),
        (("overturned", "overturned", "active"), 2, {"c", "both"}),
        (("overturned", "overturned", "overturned"), 0, {"a", "b", "c", "both"}),
    ],
)
async def test_a_moved_chat_folds_three_bans_with_no_account_into_one(
    app_db, statuses, stays, kept
) -> None:
    async with SessionLocal() as session:
        bans = [
            Ban(
                telegram_user_id=None, fingerprint_hash=hash_fingerprint("banned"),
                channel_id=channel, reason="x", status=status,
            )
            for channel, status in zip((A, A, B), statuses)
        ]
        session.add_all(bans)
        await session.flush()
        for ban, own in zip(bans, "abc"):
            session.add_all(
                BanDeviceToken(ban_id=ban.id, device_token_hash=token)
                for token in (own, "both")
            )
        await session.commit()
        ids = [ban.id for ban in bans]

    await move_chat(A, B)

    async with SessionLocal() as session:
        [ban] = (await session.scalars(select(Ban))).all()
        assert (ban.id, ban.channel_id, ban.status) == (ids[stays], B, statuses[stays])
        rows = (await session.scalars(select(BanDeviceToken))).all()
        assert len(rows) == len(kept)
        assert await _tokens_by_ban(session) == {ban.id: kept}


# --- migration----------------------------------------------------------------


async def test_a_database_from_before_gains_the_columns_and_the_table(tmp_path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'old.db').as_posix()}")
    tables = ("profiles", "ip_sessions", "bans")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP TABLE ban_device_tokens"))
            for table in tables:
                await conn.execute(text(f"DROP INDEX ix_{table}_device_profile_hash"))
                await conn.execute(text(f"ALTER TABLE {table} DROP COLUMN device_profile_hash"))
            await conn.execute(
                text(
                    "INSERT INTO bans (telegram_user_id, fingerprint_hash, reason, chain_ban_index) "
                    "VALUES (1, '0xaa', 'spam', 0)"
                )
            )
        for _ in range(2):
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await _apply_schema_patches(conn)
        async with engine.connect() as conn:
            for table in tables:
                columns = await conn.execute(text(f"PRAGMA table_info({table})"))
                assert "device_profile_hash" in {row[1] for row in columns}
                indexes = await conn.execute(text(f"PRAGMA index_list({table})"))
                assert f"ix_{table}_device_profile_hash" in {row[1] for row in indexes}
            old = await conn.execute(text("SELECT device_profile_hash FROM bans"))
            assert old.scalar_one() is None
            await conn.execute(text("SELECT id, ban_id, device_token_hash, seen_at "
                                    "FROM ban_device_tokens"))
    finally:
        await engine.dispose()
