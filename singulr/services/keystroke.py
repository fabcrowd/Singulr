"""Keystroke dynamics extraction and similarity matching."""

from __future__ import annotations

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


def rhythm_vector(keystrokes: list[dict[str, Any]], max_len: int = 64) -> list[float]:
    """Build a normalized timing vector for comparison."""
    flights = extract_flight_times(keystrokes)
    if not flights:
        return []
    if len(flights) > max_len:
        step = len(flights) / max_len
        flights = [flights[int(i * step)] for i in range(max_len)]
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
    if len(holds) > max_len:
        step = len(holds) / max_len
        holds = [holds[int(i * step)] for i in range(max_len)]
    return holds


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
