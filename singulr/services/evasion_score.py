"""Explainable combined evidence for suspected second-account ban evasion."""

from __future__ import annotations

def compute_evasion_signals(
    *,
    ip_ban_match: bool = False,
    device_profile_ban_match: bool = False,
    shared_fingerprint_ban_match: bool = False,
    rhythm_ranks_linked_ban: bool = False,
    ip_velocity: bool = False,
    prior_blocks: int = 0,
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
    if device_profile_ban_match and ip_ban_match:
        candidates.append(("device_profile_ban_match", 35))
    if shared_fingerprint_ban_match:
        candidates.append(("shared_fingerprint_ban_match", 40))
    if rhythm_ranks_linked_ban:
        candidates.append(("rhythm_ranks_linked_ban", 35))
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
