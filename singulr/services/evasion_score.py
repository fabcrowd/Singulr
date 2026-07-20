"""Explainable combined evidence for suspected second-account ban evasion."""

from __future__ import annotations

MIN_MODERATE_KEYSTROKE_SIMILARITY = 0.70
MAX_MODERATE_KEYSTROKE_SIMILARITY = 0.92


def _keystroke_points(similarity: float) -> int:
    """Scale moderate same-device rhythm similarity from 10 to 35 points."""
    if similarity < MIN_MODERATE_KEYSTROKE_SIMILARITY:
        return 0
    bounded = min(similarity, MAX_MODERATE_KEYSTROKE_SIMILARITY)
    ratio = (bounded - MIN_MODERATE_KEYSTROKE_SIMILARITY) / (
        MAX_MODERATE_KEYSTROKE_SIMILARITY - MIN_MODERATE_KEYSTROKE_SIMILARITY
    )
    return round(10 + ratio * 25)


def compute_evasion_signals(
    *,
    ip_ban_match: bool = False,
    ip_velocity: bool = False,
    prior_blocks: int = 0,
    keystroke_similarity: float = 0.0,
    no_username: bool = False,
    no_profile_photo: bool = False,
) -> list[tuple[str, int]]:
    """Return named evidence signals capped to a 0-100 total.

    Circumstantial account signals are deliberately weak. They only become
    actionable when corroborated by a banned IP and same-device typing rhythm.
    """
    candidates: list[tuple[str, int]] = []
    if ip_ban_match:
        candidates.append(("ip_ban_match", 35))
    rhythm_points = _keystroke_points(keystroke_similarity)
    if rhythm_points:
        candidates.append(("moderate_keystroke_similarity", rhythm_points))
    if ip_velocity:
        candidates.append(("ip_velocity", 10))
    if prior_blocks:
        candidates.append(("prior_blocks", min(prior_blocks * 10, 20)))
    if no_username:
        candidates.append(("no_username", 7))
    if no_profile_photo:
        candidates.append(("no_profile_photo", 8))

    signals: list[tuple[str, int]] = []
    remaining = 100
    for name, points in candidates:
        awarded = min(points, remaining)
        if awarded:
            signals.append((name, awarded))
            remaining -= awarded
        if remaining == 0:
            break
    return signals
