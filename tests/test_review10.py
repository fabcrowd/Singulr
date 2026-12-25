"""Review 10: the typing link stays in one community, copies are compared by key-down gaps, and
a further ban record carries no device profile."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from singulr.config import get_settings
from singulr.models import Ban
from singulr.services.bans import record_ban
from singulr.services.copy_match import pattern_from_events
from singulr.services.hashing import hash_payload
from singulr.services.keystroke import build_keystroke_profile
from singulr.services.pattern_store import pattern_row
from singulr.services.verify_session import compute_challenge_proof
from tests.test_device_profile import (
    A,
    MACHINE,
    OTHER_IP,
    PROFILE,
    TOK1,
    TOK2,
    _link,
    _submit_body,
    _visit,
    address,  # noqa: F401
)
from tests.test_device_profile import _check as _machine_check
from tests.test_engine_rules import (
    ADMIT,
    CHANNEL,
    FP,
    HOLD,
    IP,
    OTHER_CHANNEL,
    PRESETS,
    _add,
    _ban,
    _check,
    _member,
)
from tests.test_rhythm_match import BANNED_HABIT, _events, _habit, _profile, copied_sample
from tests.test_rhythm_rules import BANNED_USER, COPY, LINK, _returning, _sent, _world

THIRD_CHANNEL = -100777


def _days_ago(days: float) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


# --- the typing link uses this community's samples only ------------------------

# (members, holds): the threshold way, then the rank-first way.
_WAYS = {"threshold": (10, True), "rank_first": (25, False)}


@pytest.mark.parametrize("age", [1, 20], ids=["newer", "older"])
@pytest.mark.parametrize("way", list(_WAYS))
async def test_a_row_in_another_chat_cannot_remove_the_link(db_session, way, age) -> None:
    members, holds = _WAYS[way]
    await _world(db_session, members, holds=holds)
    probe = _returning(holds)
    before = await _check(db_session, ip_hash=IP, keystroke_profile=probe)
    assert LINK in before.risk_factors

    await _add(
        db_session,
        _member(
            BANNED_USER,
            channel_id=OTHER_CHANNEL,
            status="held",
            keystroke_profile=_profile(_habit(999), 5, holds=holds),
            created_at=_days_ago(age),
        ),
    )
    after = await _check(db_session, ip_hash=IP, keystroke_profile=probe)

    assert LINK in after.risk_factors
    assert after.decision == before.decision


@pytest.mark.parametrize("age", [1, 20], ids=["newer", "older"])
@pytest.mark.parametrize("way", list(_WAYS))
async def test_a_row_in_another_chat_cannot_create_the_link(db_session, way, age) -> None:
    members, holds = _WAYS[way]
    await _world(db_session, members, holds=holds)
    probe = _profile(_habit(999), 6, holds=holds)
    before = await _check(db_session, ip_hash=IP, keystroke_profile=probe)
    assert LINK not in before.risk_factors

    await _add(
        db_session,
        _member(
            BANNED_USER,
            channel_id=OTHER_CHANNEL,
            status="held",
            keystroke_profile=_profile(_habit(999), 5, holds=holds),
            created_at=_days_ago(age),
        ),
    )
    after = await _check(db_session, ip_hash=IP, keystroke_profile=probe)

    assert LINK not in after.risk_factors
    assert after.decision == before.decision


async def _banned_in(session, *, ban_chat: int | None, sample_chat: int | None) -> None:
    """A ban made in ``ban_chat`` whose only sample sits in ``sample_chat``; members here."""
    old = _days_ago(10)
    await _add(
        session,
        _ban(channel_id=ban_chat, banned_at=old),
        _member(
            BANNED_USER,
            channel_id=sample_chat,
            fingerprint_hash=FP,
            keystroke_profile=_profile(BANNED_HABIT, 3),
            status="banned",
            created_at=old,
        ),
        *[
            _member(2000 + i, keystroke_profile=_profile(_habit(100 + i), 200 + i), created_at=old)
            for i in range(10)
        ],
    )


@pytest.mark.parametrize(
    ("ban_chat", "sample_chat"),
    [(0, CHANNEL), (0, 0), (None, None), (OTHER_CHANNEL, OTHER_CHANNEL), (OTHER_CHANNEL, CHANNEL)],
    ids=["operator_here", "operator_no_chat", "operator_null", "trusted_own", "trusted_here"],
)
async def test_operator_and_trusted_bans_still_link(
    db_session, monkeypatch, ban_chat, sample_chat
) -> None:
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", str(OTHER_CHANNEL))
    get_settings.cache_clear()
    await _banned_in(db_session, ban_chat=ban_chat, sample_chat=sample_chat)

    result = await _check(db_session, ip_hash=IP, keystroke_profile=_returning())

    assert LINK in result.risk_factors


async def test_a_trusted_ban_ignores_a_third_chats_sample(db_session, monkeypatch) -> None:
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", str(OTHER_CHANNEL))
    get_settings.cache_clear()
    await _banned_in(db_session, ban_chat=OTHER_CHANNEL, sample_chat=THIRD_CHANNEL)

    result = await _check(db_session, ip_hash=IP, keystroke_profile=_returning())

    assert LINK not in result.risk_factors


@pytest.mark.parametrize(("primary", "linked"), [(CHANNEL, True), (OTHER_CHANNEL, False)])
async def test_a_sample_without_a_chat_belongs_to_the_primary_chat(
    db_session, monkeypatch, primary, linked
) -> None:
    monkeypatch.setenv("CHANNEL_ID", str(primary))
    get_settings.cache_clear()
    await _banned_in(db_session, ban_chat=CHANNEL, sample_chat=None)

    result = await _check(db_session, ip_hash=IP, keystroke_profile=_returning())

    assert (LINK in result.risk_factors) is linked


async def _banned_elsewhere(
    session, *, ban_chat: int | None, sample_chat: int | None, here: int, way: str = "threshold"
) -> None:
    """A ban with its only sample in ``sample_chat``; the members to compare with are ``here``."""
    members, holds = _WAYS[way]
    old = _days_ago(10)
    await _add(
        session,
        _ban(channel_id=ban_chat, banned_at=old),
        _member(
            BANNED_USER,
            channel_id=sample_chat,
            fingerprint_hash=FP,
            keystroke_profile=_profile(BANNED_HABIT, 3, holds=holds),
            status="banned",
            created_at=old,
        ),
        *[
            _member(
                2000 + i,
                channel_id=here,
                keystroke_profile=_profile(_habit(100 + i), 200 + i, holds=holds),
                created_at=old,
            )
            for i in range(members)
        ],
    )


@pytest.mark.parametrize("ban_chat", [0, None], ids=["operator_no_chat", "operator_null"])
@pytest.mark.parametrize("way", list(_WAYS))
async def test_an_operator_ban_links_from_another_communitys_sample(
    db_session, way, ban_chat
) -> None:
    await _banned_elsewhere(
        db_session, ban_chat=ban_chat, sample_chat=THIRD_CHANNEL, here=OTHER_CHANNEL, way=way
    )

    result = await _check(
        db_session,
        ip_hash=IP,
        keystroke_profile=_returning(_WAYS[way][1]),
        channel_id=OTHER_CHANNEL,
    )

    assert LINK in result.risk_factors
    assert result.decision == HOLD


async def test_a_communitys_own_ban_does_not_link_in_another(db_session, monkeypatch) -> None:
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", "")
    get_settings.cache_clear()
    await _banned_elsewhere(
        db_session, ban_chat=THIRD_CHANNEL, sample_chat=THIRD_CHANNEL, here=OTHER_CHANNEL
    )

    result = await _check(
        db_session, ip_hash=IP, keystroke_profile=_returning(), channel_id=OTHER_CHANNEL
    )

    assert LINK not in result.risk_factors


async def test_a_primary_chats_ban_reads_its_sample_without_a_chat(
    db_session, monkeypatch
) -> None:
    monkeypatch.setenv("CHANNEL_ID", str(CHANNEL))
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", str(CHANNEL))
    get_settings.cache_clear()
    await _banned_elsewhere(db_session, ban_chat=CHANNEL, sample_chat=None, here=OTHER_CHANNEL)

    result = await _check(
        db_session, ip_hash=IP, keystroke_profile=_returning(), channel_id=OTHER_CHANNEL
    )

    assert LINK in result.risk_factors


# --- R9d compares the gaps between key-down times ------------------------------


def _page_flights(events: list[dict]) -> list[dict]:
    """The events with `flight` as verify.js computes it for key events."""
    out, ups = [], []
    for event in events:
        released = [value for value in ups if value <= event["down"]]
        out.append({**event, "flight": event["down"] - max(released) if released else 0.0})
        ups.append(event["up"])
    return out


def _original(scale: float = 1.0) -> list[dict]:
    return _page_flights(_events(BANNED_HABIT, 2, scale=scale))


async def _sent_original(session, events: list[dict]) -> None:
    """Another account sent ``events`` here yesterday."""
    await _add(
        session,
        _member(
            5000,
            keystroke_profile=build_keystroke_profile(events, "desktop"),
            created_at=_days_ago(1),
        ),
        pattern_row(
            pattern_from_events(events),
            telegram_user_id=5000,
            channel_id=CHANNEL,
            created_at=_days_ago(1),
        ),
    )


def _without(events: list[dict], *names: str) -> list[dict]:
    return [{k: v for k, v in e.items() if k not in names} for e in events]


def _as_input(events: list[dict]) -> list[dict]:
    downs = [e["down"] for e in events]
    return [
        {"key": "input", "down": down, "up": down, "flight": down - previous}
        for previous, down in zip([0.0, *downs], downs, strict=False)
    ]


# name: (events, device type, capture method)
_REPLAYS = {
    "no_flight": (lambda: _without(_original(), "flight"), "desktop", "key_events"),
    "no_up": (lambda: _without(_original(), "up"), "desktop", "key_events"),
    "no_flight_no_up": (lambda: _without(_original(), "flight", "up"), "desktop", "key_events"),
    "as_input_events": (lambda: _as_input(_original()), "desktop", "input_timing"),
    "as_phone_input": (lambda: _as_input(_original()), "mobile", "input_timing"),
    "other_device": (_original, "mobile", "key_events"),
    "other_method": (_original, "desktop", "input_timing"),
    "no_flight_x1.25": (
        lambda: _without(_original(1.25), "flight"),
        "desktop",
        "key_events",
    ),
}


@pytest.mark.parametrize("preset", PRESETS)
@pytest.mark.parametrize("replay", list(_REPLAYS))
async def test_a_stripped_or_rewritten_replay_is_held(db_session, preset, replay) -> None:
    await _sent_original(db_session, _original())
    events, device, method = _REPLAYS[replay]
    sample = build_keystroke_profile(events(), device, capture_method=method)

    result = await _check(db_session, preset, keystroke_profile=sample)

    assert result.decision == HOLD
    assert COPY in result.risk_factors


@pytest.mark.parametrize("replay", list(_REPLAYS))
async def test_another_persons_stripped_sample_is_not_a_copy(db_session, replay) -> None:
    await _sent(db_session, habit=_habit(9))
    events, device, method = _REPLAYS[replay]
    sample = build_keystroke_profile(events(), device, capture_method=method)

    result = await _check(db_session, "strict", keystroke_profile=sample)

    assert result.decision == ADMIT
    assert COPY not in result.risk_factors


def _down_only_on(keep: range | tuple) -> list[dict]:
    """The original with its `flight` kept and `down` sent on the events in ``keep`` only."""
    return [
        {k: v for k, v in event.items() if k != "down" or index in keep}
        for index, event in enumerate(_original())
    ]


_FEW_DOWNS = {"two_events": (0, 1), "every_other": range(0, 60, 2), "none": ()}


@pytest.mark.parametrize("preset", PRESETS)
@pytest.mark.parametrize("keep", list(_FEW_DOWNS))
async def test_a_replay_that_leaves_out_key_downs_is_held(db_session, preset, keep) -> None:
    await _sent_original(db_session, _original())
    sample = build_keystroke_profile(_down_only_on(_FEW_DOWNS[keep]), "desktop")

    result = await _check(db_session, preset, keystroke_profile=sample)

    assert result.decision == HOLD
    assert COPY in result.risk_factors


def test_a_copy_with_noisy_key_down_times_is_found_by_them() -> None:
    rng = random.Random(7)
    events, down, previous = [], 0.0, 0.0
    for event in _original():
        down += (event["down"] - previous) * rng.uniform(0.98, 1.02)
        previous = event["down"]
        # Neither `flight` nor `up`: only the key-down times are left to compare.
        events.append({"key": event["key"], "down": down})
    noisy = build_keystroke_profile(events, "desktop")
    original = build_keystroke_profile(_original(), "desktop")

    assert noisy["rhythm"] == []
    assert noisy["down_gaps"] != original["down_gaps"]
    assert copied_sample(noisy, [original]) is original
    other = build_keystroke_profile(_events(_habit(9), 2), "desktop")
    assert copied_sample(noisy, [other]) is None


def test_down_gaps_are_the_raw_key_down_gaps() -> None:
    events = _original()
    profile = build_keystroke_profile(events, "desktop")

    assert profile["down_gaps"][0] == 0.0
    assert profile["down_gaps"][1:] == [
        later["down"] - earlier["down"]
        for earlier, later in zip(events, events[1:], strict=False)
    ]
    assert profile["rhythm_hash"] == hash_payload(
        {"rhythm": profile["rhythm"], "device_type": "desktop", "capture_method": "key_events"}
    )


def test_down_gaps_line_up_with_the_capped_vectors() -> None:
    events = _events(_habit(5) * 3, 1)
    profile = build_keystroke_profile(events, "desktop")
    step = len(events) / 64

    assert len(profile["down_gaps"]) == len(profile["rhythm"]) == len(profile["holds"]) == 64
    assert profile["down_gaps"][1] == events[int(step)]["down"] - events[int(step) - 1]["down"]


@pytest.mark.parametrize("events", [[], [{"down": 1.0}], [{"flight": 3.0}, {"down": 1.0}]])
def test_down_gaps_need_two_key_downs(events) -> None:
    assert "down_gaps" not in build_keystroke_profile(events, "desktop")


def _overlapping() -> list[dict]:
    """Key events as verify.js sends them, also with a key down before the last one is up."""
    events, down, up = [], 0.0, []
    for index in range(30):
        if index:
            down += 40 + (index * 37) % 200
        released = [value for value in up if value <= down]
        flight = down - max(released) if released else 0.0
        up.append(down + 60 + (index * 53) % 90)
        events.append({"key": "a", "down": down, "up": up[-1], "flight": flight})
    return events


@pytest.mark.parametrize(
    ("events", "method"),
    [(_overlapping(), "key_events"), (_as_input(_overlapping()), "input_timing")],
    ids=["key_events", "input_timing"],
)
def test_a_missing_flight_is_derived_as_the_page_computes_it(events, method) -> None:
    sent = build_keystroke_profile(events, "desktop", capture_method=method)
    derived = build_keystroke_profile(
        _without(events, "flight"), "desktop", capture_method=method
    )

    assert derived["rhythm"] == pytest.approx(sent["rhythm"])


def test_a_sample_with_flight_keeps_its_rhythm() -> None:
    events = [{**e, "flight": 100.0 + i} for i, e in enumerate(_original())]
    flights = [e["flight"] for e in events]
    mean = sum(flights) / len(flights)

    assert build_keystroke_profile(events, "desktop")["rhythm"] == [f / mean for f in flights]


def test_a_profile_stored_before_down_gaps_compares_as_before() -> None:
    new = build_keystroke_profile(_original(), "desktop")
    old = {k: v for k, v in new.items() if k != "down_gaps"}

    assert copied_sample(new, [old]) is old
    assert copied_sample(old, [new]) is new
    assert copied_sample(_profile(_habit(9), 2), [old]) is None
    # The derived rhythm is the one the page would have sent.
    stripped = build_keystroke_profile(_without(_original(), "flight"), "desktop")
    assert copied_sample(stripped, [old]) is old


async def test_a_replay_without_flight_is_held_through_the_api(
    api_client, db_session, address  # noqa: F811
) -> None:
    assert await _visit(api_client, db_session, 1, "first") == "approve"
    token = await _link(db_session, 2)
    pre = (
        await api_client.post(
            "/api/verify/precheck", json={"token": token, "visitor_id": "second"}
        )
    ).json()
    proof = compute_challenge_proof(pre["challenge_secret"], token=token, visitor_id="second")
    body = _submit_body(token, proof, "second")
    body["keystrokes"] = _without(body["keystrokes"], "flight")

    response = await api_client.post("/api/verify/submit", json=body)

    assert response.json()["decision"] == "pending"


# --- a further ban record carries no device profile ----------------------------


async def test_a_banned_account_cannot_add_a_device_profile_on_another_network(
    api_client, db_session, address  # noqa: F811
) -> None:
    await _visit(api_client, db_session, 1, "first", device_token=TOK1, device_profile=MACHINE)
    await record_ban(db_session, telegram_user_id=1, channel_id=A)
    token = await _link(db_session, 1)
    address(OTHER_IP)

    await api_client.post(
        "/api/verify/precheck",
        json={
            "token": token,
            "visitor_id": "fb_1",
            "device_token": TOK2,
            "device_profile": MACHINE,
        },
    )
    after = await _machine_check(db_session, ip=OTHER_IP)

    # The address note of R5 only.
    assert after.decision.value == "flag"
    assert "ip_hash_match" in after.risk_factors
    assert "device_profile_match" not in after.risk_factors


@pytest.mark.parametrize("ban_chat", [A, 0], ids=["this_chat", "operator"])
async def test_a_further_record_has_no_device_profile(db_session, ban_chat) -> None:
    await record_ban(
        db_session, telegram_user_id=1, channel_id=ban_chat,
        fingerprint_hash="0x" + "11" * 32, device_profile_hash=PROFILE,
    )
    await record_ban(
        db_session, telegram_user_id=1, channel_id=A,
        fingerprint_hash="0x" + "22" * 32, ip_hash="0x" + "33" * 32,
        device_token_hash="0x" + "44" * 32, device_profile_hash=PROFILE,
        # A refusal for the operator's ban; without this it is this chat's own decision.
        further=ban_chat == 0,
    )

    rows = {b.fingerprint_hash: b for b in (await db_session.scalars(select(Ban))).all()}
    first, further = rows["0x" + "11" * 32], rows["0x" + "22" * 32]
    assert first.device_profile_hash == PROFILE
    assert further.device_profile_hash is None
    assert (further.ip_hash, further.device_token_hash) == ("0x" + "33" * 32, "0x" + "44" * 32)


async def test_a_first_ban_stores_the_profile_of_every_device(db_session) -> None:
    await _add(
        db_session,
        _member(1, channel_id=A, fingerprint_hash="0x" + "11" * 32, device_profile_hash=PROFILE),
        _member(
            1, channel_id=A, device_type="mobile", fingerprint_hash="0x" + "22" * 32,
            device_profile_hash=PROFILE,
        ),
    )

    await record_ban(db_session, telegram_user_id=1, channel_id=A)

    stored = (await db_session.scalars(select(Ban.device_profile_hash))).all()
    assert stored == [PROFILE, PROFILE]


async def test_another_communitys_ban_does_not_make_this_one_further(db_session) -> None:
    for chat in (THIRD_CHANNEL, A):
        await record_ban(
            db_session, telegram_user_id=1, channel_id=chat,
            fingerprint_hash="0x" + "11" * 32, device_profile_hash=PROFILE,
        )

    stored = (await db_session.scalars(select(Ban.device_profile_hash))).all()
    assert stored == [PROFILE, PROFILE]
