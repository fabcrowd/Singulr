"""Typing-rhythm decisions over stored keystroke profiles. Pure functions, no database."""

from __future__ import annotations

import math
from typing import Any

from singulr.services.keystroke import (
    MIN_RHYTHM_POSITIONS,
    _same_input_kind,
    comparable_rhythm_similarity,
)

MIN_POOL_MEMBERS = 5
MAX_POOL_MEMBERS = 40
# Positions of a stored vector (`rhythm_vector` and `hold_vector` cap).
MAX_POSITIONS = 64
# A pool that agrees this closely at a position says nothing about scale there.
MIN_SPREAD = 1e-9
COPY_SIMILARITY = 0.98

# Produced by scripts/rhythm_eval.py ("derived thresholds"), from the tuning subjects only, at a
# design false rate of 2%. Keyed by pool size; a size in between uses the next smaller key.
HOLDS_AND_GAPS_THRESHOLDS = {5: 2.53, 10: 1.81, 20: 1.61, 40: 1.55}
GAPS_ONLY_THRESHOLDS = {5: 2.83, 10: 2.11, 20: 1.81, 40: 1.69}


def _logs(values: Any) -> list[float | None]:
    """Log of each positive finite number, None elsewhere, padded to MAX_POSITIONS."""
    if not isinstance(values, (list, tuple)):
        values = []
    out: list[float | None] = []
    for value in values[:MAX_POSITIONS]:
        usable = isinstance(value, (int, float)) and 0 < value < math.inf
        out.append(math.log(value) if usable else None)
    return out + [None] * (MAX_POSITIONS - len(out))


def _count(vector: list[float | None]) -> int:
    return sum(value is not None for value in vector)


def _usable(gaps: list[float | None]) -> bool:
    """Enough gaps, and not all the same.

    Constant timing sits in the middle of any pool, so ordinary people would look close to it.
    The app's similarity refuses such a vector too.
    """
    return _count(gaps) >= MIN_RHYTHM_POSITIONS and len({g for g in gaps if g is not None}) > 1


def _spreads(pool: list[list[float | None]]) -> list[float | None]:
    """Mean absolute deviation of the pool at each position."""
    spreads: list[float | None] = []
    for column in zip(*pool, strict=True):
        values = [v for v in column if v is not None]
        if not values:
            spreads.append(None)
            continue
        mean = sum(values) / len(values)
        spread = sum([abs(v - mean) for v in values]) / len(values)
        spreads.append(spread if spread > MIN_SPREAD else None)
    return spreads


def _distance(a: list, b: list, spreads: list) -> float | None:
    """Mean Manhattan distance with each position scaled by the pool's deviation there."""
    terms = [
        abs(x - y) / s
        for x, y, s in zip(a, b, spreads, strict=True)
        if x is not None and y is not None and s is not None
    ]
    if len(terms) < MIN_RHYTHM_POSITIONS:
        return None
    return sum(terms) / len(terms)


def _vectors(probe: dict, profiles: Any) -> list[tuple[list, list]]:
    """(holds, gaps) of each profile comparable with the probe, in the order given."""
    out = []
    for profile in profiles or []:
        if not isinstance(profile, dict) or not _same_input_kind(probe, profile):
            continue
        gaps = _logs(profile.get("rhythm"))
        if _usable(gaps):
            out.append((_logs(profile.get("holds")), gaps))
    return out


def threshold_for_pool(thresholds: dict[int, float], size: int) -> float:
    """The row for this many members: the largest key that does not exceed the size."""
    return thresholds[max(key for key in thresholds if key <= size)]


def rhythm_links_ban(probe: dict, banned: list[dict], members: list[dict]) -> bool:
    """True when the probe types closer to the banned person than the member pool does.

    Both lists are newest first. Only the newest comparable banned profile is used; the first
    MAX_POOL_MEMBERS comparable members are the pool. The score is how many pool standard
    deviations the banned profile lies under the members' mean distance. Holds are used when
    the probe, that banned profile and at least MIN_POOL_MEMBERS of the pool have them;
    otherwise only gaps are used, on every side.
    """
    if not isinstance(probe, dict):
        return False
    probe_gaps = _logs(probe.get("rhythm"))
    if not _usable(probe_gaps):
        return False
    banned_vectors = _vectors(probe, banned)[:1]
    pool = _vectors(probe, members)[:MAX_POOL_MEMBERS]
    probe_holds = _logs(probe.get("holds"))

    def has_holds(vectors: tuple[list, list]) -> bool:
        return _count(vectors[0]) >= MIN_RHYTHM_POSITIONS

    banned_with_holds = [v for v in banned_vectors if has_holds(v)]
    pool_with_holds = [v for v in pool if has_holds(v)]
    if (
        _count(probe_holds) >= MIN_RHYTHM_POSITIONS
        and banned_with_holds
        and len(pool_with_holds) >= MIN_POOL_MEMBERS
    ):
        thresholds = HOLDS_AND_GAPS_THRESHOLDS
        mine = probe_holds + probe_gaps
        theirs = [holds + gaps for holds, gaps in banned_with_holds]
        others = [holds + gaps for holds, gaps in pool_with_holds]
    else:
        thresholds = GAPS_ONLY_THRESHOLDS
        mine = probe_gaps
        theirs = [gaps for _, gaps in banned_vectors]
        others = [gaps for _, gaps in pool]
    if not theirs or len(others) < MIN_POOL_MEMBERS:
        return False

    spreads = _spreads(others)
    ban_distance = _distance(mine, theirs[0], spreads)
    member_distances = [d for v in others if (d := _distance(mine, v, spreads)) is not None]
    if ban_distance is None or len(member_distances) < MIN_POOL_MEMBERS:
        return False
    mean = sum(member_distances) / len(member_distances)
    deviation = math.sqrt(sum((d - mean) ** 2 for d in member_distances) / len(member_distances))
    if deviation <= 0:
        return False
    threshold = threshold_for_pool(thresholds, len(member_distances))
    return (mean - ban_distance) / deviation > threshold


def _cleaned(profile: dict, key: str) -> dict:
    """Only the gaps, with unusable ones zeroed in place, which the app's similarity skips.

    The device type and capture method are left out: the client declares them, so a replay
    could name another kind each time and never be compared.
    """
    rhythm = profile.get(key)
    if not isinstance(rhythm, (list, tuple)):
        rhythm = []
    return {
        "rhythm": [v if isinstance(v, (int, float)) and 0 < v < math.inf else 0.0 for v in rhythm],
    }


def copied_sample(probe: dict, others: list[dict]) -> dict | None:
    """The first profile the probe is a near-copy of, or None.

    Evidence that one recorded sample was sent again, not evidence of who the person is.

    Compares the gaps between key-down times, which the server works out itself, and the
    client's own gaps; either one reaching the threshold is enough. Each is compared only
    when both profiles carry it, so leaving one out of a replay does not hide the other.
    """
    if not isinstance(probe, dict):
        return None
    for other in others or []:
        if not isinstance(other, dict):
            continue
        # A vector that is missing or too short gives no score.
        for key in ("down_gaps", "rhythm"):
            score = comparable_rhythm_similarity(_cleaned(probe, key), _cleaned(other, key))
            if score is not None and score >= COPY_SIMILARITY:
                return other
    return None
