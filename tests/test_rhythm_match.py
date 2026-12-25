"""Rhythm matching and copy detection over stored keystroke profiles."""

from __future__ import annotations

import math
import random

from singulr.services.copy_match import is_copy, pattern_from_profile
from singulr.services.keystroke import build_keystroke_profile
from singulr.services.rhythm_match import (
    GAPS_ONLY_THRESHOLDS,
    HOLDS_AND_GAPS_THRESHOLDS,
    MIN_POOL_MEMBERS,
    rhythm_links_ban,
    threshold_for_pool,
)

_LENGTH = 60


def copied_sample(probe: dict, others: list[dict]) -> dict | None:
    """The first profile whose timing pattern the probe's is a copy of, or None."""
    pattern = pattern_from_profile(probe)
    return next((o for o in others if is_copy(pattern, pattern_from_profile(o))), None)


def _habit(seed: int) -> list[tuple[float, float]]:
    """(gap, hold) in ms for every position of one synthetic typist."""
    rng = random.Random(seed)
    return [(rng.uniform(100, 500), rng.uniform(60, 140)) for _ in range(_LENGTH)]


def _events(habit: list, seed: int, jitter: float = 0.15, scale: float = 1.0) -> list[dict]:
    rng = random.Random(seed)
    events, down = [], 0.0
    for index, (gap, hold) in enumerate(habit):
        flight = gap * scale * rng.uniform(1 - jitter, 1 + jitter) if index else 0.0
        down += flight
        up = down + hold * scale * rng.uniform(1 - jitter, 1 + jitter)
        events.append({"key": "a", "down": down, "up": up, "flight": flight})
    return events


def _profile(habit: list, seed: int, *, holds: bool = True, **kwargs) -> dict:
    device = kwargs.pop("device", "desktop")
    profile = build_keystroke_profile(_events(habit, seed, **kwargs), device)
    if not holds:
        del profile["holds"]
    return profile


def _pool(count: int, **kwargs) -> list[dict]:
    return [_profile(_habit(100 + i), 200 + i, **kwargs) for i in range(count)]


BANNED_HABIT = _habit(1)


def _links(probe_holds=True, banned_holds=True, members=None) -> bool:
    return rhythm_links_ban(
        _profile(BANNED_HABIT, 2, holds=probe_holds),
        [_profile(BANNED_HABIT, 3, holds=banned_holds)],
        _pool(20) if members is None else members,
    )


def test_profile_stores_holds_without_changing_the_hash() -> None:
    events = _events(BANNED_HABIT, 2)
    profile = build_keystroke_profile(events, "desktop")
    without_holds = build_keystroke_profile([{**e, "up": e["down"]} for e in events], "desktop")

    assert len(profile["holds"]) == len(profile["rhythm"]) == _LENGTH
    assert profile["holds"][0] == events[0]["up"] - events[0]["down"]
    assert "holds" not in without_holds
    assert profile["rhythm_hash"] == without_holds["rhythm_hash"]


def test_holds_are_capped_like_the_rhythm() -> None:
    profile = build_keystroke_profile(_events(_habit(5) * 3, 1), "desktop")

    assert len(profile["holds"]) == len(profile["rhythm"]) == 64


def test_links_the_same_typist_and_not_another() -> None:
    banned = [_profile(BANNED_HABIT, 3)]

    assert rhythm_links_ban(_profile(BANNED_HABIT, 2), banned, _pool(20))
    assert not rhythm_links_ban(_profile(_habit(9), 2), banned, _pool(20))


def test_old_profiles_without_holds_fall_back_to_gaps() -> None:
    assert _links(probe_holds=False)
    assert _links(banned_holds=False)
    assert _links(members=_pool(20, holds=False))
    assert _links(probe_holds=False, banned_holds=False, members=_pool(20, holds=False))


def test_mixed_old_and_new_profiles() -> None:
    assert _links(members=_pool(10) + _pool(10, holds=False))
    # Too few members with holds for a pool of their own.
    assert _links(members=_pool(3) + _pool(20, holds=False))


def test_only_the_newest_comparable_banned_profile_is_used() -> None:
    probe, pool = _profile(BANNED_HABIT, 2), _pool(20)
    same, other = _profile(BANNED_HABIT, 3), _profile(_habit(9), 3)

    assert rhythm_links_ban(probe, [same, other], pool)
    assert not rhythm_links_ban(probe, [other, same], pool)
    # A newer profile of another device is not comparable, so the next one is the newest.
    mobile = _profile(_habit(9), 3, device="mobile")
    assert rhythm_links_ban(probe, [mobile, same, other], pool)


def test_pool_below_the_minimum_gives_no_link() -> None:
    assert MIN_POOL_MEMBERS == 5
    assert not _links(members=_pool(4))
    assert _links(members=_pool(5))


def test_a_pool_size_uses_the_next_smaller_row() -> None:
    for table in (HOLDS_AND_GAPS_THRESHOLDS, GAPS_ONLY_THRESHOLDS):
        for size, key in ((5, 5), (9, 5), (10, 10), (19, 10), (20, 20), (39, 20), (40, 40)):
            assert threshold_for_pool(table, size) == table[key]


def test_other_device_or_capture_method_is_not_comparable() -> None:
    probe = _profile(BANNED_HABIT, 2)
    banned = [_profile(BANNED_HABIT, 3)]
    mobile = _profile(BANNED_HABIT, 3, device="mobile")

    assert not rhythm_links_ban(probe, [mobile], _pool(20))
    assert not rhythm_links_ban(probe, banned, _pool(20, device="mobile"))
    assert not rhythm_links_ban(probe, [{**banned[0], "capture_method": "input_timing"}], _pool(20))
    # A copy is the exception: the client declares these, so they do not hide a replay.
    assert copied_sample(probe, [{**probe, "device_type": "mobile"}]) is not None


def test_exact_rescaled_and_noisy_copies_are_found() -> None:
    original = _profile(BANNED_HABIT, 2)
    others = [*_pool(5), original]

    for copy in (
        _profile(BANNED_HABIT, 2),
        _profile(BANNED_HABIT, 2, scale=1.25),
        _profile(BANNED_HABIT, 2, scale=0.8),
    ):
        assert copied_sample(copy, others) is original

    rng = random.Random(7)
    noisy = {**original, "rhythm": [v * rng.uniform(0.98, 1.02) for v in original["rhythm"]]}
    assert copied_sample(noisy, others) is original


def test_two_human_samples_of_one_typist_are_not_a_copy() -> None:
    first = _profile(BANNED_HABIT, 2)
    second = _profile(BANNED_HABIT, 3)

    assert copied_sample(second, [first]) is None
    assert copied_sample(second, _pool(20)) is None


def test_unusable_values_never_raise() -> None:
    good = _profile(BANNED_HABIT, 2)
    bad_values = [None, "x", math.nan, math.inf, -1.0, 0.0]
    bad = (
        None,
        {},
        {**good, "rhythm": None, "down_gaps": None, "holds": None},
        {**good, "rhythm": [], "down_gaps": [], "holds": []},
        {**good, "rhythm": good["rhythm"][:19], "down_gaps": good["down_gaps"][:19]},
        {**good, "rhythm": [0.0] * _LENGTH, "down_gaps": [0.0] * _LENGTH, "holds": [0.0] * _LENGTH},
        {
            **good,
            "rhythm": (bad_values * _LENGTH)[:_LENGTH],
            "down_gaps": (bad_values * _LENGTH)[:_LENGTH],
        },
        {
            **good,
            "rhythm": [1.0] * _LENGTH,
            "down_gaps": [1.0] * _LENGTH,
            "holds": [100.0] * _LENGTH,
        },
    )
    for profile in bad:
        assert rhythm_links_ban(profile, [good], _pool(5)) is False
        assert rhythm_links_ban(good, [profile], _pool(5)) is False
        assert rhythm_links_ban(good, [good], [profile] * 5) is False
        assert copied_sample(profile, [good]) is None
        assert copied_sample(good, [profile]) is None
    assert rhythm_links_ban(good, [], _pool(5)) is False
    assert copied_sample(good, []) is None


def test_only_the_newest_forty_members_are_the_pool() -> None:
    # Forty members who type like the probe push the older, different ones out of the pool.
    look_alikes = [_profile(BANNED_HABIT, 300 + i) for i in range(40)]

    assert _links()
    assert not _links(members=look_alikes + _pool(20))
