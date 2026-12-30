"""Unit tests for structured admin log channel message bodies."""

from __future__ import annotations

from singulr.services.telegram_actions import (
    _build_log_body,
    format_elevated_risk_body,
    format_watcher_match_body,
    truncate_fingerprint_hash,
)

_SAMPLE_FINGERPRINT = "0x" + "ab" * 32


def test_truncate_fingerprint_hash_short_value_unchanged() -> None:
    """Short hashes are not truncated."""
    short = "0xabc123"
    assert truncate_fingerprint_hash(short) == short


def test_truncate_fingerprint_hash_long_value() -> None:
    """Long hashes show an 18-character prefix with ellipsis."""
    assert truncate_fingerprint_hash(_SAMPLE_FINGERPRINT) == f"{_SAMPLE_FINGERPRINT[:18]}..."


def test_format_elevated_risk_includes_user_factors_and_score() -> None:
    """Elevated-risk logs include user id, humanized signals, and parsed similarity score."""
    body = format_elevated_risk_body(
        user_id=424242,
        reason="Elevated risk - review recommended",
        risk_factors=["ip_hash_match", "keystroke_similarity:0.87"],
    )
    assert "User ID: 424242" in body
    assert "Reason: Elevated risk - review recommended" in body
    assert "Signals:" in body
    assert "Typing rhythm similarity to banned user: 87%" in body
    assert "Risk score: 87%" in body


def test_network_ban_factor_renders_origin_story() -> None:
    """network_ban factors read as human origin lines on admin cards."""
    body = format_elevated_risk_body(
        user_id=424243,
        reason="Cross-channel network history requires review",
        risk_factors=["network_ban:scam_fraud:high", "network_ban:ban_evasion:permanent"],
    )
    assert "Banned in another chat: scam fraud (high)" in body
    assert "Banned in another chat: ban evasion (permanent)" in body


def test_evasion_score_renders_signal_breakdown() -> None:
    """Combined evasion evidence is readable and uses a 0-100 score."""
    body = format_elevated_risk_body(
        user_id=424244,
        reason="Combined ban-evasion evidence requires review",
        risk_factors=[
            "evasion_signal:ip_ban_match:+35",
            "evasion_signal:moderate_keystroke_similarity:+21",
            "evasion_score:71",
        ],
    )
    assert "IP address matches an active ban (+35)" in body
    assert "Same-device typing rhythm resembles a banned user (+21)" in body
    assert "Ban-evasion evidence score: 71/100" in body


def test_ban_history_line_includes_origin_channel() -> None:
    """Local ban history lines name this chat by its title, never by its id."""
    from singulr.models import Ban
    from singulr.services.ban_history import format_ban_history_list

    ban = Ban(
        telegram_user_id=1,
        fingerprint_hash="0x" + "9a" * 32,
        reason="spamming links",
        channel_id=-1002000000333,
        username_snapshot="former_handle",
        display_name_snapshot="Former Name",
    )
    line = format_ban_history_list([ban], channel_id=-1002000000333, title="Harbor")
    assert 'in "Harbor"' in line
    assert "-1002000000333" not in line
    assert "@former_handle / Former Name" in line


def test_the_ban_card_gives_the_reason_and_no_hash() -> None:
    """Ban-evasion logs include user id and reason, and no hash."""
    body = _build_log_body(
        "BLOCKED",
        body=None,
        user_id=999,
        reason="Known banned device fingerprint",
        risk_factors=None,
        fingerprint_hash=_SAMPLE_FINGERPRINT,
        match_score=None,
        ban_fingerprint=None,
    )
    assert "User ID: 999" in body
    assert "Reason: Known banned device fingerprint" in body
    assert _SAMPLE_FINGERPRINT[:10] not in body


def test_format_watcher_match_includes_score_and_ban_fingerprint() -> None:
    """Watcher match logs include user id, score, reason, and ban fingerprint."""
    body = format_watcher_match_body(
        user_id=555,
        score=0.91,
        reason="stylometry_match",
        ban_fingerprint=_SAMPLE_FINGERPRINT,
    )
    assert "User ID: 555" in body
    assert "Match score: 91%" in body
    assert "Reason: stylometry_match" in body
    assert f"Ban fingerprint: {_SAMPLE_FINGERPRINT[:18]}..." in body


def test_build_log_body_routes_structured_event_types() -> None:
    """log_to_channel body builder selects the correct formatter per event."""
    elevated = _build_log_body(
        "ELEVATED_RISK",
        body=None,
        user_id=1,
        reason="hold",
        risk_factors=["ip_velocity"],
        fingerprint_hash=None,
        match_score=None,
        ban_fingerprint=None,
    )
    assert "User ID: 1" in elevated
    assert "Signals:" in elevated

    evasion = _build_log_body(
        "BAN_EVASION",
        body=None,
        user_id=2,
        reason="Known banned device fingerprint",
        risk_factors=None,
        fingerprint_hash=_SAMPLE_FINGERPRINT,
        match_score=None,
        ban_fingerprint=None,
    )
    assert "Fingerprint:" not in evasion

    watcher = _build_log_body(
        "WATCHER_MATCH",
        body=None,
        user_id=3,
        reason="stylometry_match",
        risk_factors=None,
        fingerprint_hash=None,
        match_score=0.8,
        ban_fingerprint=_SAMPLE_FINGERPRINT,
    )
    assert "Match score: 80%" in watcher
