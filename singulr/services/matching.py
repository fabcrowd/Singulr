"""Verification decision engine and known-bad registry checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.models import Ban, IPSession, Profile, VerificationToken
from singulr.services.automation_score import (
    compute_automation_signals,
    resolve_automation_outcome,
)
from singulr.services.blockchain import ChainClient, ChainUnavailableError
from singulr.services.evasion_score import compute_evasion_signals
from singulr.services.channel_policy import (
    DEFAULT_INSTANT_BAN_CATEGORIES,
    DEFAULT_NETWORK_AUTO_REJECT,
    EffectivePolicy,
    get_effective_channel_policy,
)
from singulr.services.join_velocity import join_burst_risk_factor, peek_join_velocity
from singulr.services.keystroke import keystroke_similarity
from singulr.services.keystroke_validation import keystroke_risk_factors_from_profile
from singulr.services.network_reputation import (
    compute_network_score,
    network_decision_from_score,
)
from singulr.services.reinstatement import is_ban_blocking
from singulr.services.social_profile import (
    SocialProfileContext,
    SocialProfileProviderError,
    analyze_social_profile,
)
from singulr.services.stylometry import stylometry_similarity

ENV_ANOMALY_RISK = 20
# Chain outage is fail-open by owner decision (2026-07-05): the user proceeds
# through local checks, but the factor must surface in admin output.
CHAIN_UNAVAILABLE_FACTOR = "chain_unavailable"


async def _prior_rejections(
    session: AsyncSession,
    *,
    fingerprint_hash: str,
    channel_id: int,
) -> tuple[int, int]:
    """Recent caught attempts (block/pending) for this device in OTHER channels.

    Returns (attempt count, distinct channel count). Only shared attempts
    count — an opted-out channel's rejections stay private to it.
    """
    settings = get_settings()
    cutoff = datetime.now(UTC) - timedelta(days=settings.attempt_intel_window_days)
    channels = (
        (
            await session.execute(
                select(IPSession.channel_id).where(
                    IPSession.fingerprint_hash == fingerprint_hash,
                    IPSession.action.in_(["block", "pending"]),
                    IPSession.channel_id != channel_id,
                    IPSession.shared.is_(True),
                    IPSession.timestamp >= cutoff,
                )
            )
        )
        .scalars()
        .all()
    )
    return len(channels), len(set(channels))


async def _network_origin_factors(chain: ChainClient, fingerprint_hash: str) -> list[str]:
    """Origin-story factors from on-chain ban history (best-effort, capped)."""
    try:
        history = await chain.get_ban_history(fingerprint_hash)
    except Exception:  # noqa: BLE001 — enrichment must never break the gate
        return []
    return [
        f"network_ban:{entry['category']}:{entry['severity']}"
        for entry in history
        if entry.get("status") == "active"
    ][:3]


def _ban_visibility(channel_id: int | None) -> list:
    """Filters restricting bans to those visible to the joining channel.

    Shared bans apply deployment-wide; unshared (opted-out) bans only in their
    own channel. Callers without channel context keep the global behavior.
    """
    if channel_id is None:
        return []
    return [or_(Ban.shared.is_(True), Ban.channel_id == channel_id)]


class Decision(str, Enum):
    """Verification outcome."""

    APPROVE = "approve"
    FLAG = "flag"
    PENDING = "pending"
    BLOCK = "block"


@dataclass
class MatchResult:
    """Result of registry and similarity checks."""

    decision: Decision
    reason: str
    risk_factors: list[str] = field(default_factory=list)
    matched_ban_id: int | None = None
    keystroke_score: float | None = None
    stylometry_score: float | None = None


def _env_anomaly_detected(env_flags: dict | None) -> bool:
    """True when browser reports automation or headless signals."""
    if not env_flags:
        return False
    return bool(env_flags.get("webdriver") or env_flags.get("headless_ua"))


def _is_ban_evasion_match(ban: Ban | None, telegram_user_id: int) -> bool:
    """True when similarity links a new user to a banned identity."""
    if ban is None:
        return False
    if ban.telegram_user_id is None:
        return True
    return ban.telegram_user_id != telegram_user_id


async def _resolve_effective_policy(
    session: AsyncSession,
    *,
    channel_id: int | None,
    policy: EffectivePolicy | None,
) -> EffectivePolicy:
    """Load channel policy or build defaults from settings."""
    if policy is not None:
        return policy
    if channel_id is not None:
        return await get_effective_channel_policy(session, channel_id)
    settings = get_settings()
    return EffectivePolicy(
        channel_id=channel_id or 0,
        security_preset=settings.default_security_preset,
        ban_evasion_auto_deny_threshold=settings.ban_evasion_auto_deny_threshold,
        local_similarity_flag_threshold=settings.local_similarity_flag_threshold,
        network_registry_mode=settings.default_network_registry_mode,
        share_bans_to_network=False,
        network_auto_reject_categories=list(DEFAULT_NETWORK_AUTO_REJECT),
        instant_ban_categories=list(DEFAULT_INSTANT_BAN_CATEGORIES),
        social_profiling_enabled=settings.default_social_profiling_enabled,
        social_api_fail_mode=settings.default_social_api_fail_mode,
        social_pending_score_threshold=settings.default_social_pending_score_threshold,
        social_external_api_enabled=False,
        admin_ops_chat_id=settings.log_channel_id or None,
        automation_flag_mode=settings.default_automation_flag_mode,
        ai_pending_score_threshold=settings.default_ai_pending_score_threshold,
    )


def _ban_evasion_result(
    *,
    score: float,
    score_label: str,
    matched_ban: Ban | None,
    policy: EffectivePolicy,
    factors: list[str],
    keystroke_score: float | None = None,
    stylometry_score: float | None = None,
) -> MatchResult | None:
    """Map similarity score to BLOCK or PENDING for ban-evasion cases."""
    if score >= policy.ban_evasion_auto_deny_threshold:
        factors.append(f"{score_label}:{score:.2f}")
        return MatchResult(
            Decision.BLOCK,
            f"Ban evasion — high {score_label.replace('_', ' ')}",
            factors,
            matched_ban_id=matched_ban.id if matched_ban else None,
            keystroke_score=keystroke_score,
            stylometry_score=stylometry_score,
        )
    if score >= policy.local_similarity_flag_threshold:
        factors.append(f"{score_label}:{score:.2f}")
        return MatchResult(
            Decision.PENDING,
            f"Possible ban evasion — {score_label.replace('_', ' ')}",
            factors,
            matched_ban_id=matched_ban.id if matched_ban else None,
            keystroke_score=keystroke_score,
            stylometry_score=stylometry_score,
        )
    return None


async def check_ip_velocity(session: AsyncSession, ip_hash: str) -> bool:
    """True when the same IP hash verified 2+ distinct users within 24 hours."""
    cutoff = datetime.now(UTC) - timedelta(hours=24)
    distinct_users = await session.scalar(
        select(func.count(func.distinct(IPSession.telegram_user_id))).where(
            IPSession.ip_hash == ip_hash,
            IPSession.timestamp >= cutoff,
        )
    )
    return (distinct_users or 0) >= 2


async def check_known_bad(
    session: AsyncSession,
    chain: ChainClient,
    *,
    telegram_user_id: int,
    fingerprint_hash: str,
    fingerprint_confidence: float | None = None,
    ip_hash: str | None,
    keystroke_profile: dict | None = None,
    stylometry_vector: dict | None = None,
    env_flags: dict | None = None,
    channel_id: int | None = None,
    policy: EffectivePolicy | None = None,
    token_row: VerificationToken | None = None,
    social_context: SocialProfileContext | None = None,
    device_token_hash: str | None = None,
) -> MatchResult:
    """Run tiered checks: exact bans, fingerprint, device token, IP, keystroke/stylometry."""
    effective_policy = await _resolve_effective_policy(
        session, channel_id=channel_id, policy=policy
    )
    factors: list[str] = []
    attempt_count = 0
    ip_ban: Ban | None = None
    ip_velocity = False

    if channel_id is not None:
        burst_factor = join_burst_risk_factor(peek_join_velocity(channel_id))
        if burst_factor:
            factors.append(burst_factor)

    visibility = _ban_visibility(channel_id)

    ban_by_user = await session.scalar(
        select(Ban).where(
            Ban.telegram_user_id == telegram_user_id,
            Ban.status == "active",
            *visibility,
        )
    )
    if ban_by_user:
        return MatchResult(
            Decision.BLOCK,
            "Known banned user ID",
            ["exact_user_id_match"],
            matched_ban_id=ban_by_user.id,
        )

    ban_by_fp = await session.scalar(
        select(Ban).where(
            Ban.fingerprint_hash == fingerprint_hash,
            Ban.status == "active",
            *visibility,
        )
    )
    if ban_by_fp:
        if (
            fingerprint_confidence is not None
            and fingerprint_confidence < 0.70
        ):
            return MatchResult(
                Decision.PENDING,
                "Low-confidence device fingerprint matches a ban",
                ["low_confidence_fingerprint_match"],
                matched_ban_id=ban_by_fp.id,
            )
        return MatchResult(
            Decision.BLOCK,
            "Known banned device fingerprint",
            ["exact_fingerprint_match"],
            matched_ban_id=ban_by_fp.id,
        )

    if device_token_hash:
        ban_by_token = await session.scalar(
            select(Ban).where(
                Ban.device_token_hash == device_token_hash,
                Ban.status == "active",
                *visibility,
            )
        )
        if ban_by_token:
            return MatchResult(
                Decision.BLOCK,
                "Known banned browser device token",
                ["exact_device_token_match"],
                matched_ban_id=ban_by_token.id,
            )

    approved_other = await session.scalar(
        select(Profile).where(
            Profile.status == "approved",
            Profile.telegram_user_id != telegram_user_id,
            or_(
                Profile.fingerprint_hash == fingerprint_hash,
                *(
                    [Profile.device_token_hash == device_token_hash]
                    if device_token_hash
                    else []
                ),
            ),
        )
    )
    if approved_other:
        factors.append("multi_account_fingerprint")
        return MatchResult(
            Decision.PENDING,
            "Device already linked to another approved account",
            factors,
        )

    chain_down = False
    try:
        if await chain.is_banned(fingerprint_hash):
            factors.append("chain_blacklist")
            factors.extend(await _network_origin_factors(chain, fingerprint_hash))
            return MatchResult(
                Decision.PENDING,
                "Cross-channel network history requires review",
                factors,
            )
    except ChainUnavailableError:
        chain_down = True
        factors.append(CHAIN_UNAVAILABLE_FACTOR)

    if not chain_down and effective_policy.network_registry_mode != "off":
        try:
            reputation = await chain.get_reputation(fingerprint_hash)
        except ChainUnavailableError:
            chain_down = True
            reputation = None
            factors.append(CHAIN_UNAVAILABLE_FACTOR)
        if reputation is not None and reputation["active_bans"] > 0:
            related_bans = (
                await session.scalars(select(Ban).where(Ban.fingerprint_hash == fingerprint_hash))
            ).all()
            active_meta = [
                {"category": ban.category, "severity": ban.severity}
                for ban in related_bans
                if is_ban_blocking(ban)
            ]
            network_score = reputation["score"]
            if active_meta:
                network_score = max(
                    network_score, compute_network_score(active_meta, policy=effective_policy)
                )
            factors.append(f"network_score:{network_score}")
            network_outcome = network_decision_from_score(
                network_score, policy=effective_policy
            )
            if network_outcome in {"block", "pending"}:
                factors.extend(await _network_origin_factors(chain, fingerprint_hash))
                return MatchResult(
                    Decision.PENDING,
                    "Network reputation review",
                    factors,
                )

    if channel_id is not None:
        attempt_count, attempt_channels = await _prior_rejections(
            session,
            fingerprint_hash=fingerprint_hash,
            channel_id=channel_id,
        )
        if attempt_count:
            factors.append(f"prior_blocks:{attempt_count}")
            settings = get_settings()
            if (
                attempt_count >= settings.attempt_escalation_threshold
                and attempt_channels >= 2
            ):
                return MatchResult(
                    Decision.BLOCK,
                    "Repeated ban-evasion attempts across protected channels",
                    factors,
                )

    if ip_hash:
        ip_ban = await session.scalar(
            select(Ban).where(Ban.ip_hash == ip_hash, Ban.status == "active", *visibility)
        )
        if ip_ban:
            factors.append("ip_hash_match")
        ip_velocity = await check_ip_velocity(session, ip_hash)
        if ip_velocity:
            factors.append("ip_velocity")

    if _env_anomaly_detected(env_flags):
        factors.append(f"env_anomaly:+{ENV_ANOMALY_RISK}")

    if keystroke_profile:
        factors.extend(keystroke_risk_factors_from_profile(keystroke_profile))

    automation_signals = compute_automation_signals(env_flags, factors)
    automation_score = sum(points for _, points in automation_signals)
    if automation_score > 0:
        factors.extend(
            f"automation_signal:{name}:+{points}" for name, points in automation_signals
        )
        factors.append(f"automation_score:{automation_score}")
    automation_outcome = resolve_automation_outcome(
        automation_score,
        policy=effective_policy,
    )
    if automation_outcome is not None:
        if automation_outcome.action == "block":
            return MatchResult(Decision.BLOCK, automation_outcome.reason, factors)
        return MatchResult(Decision.PENDING, automation_outcome.reason, factors)

    bans = (
        await session.scalars(select(Ban).where(Ban.status == "active", *visibility))
    ).all()
    best_keystroke = 0.0
    best_stylo = 0.0
    keystroke_matched_ban: Ban | None = None
    stylo_matched_ban: Ban | None = None

    if keystroke_profile:
        for ban in bans:
            profile_filters = [Profile.fingerprint_hash == ban.fingerprint_hash]
            if ban.telegram_user_id is not None:
                banned_profiles = (
                    await session.scalars(
                        select(Profile).where(
                            Profile.telegram_user_id == ban.telegram_user_id
                        )
                    )
                ).all()
                identity_ids = {
                    profile.identity_id
                    for profile in banned_profiles
                    if profile.identity_id is not None
                }
                profile_filters.append(
                    Profile.telegram_user_id == ban.telegram_user_id
                )
                if identity_ids:
                    profile_filters.append(Profile.identity_id.in_(identity_ids))
            profiles = (
                await session.scalars(
                    select(Profile).where(or_(*profile_filters))
                )
            ).all()
            for profile in profiles:
                score = keystroke_similarity(keystroke_profile, profile.keystroke_profile)
                if score > best_keystroke:
                    best_keystroke = score
                    keystroke_matched_ban = ban

    if stylometry_vector and bans:
        from singulr.models import StylometryProfile

        for ban in bans:
            if not ban.stylometry_hash or not ban.telegram_user_id:
                continue
            row = await session.get(StylometryProfile, ban.telegram_user_id)
            if not row or not row.feature_vector:
                continue
            score = stylometry_similarity(stylometry_vector, row.feature_vector)
            if score > best_stylo:
                best_stylo = score
                stylo_matched_ban = ban

    if keystroke_profile and _is_ban_evasion_match(keystroke_matched_ban, telegram_user_id):
        evasion = _ban_evasion_result(
            score=best_keystroke,
            score_label="keystroke_similarity",
            matched_ban=keystroke_matched_ban,
            policy=effective_policy,
            factors=factors.copy(),
            keystroke_score=best_keystroke,
        )
        if evasion is not None:
            return evasion

    if stylometry_vector and _is_ban_evasion_match(stylo_matched_ban, telegram_user_id):
        evasion = _ban_evasion_result(
            score=best_stylo,
            score_label="stylometry_similarity",
            matched_ban=stylo_matched_ban,
            policy=effective_policy,
            factors=factors.copy(),
            stylometry_score=best_stylo,
        )
        if evasion is not None:
            return evasion

    evasion_signals = compute_evasion_signals(
        ip_ban_match=ip_ban is not None,
        ip_velocity=ip_velocity,
        prior_blocks=attempt_count,
        keystroke_similarity=best_keystroke
        if _is_ban_evasion_match(keystroke_matched_ban, telegram_user_id)
        else 0.0,
        no_username=bool(token_row and not token_row.join_username),
        no_profile_photo=bool(
            token_row and token_row.join_has_profile_photo is False
        ),
    )
    evasion_score = sum(points for _, points in evasion_signals)
    settings = get_settings()
    if evasion_score >= settings.evasion_flag_threshold:
        factors.extend(
            f"evasion_signal:{name}:+{points}"
            for name, points in evasion_signals
        )
        factors.append(f"evasion_score:{evasion_score}")
    if evasion_score >= settings.evasion_pending_threshold:
        matched_ban = keystroke_matched_ban or ip_ban
        return MatchResult(
            Decision.PENDING,
            "Combined ban-evasion evidence requires review",
            factors,
            matched_ban_id=matched_ban.id if matched_ban else None,
            keystroke_score=best_keystroke or None,
        )

    if token_row:
        ctx = SocialProfileContext(
            telegram_user_id=telegram_user_id,
            channel_id=channel_id or effective_policy.channel_id,
            username=token_row.join_username,
            display_name=token_row.join_display_name,
            language_code=token_row.join_language_code,
            channel_title=token_row.join_channel_title,
            verify_token=token_row.token,
        )
    else:
        ctx = social_context or SocialProfileContext(
            telegram_user_id=telegram_user_id,
            channel_id=channel_id or effective_policy.channel_id,
        )
    try:
        social = await analyze_social_profile(
            session,
            ctx,
            policy=effective_policy,
            token_row=token_row,
        )
    except SocialProfileProviderError:
        return MatchResult(
            Decision.PENDING,
            "Social profile check unavailable",
            factors + ["social_provider_error"],
        )
    if social.hard_categories:
        for category in social.hard_categories:
            if category in effective_policy.instant_ban_categories:
                factors.append(f"social_hard:{category}")
                return MatchResult(
                    Decision.BLOCK,
                    f"Social profile — {category}",
                    factors,
                )
    if social.risk_score >= effective_policy.social_pending_score_threshold:
        for signal in social.soft_signals:
            factors.append(f"social_soft:{signal}")
        factors.append(f"social_score:{social.risk_score}")
        return MatchResult(
            Decision.PENDING,
            "Social profile review",
            factors,
        )

    if [factor for factor in factors if factor != CHAIN_UNAVAILABLE_FACTOR]:
        return MatchResult(Decision.FLAG, "Elevated risk — review recommended", factors)

    # A lone chain-outage factor rides along on the approval so admin output
    # can note that the network check was skipped.
    return MatchResult(Decision.APPROVE, "Clean", factors)
