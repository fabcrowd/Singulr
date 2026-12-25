"""Is a typing sample a copy of one sent before (R9d)? Pure functions, no database.

A sample is kept as a timing pattern: two lists of gaps with the speed taken out, one byte per
gap. One list is worked out here from the key-down times, the other is what the client reports;
a match on either is a copy, so changing one list does not hide the other.

Evidence that one recorded sample was sent again, not evidence of who the person is.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property
from operator import contains, mul
from typing import Any

from singulr.services.keystroke import MIN_RHYTHM_POSITIONS, down_gap_vector, rhythm_vector
from singulr.services.keystroke_validation import MAX_KEYSTROKES

COPY_SIMILARITY = 0.98
# Below this many gaps a sample says little about the person (whole words at a time: the word
# lengths shape it for everyone), so only a nearly identical one is a copy. The value is set
# by scripts/rhythm_eval.py ("Short samples").
FULL_GAPS = 40
SHORT_COPY_SIMILARITY = 0.998
# Key events added to or removed from either sample that do not hide a copy.
MAX_EDITS = 3
# Gaps both samples need before they are lined up with edits. With fewer, the freedom to leave
# some out could make two people's samples look alike, so only position by position counts.
MIN_ALIGNED_GAPS = 40
# Positions of the samples stored before patterns were: they were thinned to this many.
SAMPLED_POSITIONS = 64

# Stored byte: 0 where there is no gap, else 128 + 32 * ln(gap / typical gap), so 1 step is 3%.
_STEPS = 32
_ZERO = 128
_LIMIT = 127
_LINEAR = [0.0, *(math.exp((value - _ZERO) / _STEPS) for value in range(1, 256))]
# Before two samples are lined up they are screened: most gaps of one must have a gap within
# this many steps in the other, at most MAX_EDITS positions away. Copies keep nearly all.
_NEAR_STEPS = 4
_NEAR_SHARE = 0.85
_RUN_SHARE = 0.6
_NEAR = [
    frozenset([0]),
    *(frozenset(range(v - _NEAR_STEPS, v + _NEAR_STEPS + 1)) for v in range(1, 256)),
]
# In squared steps: the largest amount one pair adds, and the price of one edit. An edit costs
# less than a bad pair, so two edits close together are not passed off as a few bad pairs.
_WORST = 400.0
_EDIT = 100.0


def encode(gaps: Any) -> bytes:
    """Gaps in any unit as bytes relative to their typical size; unusable values become 0.

    The typical size is the mean log of the middle half, not the median: typing gaps come in
    clusters, so a few added keys can move the median far.
    """
    if not isinstance(gaps, (list, tuple)):
        return b""
    values = [
        value if isinstance(value, (int, float)) and 0 < value < math.inf else None
        for value in gaps[:MAX_KEYSTROKES]
    ]
    present = sorted(value for value in values if value is not None)
    if not present:
        return b""
    quarter = len(present) // 4
    middle = present[quarter : len(present) - quarter]
    typical = sum(map(math.log, middle)) / len(middle)
    return bytes(
        0
        if value is None
        else _ZERO + max(-_LIMIT, min(_LIMIT, round(_STEPS * (math.log(value) - typical))))
        for value in values
    )


def _thinned(values: bytes) -> bytes:
    """The positions `keystroke._downsample` keeps."""
    if len(values) <= SAMPLED_POSITIONS:
        return values
    step = len(values) / SAMPLED_POSITIONS
    return bytes(values[int(index * step)] for index in range(SAMPLED_POSITIONS))


def _screen(values: bytes) -> list[set[int]]:
    """Per position: the bytes another sample may show near there if it is a copy."""
    return [
        set().union(*(_NEAR[v] for v in values[max(0, i - MAX_EDITS) : i + MAX_EDITS + 1]))
        for i in range(len(values))
    ]


@dataclass(frozen=True)
class Pattern:
    """One sample's two gap lists. ``sampled``: taken from a thinned, older stored sample."""

    down: bytes = b""
    client: bytes = b""
    sampled: bool = False

    @cached_property
    def screens(self) -> tuple[list[set[int]], list[set[int]]]:
        down = _screen(self.down)
        # A phone's two lists are usually the same, and so is their screen.
        return down, down if self.client == self.down else _screen(self.client)

    @cached_property
    def thinned(self) -> Pattern:
        return Pattern(_thinned(self.down), _thinned(self.client), sampled=True)


def pattern_from_events(keystrokes: list[dict[str, Any]]) -> Pattern:
    """Every gap of a submitted sample, none thinned out."""
    return Pattern(
        encode(down_gap_vector(keystrokes, MAX_KEYSTROKES)),
        encode(rhythm_vector(keystrokes, MAX_KEYSTROKES)),
    )


def pattern_from_profile(profile: Any, *, sampled: bool = False) -> Pattern:
    """The pattern of a stored profile's gap lists."""
    if not isinstance(profile, dict):
        return Pattern(sampled=sampled)
    return Pattern(
        encode(profile.get("down_gaps")), encode(profile.get("rhythm")), sampled=sampled
    )


def _similarity(first: list[float], second: list[float]) -> float | None:
    """Pearson correlation, or None for too few pairs or a list that never varies."""
    count = len(first)
    if count < MIN_RHYTHM_POSITIONS:
        return None
    total_a, total_b = sum(first), sum(second)
    spread_a = count * sum(map(mul, first, first)) - total_a * total_a
    spread_b = count * sum(map(mul, second, second)) - total_b * total_b
    if spread_a <= 1e-6 or spread_b <= 1e-6:
        return None
    covariance = count * sum(map(mul, first, second)) - total_a * total_b
    return covariance / math.sqrt(spread_a * spread_b)


def _alike(pairs: list[tuple[float, float]], at_least: float = COPY_SIMILARITY) -> bool:
    """True when the pairs that have a gap on both sides correlate like a copy."""
    present = [(x, y) for x, y in pairs if x and y]
    score = _similarity([x for x, _ in present], [y for _, y in present])
    return score is not None and score >= at_least


def _merged(values: bytes, start: int, count: int) -> float:
    """The one gap that ``count`` neighboring gaps make when the key-downs between them go."""
    if count == 1:
        return values[start]
    total = sum(_LINEAR[v] for v in values[start : start + count])
    return _ZERO + _STEPS * math.log(total) if total else 0


def _moves(first: bytes, second: bytes, i: int, j: int, edits: int):
    """(gaps taken of each, edits used, cost, matched pair) from position (i, j)."""
    left = MAX_EDITS - edits
    rows, columns = len(first) - i, len(second) - j
    if left:
        if rows:
            yield 1, 0, 1, _EDIT, None
        if columns:
            yield 0, 1, 1, _EDIT, None
    if not rows or not columns:
        return
    shapes = [(1, 1)]
    shapes += [(k, 1) for k in range(2, min(left + 1, rows) + 1)]
    shapes += [(1, k) for k in range(2, min(left + 1, columns) + 1)]
    for take_a, take_b in shapes:
        x, y = _merged(first, i, take_a), _merged(second, j, take_b)
        both = bool(x) and bool(y)
        cost = min((x - y) ** 2, _WORST) if both else (0.0 if x == y else _WORST)
        used = take_a + take_b - 2
        yield take_a, take_b, used, cost + used * _EDIT, (x, y)


def _aligned_pairs(first: bytes, second: bytes) -> list[tuple[float, float]] | None:
    """The cheapest way to line the two up with at most MAX_EDITS edits, as matched pairs.

    Only shifts of up to MAX_EDITS positions are looked at, so the work grows with the length.
    """
    start, goal = (0, 0), (len(first), len(second))
    # (i, j) -> {edits used: (cost, previous state, matched pair)}
    best: dict[tuple[int, int], dict[int, tuple]] = {start: {0: (0.0, None, None)}}
    for i in range(len(first) + 1):
        for j in range(max(0, i - MAX_EDITS), min(len(second), i + MAX_EDITS) + 1):
            for edits, (cost, _, _) in best.get((i, j), {}).items():
                for take_a, take_b, used, price, pair in _moves(first, second, i, j, edits):
                    target = (i + take_a, j + take_b)
                    total = edits + used
                    slot = best.setdefault(target, {})
                    if total not in slot or cost + price < slot[total][0]:
                        slot[total] = (cost + price, (i, j, edits), pair)
    if goal not in best:
        return None
    state = (*goal, min(best[goal], key=lambda e: best[goal][e][0]))
    pairs = []
    while state[:2] != start:
        _, previous, pair = best[state[:2]][state[2]]
        if pair:
            pairs.append(pair)
        state = previous
    return pairs


def _near(screen: list[set[int]], other: bytes) -> bool:
    """The screen: cheap, and run on every stored sample."""
    return sum(map(contains, screen, other)) >= _NEAR_SHARE * min(len(screen), len(other))


def _in_runs(first: bytes, second: bytes) -> int:
    """How many gaps of the first sit in a stretch of three near gaps, at one shift.

    Edits move stretches of a copy but leave them whole; unrelated samples have few stretches.
    """
    covered = 0
    for shift in range(-MAX_EDITS, MAX_EDITS + 1):
        here = first[max(0, -shift) :]
        there = second[max(0, shift) :]
        # One byte per position, 1 where the two are near.
        near = int.from_bytes(
            bytes(map(contains, map(_NEAR.__getitem__, here), there)), "little"
        )
        starts = near & (near >> 8) & (near >> 16)
        covered |= (starts | starts << 8 | starts << 16) << (8 * max(0, -shift))
    return covered.bit_count()


def _lined_up_copy(first: bytes, second: bytes) -> bool:
    if abs(len(first) - len(second)) > MAX_EDITS:
        return False
    gaps = min(len(first) - first.count(0), len(second) - second.count(0))
    if gaps < MIN_ALIGNED_GAPS:
        return False
    # Aligning is the costly step, so it is only done where it can succeed.
    if _in_runs(first, second) < _RUN_SHARE * min(len(first), len(second)):
        return False
    pairs = _aligned_pairs(first, second)
    return pairs is not None and _alike(pairs)


def _same_list(screen: list[set[int]], first: bytes, second: bytes, *, edits: bool) -> bool:
    """One gap list against the other sample's, position by position and then lined up."""
    if len(second) < MIN_RHYTHM_POSITIONS or not _near(screen, second):
        return False
    if min(len(first) - first.count(0), len(second) - second.count(0)) < FULL_GAPS:
        return _alike(list(zip(first, second, strict=False)), SHORT_COPY_SIMILARITY)
    if _alike(list(zip(first, second, strict=False))):
        return True
    # At most SAMPLED_POSITIONS of them, spread over the whole sample: noise large enough to
    # pull every gap's correlation just under the threshold can leave these above it.
    if _alike(list(zip(_thinned(first), _thinned(second), strict=False))):
        return True
    return edits and _lined_up_copy(first, second)


def is_copy(probe: Pattern, other: Pattern) -> bool:
    """True when either gap list of the probe is a near-copy of the other sample's.

    A thinned older sample is compared position by position only: which gaps it kept
    depends on how many there were.
    """
    if other.sampled:
        probe = probe.thinned
    down, client = probe.screens
    edits = not other.sampled
    if _same_list(down, probe.down, other.down, edits=edits):
        return True
    # A phone reports the gaps the server works out: the same two lists need no second look.
    if probe.client == probe.down and other.client == other.down:
        return False
    return _same_list(client, probe.client, other.client, edits=edits)


def find_copy(probe: Pattern, others: Iterable[Pattern]) -> Pattern | None:
    """The first of the stored samples the probe is a near-copy of, or None."""
    return next((other for other in others if is_copy(probe, other)), None)
