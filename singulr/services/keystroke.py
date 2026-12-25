"""Keystroke dynamics extraction and similarity matching."""

from __future__ import annotations

import heapq
import math
from typing import Any

from singulr.services.hashing import hash_payload
from singulr.services.keystroke_validation import (
    extract_flight_times,
    flight_coefficient_of_variation,
    gap_flights,
    typing_duration_ms,
)

MIN_RHYTHM_POSITIONS = 20


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value)


def _derived_flights(keystrokes: list[dict[str, Any]]) -> list[float]:
    """Flight times as static/verify.js computes them, from `down` and `up`.

    The gap from the latest key-up at or before this key-down, 0.0 when there is none. An input
    event's `up` equals its `down`, so there this is the gap from the previous event. Empty
    when no event has an `up`.
    """
    if not any(_number(event.get("up")) for event in keystrokes):
        return []
    flights: list[float] = []
    pending: list[float] = []  # key-ups later than every key-down seen so far
    released: float | None = None
    for event in keystrokes:
        down, up = event.get("down"), event.get("up")
        flight = 0.0
        if _number(down):
            while pending and pending[0] <= down:
                latest = heapq.heappop(pending)
                released = latest if released is None else max(released, latest)
            if released is not None:
                flight = max(0.0, float(down - released))
        flights.append(flight)
        if _number(up):
            heapq.heappush(pending, up)
    return flights


def _downsample(values: list[float], max_len: int) -> list[float]:
    if len(values) <= max_len:
        return values
    step = len(values) / max_len
    return [values[int(i * step)] for i in range(max_len)]


def rhythm_vector(keystrokes: list[dict[str, Any]], max_len: int = 64) -> list[float]:
    """Build a normalized timing vector for comparison."""
    flights = extract_flight_times(keystrokes) or _derived_flights(keystrokes)
    if not flights:
        return []
    flights = _downsample(flights, max_len)
    mean = sum(flights) / len(flights)
    if mean <= 0:
        return flights
    return [f / mean for f in flights]


def hold_vector(keystrokes: list[dict[str, Any]], max_len: int = 64) -> list[float]:
    """Per-key hold times in ms, not normalized; 0.0 where an event gives no positive hold.

    One value per event and the same downsampling as ``rhythm_vector``, so positions line up.
    """
    holds = []
    for event in keystrokes:
        down, up = event.get("down"), event.get("up")
        hold = 0.0
        if isinstance(down, (int, float)) and isinstance(up, (int, float)):
            hold = float(up - down)
        holds.append(hold if math.isfinite(hold) and hold > 0 else 0.0)
    return _downsample(holds, max_len)


def down_gap_vector(keystrokes: list[dict[str, Any]], max_len: int = 64) -> list[float]:
    """Gaps between key-down times in ms, not normalized; 0.0 where there is no earlier one.

    One value per event and the same downsampling as ``rhythm_vector``, so positions line up.
    Empty when fewer than two events carry a `down`.
    """
    gaps: list[float] = []
    previous: float | None = None
    downs = 0
    for event in keystrokes:
        down = event.get("down")
        gap = 0.0
        if _number(down):
            downs += 1
            if previous is not None:
                gap = max(0.0, float(down - previous))
            previous = down
        gaps.append(gap)
    return _downsample(gaps, max_len) if downs >= 2 else []


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Cosine similarity between two vectors (0–1 scale)."""
    if not a or not b:
        return 0.0
    length = min(len(a), len(b))
    a_slice = a[:length]
    b_slice = b[:length]
    dot = sum(x * y for x, y in zip(a_slice, b_slice, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a_slice))
    norm_b = math.sqrt(sum(x * x for x in b_slice))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def build_keystroke_profile(
    keystrokes: list[dict[str, Any]],
    device_type: str,
    wpm: float | None = None,
    error_count: int = 0,
    capture_method: str = "key_events",
) -> dict[str, Any]:
    """Package keystroke session into a storable profile."""
    flights = extract_flight_times(keystrokes)
    hold_times = [
        float(e["up"] - e["down"])
        for e in keystrokes
        if "down" in e and "up" in e and e["up"] is not None and e["down"] is not None
    ]
    profile = {
        "device_type": device_type,
        "capture_method": capture_method,
        "rhythm": rhythm_vector(keystrokes),
        "wpm": wpm,
        "error_count": error_count,
        "hold_avg": sum(hold_times) / len(hold_times) if hold_times else None,
        "flight_avg": sum(flights) / len(flights) if flights else None,
        "flight_cv": flight_coefficient_of_variation(gap_flights(flights)),
        "duration_ms": typing_duration_ms(keystrokes),
        "keystroke_count": len(keystrokes),
    }
    holds = hold_vector(keystrokes)
    # Soft keyboards report no holds; their profiles carry none.
    if any(holds):
        profile["holds"] = holds
    down_gaps = down_gap_vector(keystrokes)
    if down_gaps:
        profile["down_gaps"] = down_gaps
    profile["rhythm_hash"] = hash_payload(
        {
            "rhythm": profile["rhythm"],
            "device_type": device_type,
            "capture_method": capture_method,
        }
    )
    return profile


def _same_input_kind(profile_a: dict[str, Any], profile_b: dict[str, Any]) -> bool:
    """True when two profiles share a device type and capture method."""
    return profile_a.get("device_type") == profile_b.get("device_type") and profile_a.get(
        "capture_method", "key_events"
    ) == profile_b.get("capture_method", "key_events")


def comparable_rhythm_similarity(
    profile_a: dict[str, Any], profile_b: dict[str, Any]
) -> float | None:
    """Pearson correlation of log rhythm gaps, or None when not comparable."""
    if not _same_input_kind(profile_a, profile_b):
        return None
    pairs = [
        (math.log(x), math.log(y))
        for x, y in zip(
            profile_a.get("rhythm") or [], profile_b.get("rhythm") or [], strict=False
        )
        if x > 0 and y > 0
    ]
    if len(pairs) < MIN_RHYTHM_POSITIONS:
        return None
    mean_a = sum(x for x, _ in pairs) / len(pairs)
    mean_b = sum(y for _, y in pairs) / len(pairs)
    spread_a = math.sqrt(sum((x - mean_a) ** 2 for x, _ in pairs))
    spread_b = math.sqrt(sum((y - mean_b) ** 2 for _, y in pairs))
    if spread_a == 0 or spread_b == 0:
        return None
    covariance = sum((x - mean_a) * (y - mean_b) for x, y in pairs)
    return covariance / (spread_a * spread_b)


def rhythm_similarity(profile_a: dict[str, Any], profile_b: dict[str, Any]) -> float:
    """Rhythm correlation used by the engine; 0.0 when the profiles are not comparable."""
    score = comparable_rhythm_similarity(profile_a, profile_b)
    return 0.0 if score is None else score


def keystroke_similarity(profile_a: dict[str, Any], profile_b: dict[str, Any]) -> float:
    """Compare two keystroke profiles; device types must match for fair comparison."""
    if not _same_input_kind(profile_a, profile_b):
        return 0.0
    vec_a = profile_a.get("rhythm") or []
    vec_b = profile_b.get("rhythm") or []
    return cosine_similarity(vec_a, vec_b)
