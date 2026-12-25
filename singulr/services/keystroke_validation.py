"""Keystroke plausibility checks for verify submit."""

from __future__ import annotations

import json
import math
from typing import Any

MAX_KEYSTROKES = 500
MAX_SUBMIT_BODY_BYTES = 65_536
MIN_TYPING_DURATION_MS = 3_000
MIN_FLIGHT_CV = 0.08


def extract_flight_times(keystrokes: list[dict[str, Any]]) -> list[float]:
    """Extract inter-key flight times in milliseconds from raw events."""
    flights: list[float] = []
    for event in keystrokes:
        flight = event.get("flight")
        if flight is not None and isinstance(flight, (int, float)):
            flights.append(float(flight))
    return flights


def flight_coefficient_of_variation(flights: list[float]) -> float | None:
    """Return coefficient of variation for flight times, or None when undefined."""
    if len(flights) < 2:
        return None
    mean = sum(flights) / len(flights)
    if mean <= 0:
        return None
    variance = sum((value - mean) ** 2 for value in flights) / len(flights)
    return math.sqrt(variance) / mean


def gap_flights(flights: list[float]) -> list[float]:
    """Flight times without the first event's 0, which has no gap before it."""
    return flights[1:] if flights[:1] == [0.0] else flights


def down_gap_cv(keystrokes: list[dict[str, Any]]) -> float | None:
    """Variation of the gaps between key-downs, worked out here and not by the client."""
    downs = [e["down"] for e in keystrokes if isinstance(e.get("down"), (int, float))]
    return flight_coefficient_of_variation(
        [float(later - earlier) for earlier, later in zip(downs, downs[1:], strict=False)]
    )


def typing_duration_ms(keystrokes: list[dict[str, Any]]) -> float | None:
    """Estimate session duration from the last key-up or key-down timestamp."""
    timestamps: list[float] = []
    for event in keystrokes:
        for field in ("up", "down"):
            value = event.get(field)
            if isinstance(value, (int, float)):
                timestamps.append(float(value))
    if not timestamps:
        return None
    return max(timestamps) - min(timestamps)


def is_synthetic_keystroke_rhythm(keystrokes: list[dict[str, Any]]) -> bool:
    """True when inter-key flight times or key-down gaps are unnaturally uniform."""
    flights = gap_flights(extract_flight_times(keystrokes))
    variations = [flight_coefficient_of_variation(flights) if len(flights) >= 4 else None]
    if len(keystrokes) >= 4:
        variations.append(down_gap_cv(keystrokes))
    return any(cv is not None and cv < MIN_FLIGHT_CV for cv in variations)


def is_too_fast_typing(keystrokes: list[dict[str, Any]]) -> bool:
    """True when the typed session completes faster than a human floor."""
    if len(keystrokes) < 3:
        return False
    duration = typing_duration_ms(keystrokes)
    return duration is not None and duration < MIN_TYPING_DURATION_MS


def keystroke_risk_factors(keystrokes: list[dict[str, Any]]) -> list[str]:
    """Return risk factor labels for implausible keystroke sessions."""
    factors: list[str] = []
    if is_synthetic_keystroke_rhythm(keystrokes):
        factors.append("synthetic_keystroke")
    if is_too_fast_typing(keystrokes):
        factors.append("too_fast_verify")
    return factors


def keystroke_risk_factors_from_profile(profile: dict[str, Any]) -> list[str]:
    """Derive keystroke risk labels from a built keystroke profile."""
    factors: list[str] = []
    # The capture method is the client's claim, so it skips no check.
    if profile.get("keystroke_count", 0) >= 4:
        variations = (profile.get("flight_cv"), profile.get("down_gap_cv"))
        if any(cv is not None and cv < MIN_FLIGHT_CV for cv in variations):
            factors.append("synthetic_keystroke")
    duration = profile.get("duration_ms")
    if profile.get("keystroke_count", 0) >= 3 and duration is not None and duration < MIN_TYPING_DURATION_MS:
        factors.append("too_fast_verify")
    return factors


def submit_body_too_large(payload: dict[str, Any]) -> bool:
    """True when serialized submit JSON exceeds the configured byte cap."""
    return len(json.dumps(payload, separators=(",", ":")).encode()) > MAX_SUBMIT_BODY_BYTES
