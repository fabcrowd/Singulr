"""Ban recording to database and chain."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.domain.ban_taxonomy import BanCategory, BanSeverity
from singulr.models import Ban, Profile, StylometryProfile
from singulr.services.reinstatement import BAN_STATUS_ACTIVE
from singulr.services.blockchain import ChainClient
from singulr.services.channel_policy import EffectivePolicy, get_effective_channel_policy
from singulr.services.hashing import hash_fingerprint
from singulr.services.stylometry import stylometry_hash

_chain = ChainClient()


def should_contribute_to_network(channel_id: int, policy: EffectivePolicy) -> bool:
    """True when a local ban should be written to the shared network registry."""
    settings = get_settings()
    if policy.network_registry_mode != "read_write":
        return False
    if not policy.share_bans_to_network:
        return False
    trusted = settings.trusted_channel_id_list
    if trusted and channel_id not in trusted:
        return False
    return True


async def _upsert_ban_for_fingerprint(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    fingerprint_hash: str,
    stylo_hash: str | None,
    ip_hash: str | None,
    reason: str,
    category: BanCategory,
    severity: BanSeverity,
    channel_id: int,
    device_token_hash: str | None = None,
    username_snapshot: str | None = None,
    display_name_snapshot: str | None = None,
    share: bool = True,
) -> Ban:
    """Create or reactivate this community's ban record for one account and fingerprint."""
    policy = await get_effective_channel_policy(session, channel_id)
    shared = share and policy.share_bans_to_network
    existing = await session.scalar(
        select(Ban).where(
            Ban.fingerprint_hash == fingerprint_hash,
            Ban.channel_id == channel_id,
            Ban.telegram_user_id == telegram_user_id,
        )
    )
    if existing:
        if existing.status != BAN_STATUS_ACTIVE:
            existing.status = BAN_STATUS_ACTIVE
            existing.overturned_at = None
            existing.reason = reason
            existing.category = category.value
            existing.severity = severity.value
            existing.stylometry_hash = stylo_hash
            existing.ip_hash = ip_hash
            existing.channel_id = channel_id
            existing.shared = shared
            existing.username_snapshot = username_snapshot
            existing.display_name_snapshot = display_name_snapshot
            if device_token_hash:
                existing.device_token_hash = device_token_hash
            await session.commit()
        else:
            changed = False
            if device_token_hash and not existing.device_token_hash:
                existing.device_token_hash = device_token_hash
                changed = True
            if username_snapshot and existing.username_snapshot != username_snapshot:
                existing.username_snapshot = username_snapshot
                changed = True
            if (
                display_name_snapshot
                and existing.display_name_snapshot != display_name_snapshot
            ):
                existing.display_name_snapshot = display_name_snapshot
                changed = True
            if changed:
                await session.commit()
        return existing

    ban = Ban(
        telegram_user_id=telegram_user_id,
        fingerprint_hash=fingerprint_hash,
        device_token_hash=device_token_hash,
        stylometry_hash=stylo_hash,
        ip_hash=ip_hash,
        reason=reason,
        category=category.value,
        severity=severity.value,
        channel_id=channel_id,
        shared=shared,
        username_snapshot=username_snapshot,
        display_name_snapshot=display_name_snapshot,
    )
    # The chain holds one entry per fingerprint and community.
    mirrored = await session.scalar(
        select(Ban.id)
        .where(
            Ban.fingerprint_hash == fingerprint_hash,
            Ban.channel_id == channel_id,
            Ban.status == BAN_STATUS_ACTIVE,
            Ban.chain_tx.is_not(None),
        )
        .limit(1)
    )
    session.add(ban)
    await session.commit()

    if share and mirrored is None and should_contribute_to_network(channel_id, policy):
        result = await _chain.record_ban(
            fingerprint_hash,
            stylo_hash,
            channel_id,
            category=category,
            severity=severity,
        )
        if result:
            ban.chain_tx, ban.chain_ban_index = result
            await session.commit()

    return ban


async def record_ban(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    channel_id: int,
    reason: str = "admin_ban",
    category: BanCategory = BanCategory.OTHER,
    severity: BanSeverity = BanSeverity.MEDIUM,
    fingerprint_hash: str | None = None,
    ip_hash: str | None = None,
    device_token_hash: str | None = None,
    username_snapshot: str | None = None,
    display_name_snapshot: str | None = None,
    share: bool = True,
) -> str:
    """Ban one account and its own devices; returns the primary fingerprint hash.

    Cross-device coverage: if the user verified on both mobile and desktop, a ban
    record is created for each fingerprint so rejoining on either device is blocked.
    Other accounts are never banned here, whatever they share with this one.

    When no Profile exists yet (verify-flow auto-BLOCK), pass the submit-time
    ``fingerprint_hash`` / ``ip_hash`` / ``device_token_hash`` so the device itself
    is banned — not a synthetic hash of the Telegram user id.

    ``share=False`` keeps the ban inside this community and off the chain.
    """
    profiles = (
        await session.scalars(select(Profile).where(Profile.telegram_user_id == telegram_user_id))
    ).all()

    stylo = await session.get(StylometryProfile, telegram_user_id)
    stylo_hash = stylometry_hash(stylo.feature_vector) if stylo and stylo.feature_vector else None

    async def _ban_device(
        device_hash: str,
        *,
        ip: str | None,
        token: str | None,
        username: str | None,
        display_name: str | None,
    ) -> None:
        details = {
            "telegram_user_id": telegram_user_id,
            "stylo_hash": stylo_hash,
            "ip_hash": ip,
            "reason": reason,
            "category": category,
            "severity": severity,
            "channel_id": channel_id,
            "device_token_hash": token,
            "username_snapshot": username,
            "display_name_snapshot": display_name,
            "share": share,
        }
        await _upsert_ban_for_fingerprint(session, fingerprint_hash=device_hash, **details)

    if not profiles:
        device_hash = fingerprint_hash or hash_fingerprint(str(telegram_user_id))
        await _ban_device(
            device_hash,
            ip=ip_hash,
            token=device_token_hash,
            username=username_snapshot,
            display_name=display_name_snapshot,
        )
        return device_hash

    primary_hash = profiles[0].fingerprint_hash
    for profile in profiles:
        await _ban_device(
            profile.fingerprint_hash,
            ip=profile.ip_hash,
            token=profile.device_token_hash or device_token_hash,
            username=profile.username_snapshot or username_snapshot,
            display_name=profile.display_name_snapshot or display_name_snapshot,
        )
        profile.status = "banned"

    await session.commit()
    return primary_hash
