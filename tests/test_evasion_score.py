"""Combined, explainable ban-evasion evidence scoring."""

from __future__ import annotations

from singulr.services.evasion_score import compute_evasion_signals


def test_household_ip_alone_stays_below_pending() -> None:
    """A shared household IP cannot hold or block someone by itself."""
    signals = compute_evasion_signals(ip_ban_match=True)
    assert sum(points for _, points in signals) == 35


def test_same_ip_moderate_rhythm_sparse_new_account_reaches_review() -> None:
    """The primary second-number scenario combines independent evidence."""
    signals = compute_evasion_signals(
        ip_ban_match=True,
        keystroke_similarity=0.80,
        no_username=True,
        no_profile_photo=True,
    )
    assert sum(points for _, points in signals) >= 70
    assert ("ip_ban_match", 35) in signals
    assert any(name == "moderate_keystroke_similarity" for name, _ in signals)


def test_evasion_score_is_capped_at_100() -> None:
    """Repeated evidence cannot produce misleading scores above 100."""
    signals = compute_evasion_signals(
        ip_ban_match=True,
        ip_velocity=True,
        prior_blocks=10,
        keystroke_similarity=0.91,
        no_username=True,
        no_profile_photo=True,
    )
    assert sum(points for _, points in signals) == 100


def test_flag_band_score_is_between_forty_and_pending() -> None:
    """Moderate combined evidence lands in the FLAG band (40–69), not PENDING."""
    signals = compute_evasion_signals(
        ip_ban_match=True,
        ip_velocity=True,
    )
    score = sum(points for _, points in signals)
    assert 40 <= score < 70
