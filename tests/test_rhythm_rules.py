"""Typing-rhythm link, copied typing samples (R9d) and the uniform-timing thresholds."""

from __future__ import annotations

import math
import random
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.services.copy_match import pattern_from_profile
from singulr.services.keystroke import build_keystroke_profile
from singulr.services.keystroke_validation import (
    FULL_SAMPLE_MIN_GAPS,
    MIN_FLIGHT_CV,
    MIN_FLIGHT_CV_FULL,
    keystroke_risk_factors,
    keystroke_risk_factors_from_profile,
)
from singulr.services.pattern_store import backfill_patterns, pattern_row
from singulr.services.telegram_actions import _humanize_risk_factor
from tests.test_engine_rules import (
    ADMIT,
    CHANNEL,
    FP,
    HOLD,
    IP,
    JOINER,
    OTHER_CHANNEL,
    PRESETS,
    _add,
    _ban,
    _check,
    _member,
)
from tests.test_rhythm_match import BANNED_HABIT, _events, _habit, _profile

LINK = "rhythm_ranks_linked_ban"
COPY = "copied_typing_sample"
BANNED_USER = 1000


def _days_ago(days: float) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


# --- The rhythm link ---------------------------------------------------------


async def _world(
    session: AsyncSession,
    members: int,
    *,
    holds: bool = True,
    banned_holds: bool | None = None,
    member_chat: int = CHANNEL,
) -> None:
    """A ban on the joiner's address, the banned sample and ``members`` other typists.

    Everything is 10 days old, so neither R5's note nor R9d is involved.
    """
    old = _days_ago(10)
    banned_profile = _profile(
        BANNED_HABIT, 3, holds=holds if banned_holds is None else banned_holds
    )
    await _add(
        session,
        _ban(banned_at=old),
        _member(
            BANNED_USER,
            fingerprint_hash=FP,
            keystroke_profile=banned_profile,
            status="banned",
            created_at=old,
        ),
        *[
            _member(
                2000 + i,
                channel_id=member_chat,
                keystroke_profile=_profile(_habit(100 + i), 200 + i, holds=holds),
                created_at=old,
            )
            for i in range(members)
        ],
    )


def _returning(holds: bool = True) -> dict:
    return _profile(BANNED_HABIT, 2, holds=holds)


async def _look_alike(session: AsyncSession, *, holds: bool) -> None:
    """A member who is at least as close to the joiner as the banned sample is."""
    await _add(
        session,
        _member(4000, keystroke_profile=_returning(holds), created_at=_days_ago(10)),
    )


@pytest.mark.parametrize("members", [5, 10, 25])
async def test_way_one_links_a_returning_typist(db_session: AsyncSession, members: int) -> None:
    await _world(db_session, members)
    result = await _check(db_session, ip_hash=IP, keystroke_profile=_returning())
    assert f"evasion_signal:{LINK}:+35" in result.risk_factors
    assert result.decision == HOLD


async def test_way_one_with_holds_does_not_need_the_first_rank(db_session: AsyncSession) -> None:
    await _world(db_session, 25)
    await _look_alike(db_session, holds=True)
    result = await _check(db_session, ip_hash=IP, keystroke_profile=_returning())
    assert LINK in result.risk_factors


async def test_a_pool_of_four_links_nothing(db_session: AsyncSession) -> None:
    await _world(db_session, 4)
    result = await _check(db_session, ip_hash=IP, keystroke_profile=_returning())
    assert LINK not in result.risk_factors


@pytest.mark.parametrize(("look_alike", "linked"), [(False, True), (True, False)])
async def test_way_two_for_a_large_pool_without_holds(
    db_session: AsyncSession, look_alike: bool, linked: bool
) -> None:
    await _world(db_session, 25, holds=False)
    if look_alike:
        await _look_alike(db_session, holds=False)
    result = await _check(db_session, ip_hash=IP, keystroke_profile=_returning(holds=False))
    assert (LINK in result.risk_factors) is linked


@pytest.mark.parametrize(("joiner_holds", "banned_holds"), [(True, False), (False, True)])
async def test_way_two_when_only_one_side_has_holds(
    db_session: AsyncSession, joiner_holds: bool, banned_holds: bool
) -> None:
    await _world(db_session, 25, banned_holds=banned_holds)
    await _look_alike(db_session, holds=joiner_holds)
    result = await _check(
        db_session, ip_hash=IP, keystroke_profile=_returning(holds=joiner_holds)
    )
    assert LINK not in result.risk_factors


async def test_a_small_pool_without_holds_uses_way_one(db_session: AsyncSession) -> None:
    await _world(db_session, 10, holds=False)
    result = await _check(db_session, ip_hash=IP, keystroke_profile=_returning(holds=False))
    assert LINK in result.risk_factors


async def test_members_of_another_chat_never_count(db_session: AsyncSession) -> None:
    await _world(db_session, 25, member_chat=OTHER_CHANNEL)
    result = await _check(db_session, ip_hash=IP, keystroke_profile=_returning())
    assert LINK not in result.risk_factors


@pytest.mark.parametrize("preset", PRESETS)
async def test_the_link_alone_never_holds_or_denies(db_session: AsyncSession, preset: str) -> None:
    await _world(db_session, 10)
    result = await _check(db_session, preset, keystroke_profile=_returning())
    assert result.decision == ADMIT
    assert not any(LINK in factor for factor in result.risk_factors)


# --- Whose sample is the ban's ------------------------------------------------

IDENTITY = 7
LINKED_USER = 1001


async def _linked_world(
    session: AsyncSession, members: int, *, own: dict, linked: dict, holds: bool = True
) -> None:
    """`_world` where the banned account left ``own`` and a linked one a newer ``linked``."""
    old = _days_ago(10)
    await _add(
        session,
        _ban(banned_at=old),
        _member(
            BANNED_USER, fingerprint_hash=FP, identity_id=IDENTITY, keystroke_profile=own,
            status="banned", created_at=_days_ago(12),
        ),
        _member(LINKED_USER, identity_id=IDENTITY, keystroke_profile=linked, created_at=old),
        *[
            _member(
                2000 + i,
                keystroke_profile=_profile(_habit(100 + i), 200 + i, holds=holds),
                created_at=old,
            )
            for i in range(members)
        ],
    )


async def test_a_linked_accounts_newer_sample_does_not_replace_the_banned_ones(
    db_session: AsyncSession,
) -> None:
    await _linked_world(
        db_session, 10, own=_profile(BANNED_HABIT, 3), linked=_profile(_habit(9), 3)
    )
    result = await _check(db_session, ip_hash=IP, keystroke_profile=_returning())
    assert LINK in result.risk_factors


@pytest.mark.parametrize("members", [10, 25])
async def test_a_linked_sample_is_not_used_when_the_banned_account_left_one(
    db_session: AsyncSession, members: int
) -> None:
    holds = members < 20
    await _linked_world(
        db_session, members, holds=holds,
        own=_profile(_habit(9), 3, holds=holds), linked=_returning(holds),
    )
    result = await _check(db_session, ip_hash=IP, keystroke_profile=_returning(holds))
    assert LINK not in result.risk_factors


@pytest.mark.parametrize("members", [10, 25])
async def test_a_linked_sample_stands_in_when_the_banned_account_left_none(
    db_session: AsyncSession, members: int
) -> None:
    holds = members < 20
    await _linked_world(
        db_session, members, holds=holds, own={}, linked=_profile(BANNED_HABIT, 3, holds=holds)
    )
    result = await _check(db_session, ip_hash=IP, keystroke_profile=_returning(holds))
    assert LINK in result.risk_factors


# --- R9d: a copied typing sample ---------------------------------------------


def _noisy(profile: dict) -> dict:
    rng = random.Random(7)
    return {**profile, "rhythm": [v * rng.uniform(0.98, 1.02) for v in profile["rhythm"]]}


_COPIES = {
    "exact": lambda: _profile(BANNED_HABIT, 2),
    "x1.25": lambda: _profile(BANNED_HABIT, 2, scale=1.25),
    "noise": lambda: _noisy(_profile(BANNED_HABIT, 2)),
}


async def _sent(
    session: AsyncSession,
    *,
    user_id: int = 5000,
    days: float = 1,
    channel_id: int = CHANNEL,
    status: str = "approved",
    habit: list = BANNED_HABIT,
) -> None:
    await _add(
        session,
        _member(
            user_id,
            channel_id=channel_id,
            status=status,
            keystroke_profile=_profile(habit, 2),
            created_at=_days_ago(days),
        ),
        pattern_row(
            pattern_from_profile(_profile(habit, 2)),
            telegram_user_id=user_id,
            channel_id=channel_id,
            created_at=_days_ago(days),
        ),
    )


@pytest.mark.parametrize("preset", PRESETS)
@pytest.mark.parametrize("copy", list(_COPIES))
@pytest.mark.parametrize("status", ["approved", "held"])
async def test_a_copied_sample_is_held(
    db_session: AsyncSession, preset: str, copy: str, status: str
) -> None:
    await _sent(db_session, status=status)
    result = await _check(db_session, preset, keystroke_profile=_COPIES[copy]())
    assert result.decision == HOLD
    assert COPY in result.risk_factors
    assert result.matched_ban_id is None


@pytest.mark.parametrize("preset", PRESETS)
async def test_the_first_sender_is_not_affected(db_session: AsyncSession, preset: str) -> None:
    result = await _check(db_session, preset, keystroke_profile=_profile(BANNED_HABIT, 2))
    assert result.decision == ADMIT
    assert COPY not in result.risk_factors


@pytest.mark.parametrize(
    "stored",
    [{"days": 8}, {"channel_id": OTHER_CHANNEL}, {"user_id": JOINER}, {"habit": _habit(9)}],
    ids=["eight_days_old", "another_chat", "own_sample", "another_person"],
)
async def test_what_is_not_a_copy(db_session: AsyncSession, stored: dict) -> None:
    await _sent(db_session, **stored)
    result = await _check(db_session, "strict", keystroke_profile=_profile(BANNED_HABIT, 2))
    assert result.decision == ADMIT
    assert COPY not in result.risk_factors


_OTHER_KINDS = {
    "device_type": {"device_type": "mobile"},
    "capture_method": {"capture_method": "input_timing"},
}


@pytest.mark.parametrize("copy", list(_COPIES))
@pytest.mark.parametrize("declared", list(_OTHER_KINDS))
async def test_a_copy_declared_as_another_kind_is_held(
    db_session: AsyncSession, copy: str, declared: str
) -> None:
    await _sent(db_session)
    sample = {**_COPIES[copy](), **_OTHER_KINDS[declared]}
    result = await _check(db_session, keystroke_profile=sample)
    assert result.decision == HOLD
    assert COPY in result.risk_factors


@pytest.mark.parametrize("declared", list(_OTHER_KINDS))
async def test_two_people_of_different_declared_kinds_are_not_a_copy(
    db_session: AsyncSession, declared: str
) -> None:
    await _sent(db_session, habit=_habit(9))
    sample = {**_profile(BANNED_HABIT, 2), **_OTHER_KINDS[declared]}
    result = await _check(db_session, "strict", keystroke_profile=sample)
    assert result.decision == ADMIT
    assert COPY not in result.risk_factors


@pytest.mark.parametrize(("held", "copied"), [(1, True), (8, False)])
async def test_a_later_held_write_dates_a_sample_stored_before_patterns(
    db_session: AsyncSession, held: int, copied: bool
) -> None:
    await _add(
        db_session,
        _member(
            5000,
            status="held",
            keystroke_profile=_profile(BANNED_HABIT, 2),
            created_at=_days_ago(10),
            held_at=_days_ago(held),
        ),
    )
    await backfill_patterns(db_session)
    result = await _check(db_session, keystroke_profile=_profile(BANNED_HABIT, 2))
    assert (COPY in result.risk_factors) is copied


async def test_a_check_without_typing_data_is_unaffected(db_session: AsyncSession) -> None:
    await _sent(db_session)
    result = await _check(db_session)
    assert result.decision == ADMIT
    assert COPY not in result.risk_factors


def test_the_factor_is_worded_for_admins() -> None:
    assert _humanize_risk_factor(COPY) == "Typing sample copied from another account"


# --- Uniform timing thresholds -----------------------------------------------


def _with_variation(gaps: int, cv: float) -> list[dict]:
    """Events whose ``gaps`` flight times and key-down gaps vary by exactly ``cv``."""
    mean, pairs = 400.0, gaps // 2
    step = cv * mean / math.sqrt(2 * pairs / gaps)
    values = [mean + step] * pairs + [mean - step] * pairs + [mean] * (gaps - 2 * pairs)
    events, down = [{"down": 0.0, "up": 40.0, "flight": 0.0}], 0.0
    for gap in values:
        down += gap
        events.append({"down": down, "up": down + 40, "flight": gap})
    return events


def test_the_threshold_constants() -> None:
    assert (MIN_FLIGHT_CV, MIN_FLIGHT_CV_FULL, FULL_SAMPLE_MIN_GAPS) == (0.08, 0.12, 10)


@pytest.mark.parametrize(
    ("gaps", "cv", "flagged"),
    [
        (10, 0.119, True),
        (10, 0.121, False),
        (30, 0.11, True),
        (9, 0.11, False),
        (9, 0.081, False),
        (9, 0.079, True),
    ],
)
def test_uniform_timing_threshold_depends_on_the_gap_count(
    gaps: int, cv: float, flagged: bool
) -> None:
    events = _with_variation(gaps, cv)
    profile = build_keystroke_profile(events, "desktop")
    assert ("synthetic_keystroke" in keystroke_risk_factors(events)) is flagged
    assert ("synthetic_keystroke" in keystroke_risk_factors_from_profile(profile)) is flagged


def test_the_copy_helpers_are_human_like() -> None:
    assert "synthetic_keystroke" not in keystroke_risk_factors(_events(BANNED_HABIT, 2))
