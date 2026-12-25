"""Unit tests for known-bad registry matching."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import Ban, IPSession, Profile, StylometryProfile, VerificationToken
from singulr.config import get_settings
from singulr.services.channel_policy import EffectivePolicy
from singulr.services.join_velocity import record_join_request, reset_join_velocity_tracker
from singulr.services.keystroke import build_keystroke_profile, keystroke_similarity
from singulr.services.blockchain import ChainUnavailableError
from singulr.services.matching import Decision, check_known_bad
from singulr.services.stylometry import extract_features, merge_feature_vectors, stylometry_similarity

_AUTHOR_A_MESSAGES = [
    "lol yeah",
    "nah idk",
    "whatever man",
    "yeah sure lol",
]
_MEDIUM_STYLO_MESSAGES = ["nah", "idk"]


def _merged_stylometry(messages: list[str]) -> dict[str, float]:
    """Build an averaged stylometry vector from sample messages."""
    return merge_feature_vectors([extract_features(message) for message in messages])

_SAMPLE_KEYSTROKES = [
    {"key": "W", "down": 0, "up": 80, "flight": 0},
    {"key": "e", "down": 120, "up": 190, "flight": 40},
    {"key": "l", "down": 250, "up": 310, "flight": 60},
]

_BANNED_KEYSTROKES = [
    {"key": "W", "down": 0, "up": 80, "flight": 0},
    {"key": "e", "down": 120, "up": 190, "flight": 40},
    {"key": "l", "down": 250, "up": 310, "flight": 60},
    {"key": "c", "down": 380, "up": 450, "flight": 70},
    {"key": "o", "down": 520, "up": 590, "flight": 70},
    {"key": "m", "down": 660, "up": 730, "flight": 70},
    {"key": "e", "down": 800, "up": 870, "flight": 70},
    {"key": "!", "down": 940, "up": 1010, "flight": 70},
]

_MEDIUM_SIM_KEYSTROKES = [
    {"key": "W", "down": 0, "up": 80, "flight": 0},
    {"key": "e", "down": 200, "up": 270, "flight": 120},
    {"key": "l", "down": 450, "up": 520, "flight": 180},
    {"key": "c", "down": 700, "up": 770, "flight": 30},
    {"key": "o", "down": 850, "up": 920, "flight": 150},
    {"key": "m", "down": 1100, "up": 1170, "flight": 50},
    {"key": "e", "down": 1300, "up": 1370, "flight": 200},
    {"key": "!", "down": 1600, "up": 1670, "flight": 80},
]

_DEFAULT_POLICY = EffectivePolicy(
    channel_id=42,
    security_preset="balanced",
    ban_evasion_auto_deny_threshold=0.92,
    local_similarity_flag_threshold=0.85,
    network_registry_mode="read",
    share_bans_to_network=False,
    network_auto_reject_categories=["scam_fraud", "raid_coordination"],
    instant_ban_categories=["impersonation", "bot_abuse"],
    social_profiling_enabled=True,
    social_api_fail_mode="fail_open",
    social_pending_score_threshold=40,
    social_external_api_enabled=False,
    admin_ops_chat_id=None,
    automation_flag_mode="flag",
    ai_pending_score_threshold=50,
)


def _chain_mock(*, banned: bool = False) -> MagicMock:
    chain = MagicMock()
    chain.is_banned = AsyncMock(return_value=banned)
    chain.get_reputation = AsyncMock(return_value={"score": 0, "active_bans": 0})
    chain.get_ban_history = AsyncMock(return_value=[])
    return chain


@pytest.mark.asyncio
async def test_blocks_known_banned_user_id(db_session: AsyncSession) -> None:
    """Exact telegram user id match blocks immediately."""
    db_session.add(
        Ban(
            telegram_user_id=111,
            fingerprint_hash="0x" + "a" * 64,
            reason="spam",
        )
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=111,
        fingerprint_hash="0x" + "b" * 64,
        ip_hash=None,
    )

    assert result.decision == Decision.BLOCK
    assert "exact_user_id_match" in result.risk_factors


@pytest.mark.asyncio
async def test_blocks_known_banned_fingerprint(db_session: AsyncSession) -> None:
    """A banned fingerprint from the same IP blocks even for a new user id."""
    fingerprint = "0x" + "c" * 64
    db_session.add(
        Ban(
            telegram_user_id=9001,
            fingerprint_hash=fingerprint,
            ip_hash="0x" + "1c" * 32,
            reason="prior_ban",
        )
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=9002,
        fingerprint_hash=fingerprint,
        ip_hash="0x" + "1c" * 32,
    )

    assert result.decision == Decision.BLOCK
    assert "exact_fingerprint_match" in result.risk_factors


@pytest.mark.asyncio
async def test_approves_clean_user(db_session: AsyncSession) -> None:
    """Users with no ban signals are approved."""
    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=333,
        fingerprint_hash="0x" + "d" * 64,
        ip_hash=None,
    )

    assert result.decision == Decision.APPROVE
    assert result.reason == "Clean"
    assert result.risk_factors == []


@pytest.mark.asyncio
async def test_join_burst_adds_risk_factor_at_verify(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """High join velocity during a burst adds a join_burst risk factor."""
    monkeypatch.setenv("JOIN_BURST_THRESHOLD", "2")
    get_settings.cache_clear()
    reset_join_velocity_tracker()
    channel_id = -100200
    record_join_request(channel_id)
    record_join_request(channel_id)

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=333,
        fingerprint_hash="0x" + "d" * 64,
        ip_hash=None,
        channel_id=channel_id,
        policy=_DEFAULT_POLICY,
    )

    assert "join_burst:2" in result.risk_factors
    assert result.decision == Decision.APPROVE


@pytest.mark.asyncio
async def test_webdriver_is_denied_under_strict_preset(
    db_session: AsyncSession,
) -> None:
    """Strict denies a webdriver browser even when the automation mode says pending."""
    from dataclasses import replace

    policy = replace(
        _DEFAULT_POLICY,
        security_preset="strict",
        automation_flag_mode="pending",
        ai_pending_score_threshold=25,
    )

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=334,
        fingerprint_hash="0x" + "f" * 64,
        ip_hash=None,
        env_flags={"webdriver": True, "headless_ua": False},
        policy=policy,
    )

    assert result.decision == Decision.BLOCK
    assert "automation_score:30" in result.risk_factors
    assert result.reason == "Automation signals detected"


@pytest.mark.asyncio
async def test_high_keystroke_similarity_alone_admits(db_session: AsyncSession) -> None:
    """Typing rhythm alone never holds or denies."""
    fingerprint = "0x" + "e" * 64
    banned_profile = _long_profile(_LONG_GAPS)
    evasion_profile = _long_profile(_LONG_GAPS)
    assert keystroke_similarity(banned_profile, evasion_profile) >= 0.92
    db_session.add(
        Ban(
            telegram_user_id=8001,
            fingerprint_hash=fingerprint,
            reason="banned",
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=8001,
            fingerprint_hash=fingerprint,
            keystroke_profile=banned_profile,
            device_type="desktop",
            # Older than the seven days in which R9d looks for copied samples.
            created_at=datetime.now(UTC) - timedelta(days=10),
        )
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=8002,
        fingerprint_hash="0x" + "f" * 64,
        ip_hash=None,
        keystroke_profile=evasion_profile,
        policy=_DEFAULT_POLICY,
    )

    assert result.decision == Decision.APPROVE


_LONG_GAPS = [90, 210, 130, 340, 75, 260, 180, 410, 120, 300, 95, 230] * 2


def _long_profile(gaps: list[int], device_type: str = "desktop") -> dict:
    """A rhythm long enough to be comparable."""
    events = [
        {"down": sum(gaps[: i + 1]), "up": sum(gaps[: i + 1]) + 40, "flight": gap}
        for i, gap in enumerate(gaps)
    ]
    return build_keystroke_profile(events, device_type)


def _other_members() -> list[Profile]:
    """Twenty members whose rhythms differ from ``_LONG_GAPS``."""
    return [
        Profile(
            telegram_user_id=6000 + n,
            channel_id=42,
            fingerprint_hash=f"0x{n:064x}",
            keystroke_profile=_long_profile(_LONG_GAPS[n % 11 + 1 :] + _LONG_GAPS[: n % 11 + 1]),
            device_type="desktop",
        )
        for n in range(20)
    ]


@pytest.mark.asyncio
async def test_keystroke_match_checks_all_device_profiles_on_banned_identity(
    db_session: AsyncSession,
) -> None:
    """A desktop rejoin is compared to the banned person's desktop profile."""
    banned_user_id = 8201
    identity_id = "identity-dual-device"
    mobile_fingerprint = "0x" + "31" * 32
    desktop_fingerprint = "0x" + "32" * 32
    db_session.add_all(
        [
            Ban(
                telegram_user_id=banned_user_id,
                fingerprint_hash=mobile_fingerprint,
                ip_hash="0x" + "34" * 32,
                reason="banned",
            ),
            *_other_members(),
            Profile(
                telegram_user_id=banned_user_id,
                identity_id=identity_id,
                fingerprint_hash=mobile_fingerprint,
                keystroke_profile=build_keystroke_profile(
                    _MEDIUM_SIM_KEYSTROKES, "mobile"
                ),
                device_type="mobile",
            ),
            Profile(
                telegram_user_id=banned_user_id,
                identity_id=identity_id,
                fingerprint_hash=desktop_fingerprint,
                keystroke_profile=_long_profile(_LONG_GAPS),
                device_type="desktop",
            ),
        ]
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=8202,
        fingerprint_hash="0x" + "33" * 32,
        ip_hash="0x" + "34" * 32,
        keystroke_profile=_long_profile(_LONG_GAPS),
        channel_id=42,
        policy=_DEFAULT_POLICY,
    )

    assert result.decision == Decision.PENDING
    assert result.matched_ban_id is not None
    assert "rhythm_ranks_linked_ban" in result.risk_factors


@pytest.mark.asyncio
async def test_medium_keystroke_similarity_alone_admits(db_session: AsyncSession) -> None:
    """Medium similarity to a banned profile is not evidence on its own."""
    fingerprint = "0x" + "e1" * 32
    banned_profile = _long_profile(_LONG_GAPS)
    evasion_profile = _long_profile(_LONG_GAPS[1:] + _LONG_GAPS[:1])
    assert keystroke_similarity(banned_profile, evasion_profile) < 0.92
    db_session.add(
        Ban(
            telegram_user_id=8011,
            fingerprint_hash=fingerprint,
            reason="banned",
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=8011,
            fingerprint_hash=fingerprint,
            keystroke_profile=banned_profile,
            device_type="desktop",
        )
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=8012,
        fingerprint_hash="0x" + "f1" * 32,
        ip_hash=None,
        keystroke_profile=evasion_profile,
        policy=_DEFAULT_POLICY,
    )

    assert result.decision == Decision.APPROVE


@pytest.mark.asyncio
async def test_combined_evidence_holds_second_number_scenario(
    db_session: AsyncSession,
) -> None:
    """Banned IP + rhythm ranking that ban first + sparse new profile combine to PENDING."""
    fingerprint = "0x" + "e2" * 32
    ip_hash = "0x" + "99" * 32
    banned_profile = _long_profile(_LONG_GAPS)
    evasion_profile = _long_profile(_LONG_GAPS)
    db_session.add_all(_other_members())
    ban = Ban(
        telegram_user_id=8021,
        fingerprint_hash=fingerprint,
        ip_hash=ip_hash,
        reason="banned",
    )
    db_session.add_all(
        [
            ban,
            Profile(
                telegram_user_id=8021,
                fingerprint_hash=fingerprint,
                keystroke_profile=banned_profile,
                device_type="desktop",
            ),
        ]
    )
    await db_session.commit()
    token_row = VerificationToken(
        token="combined-evidence-token",
        telegram_user_id=8022,
        channel_id=42,
        expires_at=datetime.now(UTC),
        join_username=None,
        join_has_profile_photo=False,
    )

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=8022,
        fingerprint_hash="0x" + "e3" * 32,
        ip_hash=ip_hash,
        keystroke_profile=evasion_profile,
        token_row=token_row,
        channel_id=42,
        policy=_DEFAULT_POLICY,
    )

    assert result.decision == Decision.PENDING
    assert result.reason == "Combined ban-evasion evidence requires review"
    assert any(factor.startswith("evasion_score:") for factor in result.risk_factors)
    assert "evasion_signal:rhythm_ranks_linked_ban:+35" in result.risk_factors


@pytest.mark.asyncio
async def test_high_stylometry_similarity_alone_admits(db_session: AsyncSession) -> None:
    """Writing style alone never holds or denies."""
    fingerprint = "0x" + "s1" * 32
    banned_vector = _merged_stylometry(_AUTHOR_A_MESSAGES)
    evasion_vector = banned_vector
    assert stylometry_similarity(banned_vector, evasion_vector) >= 0.92
    db_session.add(
        Ban(
            telegram_user_id=8101,
            fingerprint_hash=fingerprint,
            stylometry_hash="0x" + "aa" * 32,
            reason="banned",
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=8101,
            feature_vector=banned_vector,
            message_count=len(_AUTHOR_A_MESSAGES),
        )
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=8102,
        fingerprint_hash="0x" + "f2" * 32,
        ip_hash=None,
        stylometry_vector=evasion_vector,
        policy=_DEFAULT_POLICY,
    )

    assert result.decision == Decision.APPROVE


@pytest.mark.asyncio
async def test_medium_stylometry_similarity_alone_admits(db_session: AsyncSession) -> None:
    """Medium stylometry similarity is not evidence on its own."""
    fingerprint = "0x" + "s2" * 32
    banned_vector = _merged_stylometry(_AUTHOR_A_MESSAGES)
    evasion_vector = _merged_stylometry(_MEDIUM_STYLO_MESSAGES)
    score = stylometry_similarity(banned_vector, evasion_vector)
    policy = replace(_DEFAULT_POLICY, ban_evasion_auto_deny_threshold=0.95)
    assert policy.local_similarity_flag_threshold <= score < policy.ban_evasion_auto_deny_threshold
    db_session.add(
        Ban(
            telegram_user_id=8111,
            fingerprint_hash=fingerprint,
            stylometry_hash="0x" + "bb" * 32,
            reason="banned",
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=8111,
            feature_vector=banned_vector,
            message_count=len(_AUTHOR_A_MESSAGES),
        )
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=8112,
        fingerprint_hash="0x" + "f3" * 32,
        ip_hash=None,
        stylometry_vector=evasion_vector,
        policy=policy,
    )

    assert result.decision == Decision.APPROVE


@pytest.mark.asyncio
async def test_short_sample_is_held_for_speed_not_rhythm(db_session: AsyncSession) -> None:
    """A three-key sample is too fast (R9c); its similarity to a ban counts for nothing."""
    fingerprint = "0x" + "e" * 64
    keystroke_profile = build_keystroke_profile(_SAMPLE_KEYSTROKES, "desktop")
    db_session.add(
        Ban(
            telegram_user_id=8001,
            fingerprint_hash=fingerprint,
            reason="banned",
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=8001,
            fingerprint_hash=fingerprint,
            keystroke_profile=keystroke_profile,
            device_type="desktop",
        )
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=8002,
        fingerprint_hash="0x" + "f" * 64,
        ip_hash=None,
        keystroke_profile=keystroke_profile,
        policy=_DEFAULT_POLICY,
    )

    assert result.decision == Decision.PENDING
    assert "too_fast_verify" in result.risk_factors
    assert not any("rhythm" in factor for factor in result.risk_factors)


@pytest.mark.asyncio
async def test_blocks_on_chain_blacklist(db_session: AsyncSession) -> None:
    """On-chain ban registry sends cross-channel hits to pending review."""
    fingerprint = "0x" + "11" * 32
    chain = _chain_mock(banned=True)

    result = await check_known_bad(
        db_session,
        chain,
        telegram_user_id=4444,
        fingerprint_hash=fingerprint,
        ip_hash=None,
    )

    assert result.decision == Decision.PENDING
    assert "chain_blacklist" in result.risk_factors
    chain.is_banned.assert_awaited_once_with(fingerprint)


@pytest.mark.asyncio
async def test_ip_velocity_alone_admits_and_is_recorded(db_session: AsyncSession) -> None:
    """Same IP verifying multiple accounts within 24h is recorded, not acted on."""
    ip_hash = "0x" + "22" * 32
    now = datetime.now(UTC)
    db_session.add(
        IPSession(
            ip_hash=ip_hash,
            telegram_user_id=1001,
            channel_id=42,
            action="verify",
            timestamp=now,
        )
    )
    db_session.add(
        IPSession(
            ip_hash=ip_hash,
            telegram_user_id=1002,
            channel_id=42,
            action="verify",
            timestamp=now,
        )
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=1003,
        fingerprint_hash="0x" + "33" * 32,
        ip_hash=ip_hash,
    )

    assert result.decision == Decision.APPROVE
    assert "ip_velocity" in result.risk_factors


@pytest.mark.asyncio
async def test_social_hard_category_instant_ban(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hard social category in instant_ban list blocks immediately."""
    monkeypatch.setenv("SOCIAL_PROFILE_PROVIDER", "mock")
    monkeypatch.setenv("MOCK_SOCIAL_HARD_USER_IDS", "7777")
    from singulr.config import get_settings

    get_settings.cache_clear()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=7777,
        fingerprint_hash="0x" + "44" * 32,
        ip_hash=None,
        channel_id=42,
        policy=_DEFAULT_POLICY,
    )

    assert result.decision == Decision.BLOCK
    assert any("social_hard" in factor for factor in result.risk_factors)


@pytest.mark.asyncio
async def test_unshared_ban_blocks_only_its_own_channel(db_session: AsyncSession) -> None:
    """A channel-private ban does not block the user from joining other channels."""
    db_session.add(
        Ban(
            telegram_user_id=77001,
            fingerprint_hash="0x" + "e1" * 32,
            reason="local only",
            channel_id=1,
            shared=False,
        )
    )
    await db_session.commit()

    blocked_home = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=77001,
        fingerprint_hash="0x" + "e2" * 32,
        ip_hash=None,
        channel_id=1,
        policy=replace(_DEFAULT_POLICY, channel_id=1),
    )
    allowed_elsewhere = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=77001,
        fingerprint_hash="0x" + "e2" * 32,
        ip_hash=None,
        channel_id=2,
        policy=replace(_DEFAULT_POLICY, channel_id=2),
    )

    assert blocked_home.decision == Decision.BLOCK
    assert allowed_elsewhere.decision == Decision.APPROVE


@pytest.mark.asyncio
async def test_shared_ban_holds_in_other_channels(db_session: AsyncSession) -> None:
    """A shared ban from another community holds for review and never denies."""
    fingerprint = "0x" + "e3" * 32
    db_session.add(
        Ban(
            telegram_user_id=77002,
            fingerprint_hash=fingerprint,
            reason="shared",
            channel_id=1,
            shared=True,
        )
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=88099,
        fingerprint_hash=fingerprint,
        ip_hash=None,
        channel_id=2,
        policy=replace(_DEFAULT_POLICY, channel_id=2),
    )

    assert result.decision == Decision.PENDING
    assert "other_community_ban:other" in result.risk_factors


@pytest.mark.asyncio
async def test_legacy_ban_without_channel_blocks_everywhere(db_session: AsyncSession) -> None:
    """Pre-scoping ban rows (no channel) keep their deployment-wide effect."""
    db_session.add(
        Ban(
            telegram_user_id=77003,
            fingerprint_hash="0x" + "e4" * 32,
            reason="legacy",
        )
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=77003,
        fingerprint_hash="0x" + "e5" * 32,
        ip_hash=None,
        channel_id=7,
        policy=replace(_DEFAULT_POLICY, channel_id=7),
    )

    assert result.decision == Decision.BLOCK


@pytest.mark.asyncio
async def test_unshared_ip_ban_scoped_to_channel(db_session: AsyncSession) -> None:
    """IP-hash risk factor from a private ban applies only in its channel."""
    banned_ip = "0x" + "e6" * 32
    db_session.add(
        Ban(
            telegram_user_id=77004,
            fingerprint_hash="0x" + "e7" * 32,
            ip_hash=banned_ip,
            reason="local",
            channel_id=1,
            shared=False,
        )
    )
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=88100,
        fingerprint_hash="0x" + "e8" * 32,
        ip_hash=banned_ip,
        channel_id=2,
        policy=replace(_DEFAULT_POLICY, channel_id=2),
    )

    assert "ip_hash_match" not in result.risk_factors


def _attempt(
    *,
    fingerprint_hash: str,
    channel_id: int,
    action: str = "block",
    shared: bool = True,
    days_ago: int = 0,
) -> IPSession:
    from datetime import timedelta

    return IPSession(
        ip_hash="0x" + "10" * 32,
        telegram_user_id=999999,
        channel_id=channel_id,
        action=action,
        fingerprint_hash=fingerprint_hash,
        shared=shared,
        timestamp=datetime.now(UTC) - timedelta(days=days_ago),
    )


@pytest.mark.asyncio
async def test_prior_block_in_other_channel_is_recorded(db_session: AsyncSession) -> None:
    """One catch in channel A adds 10 points in channel B, too few to act on alone."""
    fingerprint = "0x" + "a1" * 32
    db_session.add(_attempt(fingerprint_hash=fingerprint, channel_id=1))
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=90001,
        fingerprint_hash=fingerprint,
        ip_hash=None,
        channel_id=2,
        policy=replace(_DEFAULT_POLICY, channel_id=2),
    )

    assert result.decision == Decision.APPROVE
    assert "prior_blocks:1" in result.risk_factors


@pytest.mark.asyncio
async def test_repeated_cross_channel_attempts_never_deny_on_their_own(
    db_session: AsyncSession,
) -> None:
    """Three catches in two other communities hold at balanced (R10) and never deny."""
    fingerprint = "0x" + "a2" * 32
    db_session.add(_attempt(fingerprint_hash=fingerprint, channel_id=1))
    db_session.add(_attempt(fingerprint_hash=fingerprint, channel_id=1, action="pending"))
    db_session.add(_attempt(fingerprint_hash=fingerprint, channel_id=3))
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=90002,
        fingerprint_hash=fingerprint,
        ip_hash=None,
        channel_id=2,
        policy=replace(_DEFAULT_POLICY, channel_id=2),
    )

    assert result.decision == Decision.PENDING
    assert "prior_blocks:3" in result.risk_factors


@pytest.mark.asyncio
async def test_unshared_and_stale_attempts_do_not_count(db_session: AsyncSession) -> None:
    """Opted-out channels' attempts and expired attempts stay out of the intel."""
    fingerprint = "0x" + "a3" * 32
    db_session.add(_attempt(fingerprint_hash=fingerprint, channel_id=1, shared=False))
    db_session.add(_attempt(fingerprint_hash=fingerprint, channel_id=3, days_ago=45))
    db_session.add(_attempt(fingerprint_hash=fingerprint, channel_id=2))  # own channel
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain_mock(),
        telegram_user_id=90003,
        fingerprint_hash=fingerprint,
        ip_hash=None,
        channel_id=2,
        policy=replace(_DEFAULT_POLICY, channel_id=2),
    )

    assert result.decision == Decision.APPROVE
    assert not any(f.startswith("prior_blocks:") for f in result.risk_factors)


@pytest.mark.asyncio
async def test_chain_blacklist_pending_includes_origin_story(db_session: AsyncSession) -> None:
    """Network-flagged joins carry the origin ban's category/severity for admins."""
    chain = _chain_mock(banned=True)
    chain.get_ban_history = AsyncMock(
        return_value=[
            {
                "category": "scam_fraud",
                "severity": "high",
                "status": "active",
                "channel_id": 99,
                "banned_at": 1719999999,
            },
            {
                "category": "spam",
                "severity": "low",
                "status": "overturned",
                "channel_id": 12,
                "banned_at": 1710000000,
            },
        ]
    )

    result = await check_known_bad(
        db_session,
        chain,
        telegram_user_id=88200,
        fingerprint_hash="0x" + "f4" * 32,
        ip_hash=None,
        channel_id=42,
        policy=_DEFAULT_POLICY,
    )

    assert result.decision == Decision.PENDING
    assert "network_ban:scam_fraud:high" in result.risk_factors
    # Overturned entries are not presented as active bans.
    assert "network_ban:spam:low" not in result.risk_factors


@pytest.mark.asyncio
async def test_chain_unavailable_on_is_banned_approves_with_warning(
    db_session: AsyncSession,
) -> None:
    """RPC failure during is_banned lets a clean user through, flagged for admins."""
    chain = MagicMock()
    chain.is_banned = AsyncMock(side_effect=ChainUnavailableError("rpc down"))
    chain.get_reputation = AsyncMock()

    result = await check_known_bad(
        db_session,
        chain,
        telegram_user_id=88888,
        fingerprint_hash="0x" + "55" * 32,
        ip_hash=None,
    )

    assert result.decision == Decision.APPROVE
    assert "chain_unavailable" in result.risk_factors
    chain.get_reputation.assert_not_awaited()


@pytest.mark.asyncio
async def test_chain_unavailable_on_reputation_approves_with_warning(
    db_session: AsyncSession,
) -> None:
    """RPC failure during get_reputation lets a clean user through, flagged for admins."""
    chain = MagicMock()
    chain.is_banned = AsyncMock(return_value=False)
    chain.get_reputation = AsyncMock(side_effect=ChainUnavailableError("rpc timeout"))
    policy = replace(_DEFAULT_POLICY, network_registry_mode="read")

    result = await check_known_bad(
        db_session,
        chain,
        telegram_user_id=88889,
        fingerprint_hash="0x" + "66" * 32,
        ip_hash=None,
        channel_id=42,
        policy=policy,
    )

    assert result.decision == Decision.APPROVE
    assert "chain_unavailable" in result.risk_factors


@pytest.mark.asyncio
async def test_chain_unavailable_does_not_mask_other_risk(
    db_session: AsyncSession,
) -> None:
    """A chain outage never suppresses locally detected risk factors."""
    banned_ip = "0x" + "77" * 32
    db_session.add(
        Ban(
            telegram_user_id=88890,
            fingerprint_hash="0x" + "88" * 32,
            ip_hash=banned_ip,
            reason="banned",
        )
    )
    await db_session.commit()

    chain = MagicMock()
    chain.is_banned = AsyncMock(side_effect=ChainUnavailableError("rpc down"))
    chain.get_reputation = AsyncMock()

    result = await check_known_bad(
        db_session,
        chain,
        telegram_user_id=88891,
        fingerprint_hash="0x" + "99" * 32,
        ip_hash=banned_ip,
    )

    assert result.decision == Decision.FLAG
    assert "chain_unavailable" in result.risk_factors
    assert "ip_hash_match" in result.risk_factors
