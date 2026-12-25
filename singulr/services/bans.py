"""Ban recording to database and chain."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.domain.ban_taxonomy import EXISTING_BAN_REASON, BanCategory, BanSeverity
from singulr.models import (
    AppealClearance,
    Ban,
    BanDeviceToken,
    Profile,
    StylometryProfile,
)
from singulr.services.reinstatement import BAN_STATUS_ACTIVE
from singulr.services.blockchain import ChainClient
from singulr.services.channel_policy import EffectivePolicy, get_effective_channel_policy
from singulr.services.hashing import hash_fingerprint
from singulr.services.chat_scope import of_this_chat
from singulr.services.stylometry import stylometry_hash
from singulr.services.tokens import expire_unused_tokens
from singulr.services.waiting import forget_waiting

_chain = ChainClient()

# The reason stored for a ban made in Telegram's own interface. It marks a ban that no
# admin has categorised yet.
TELEGRAM_BAN_REASON = "Banned in Telegram by an admin"

# Further browser tokens kept per ban, so one account cannot grow the table without end.
MAX_REMEMBERED_TOKENS = 20


async def remember_token(session: AsyncSession, ban: Ban, device_token_hash: str) -> None:
    """Keep a browser token of the banned account that differs from the one on the ban.

    The caller commits.
    """
    if ban.device_token_hash == device_token_hash:
        return
    stored = (
        await session.scalars(
            select(BanDeviceToken.device_token_hash).where(BanDeviceToken.ban_id == ban.id)
        )
    ).all()
    if device_token_hash in stored or len(stored) >= MAX_REMEMBERED_TOKENS:
        return
    session.add(BanDeviceToken(ban_id=ban.id, device_token_hash=device_token_hash))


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
    device_profile_hash: str | None = None,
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
            # A new ban from now on. Whole seconds, as the database's own times are.
            existing.banned_at = datetime.now(UTC).replace(microsecond=0)
            existing.reason = reason
            existing.category = category.value
            existing.severity = severity.value
            existing.stylometry_hash = stylo_hash
            existing.ip_hash = ip_hash
            existing.device_profile_hash = device_profile_hash
            existing.channel_id = channel_id
            existing.shared = shared
            # While an overturn is owed, the reconcile sweep decides: a send that
            # reported failure may still have reached the chain.
            if not existing.chain_overturn_pending:
                # The stored transaction is the overturn's: this ban is not on chain yet.
                existing.chain_tx = None
                existing.chain_ban_index = 0
            existing.username_snapshot = username_snapshot
            existing.display_name_snapshot = display_name_snapshot
            if device_token_hash:
                existing.device_token_hash = device_token_hash
            await session.commit()
            if share:
                await _mirror_to_chain(session, existing, policy)
        else:
            changed = False
            # A decision on a record that only a refusal wrote: it is the first one here.
            if device_profile_hash and existing.reason == EXISTING_BAN_REASON:
                changed = existing.device_profile_hash != device_profile_hash
                existing.device_profile_hash = device_profile_hash
            # From now on it is this chat's ban, under the new ban's reason and category.
            if existing.reason == EXISTING_BAN_REASON and reason != EXISTING_BAN_REASON:
                existing.reason = reason
                existing.category = category.value
                changed = True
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
            if device_token_hash:
                await remember_token(session, existing, device_token_hash)
                await session.commit()
        return existing

    ban = Ban(
        telegram_user_id=telegram_user_id,
        fingerprint_hash=fingerprint_hash,
        device_token_hash=device_token_hash,
        stylometry_hash=stylo_hash,
        ip_hash=ip_hash,
        device_profile_hash=device_profile_hash,
        reason=reason,
        category=category.value,
        severity=severity.value,
        channel_id=channel_id,
        shared=shared,
        username_snapshot=username_snapshot,
        display_name_snapshot=display_name_snapshot,
    )
    session.add(ban)
    await session.commit()

    if share:
        await _mirror_to_chain(session, ban, policy)

    return ban


async def _mirror_to_chain(session: AsyncSession, ban: Ban, policy: EffectivePolicy) -> None:
    """Write the ban to the network registry unless this community's entry is there."""
    # The chain holds one entry per fingerprint and community.
    mirrored = await session.scalar(
        select(Ban.id)
        .where(
            Ban.fingerprint_hash == ban.fingerprint_hash,
            Ban.channel_id == ban.channel_id,
            Ban.status == BAN_STATUS_ACTIVE,
            Ban.chain_tx.is_not(None),
        )
        .limit(1)
    )
    if mirrored is not None or not should_contribute_to_network(ban.channel_id, policy):
        return
    result = await _chain.record_ban(
        ban.fingerprint_hash,
        ban.stylometry_hash,
        ban.channel_id,
        category=BanCategory(ban.category),
        severity=BanSeverity(ban.severity),
    )
    if result:
        ban.chain_tx, ban.chain_ban_index = result
        await session.commit()
        await session.refresh(ban)
        if ban.status != BAN_STATUS_ACTIVE and ban.chain_tx == result[0]:
            # Lifted during the write, so nothing was overturned: owed to the sweep.
            ban.chain_overturn_pending = True
            await session.commit()


async def _categorise_telegram_bans(
    session: AsyncSession,
    telegram_user_id: int,
    channel_id: int,
    *,
    reason: str,
    category: BanCategory,
    severity: BanSeverity,
) -> None:
    """Give the bans learned from Telegram the category an admin has now chosen."""
    learned = (
        await session.scalars(
            select(Ban).where(
                Ban.telegram_user_id == telegram_user_id,
                Ban.channel_id == channel_id,
                Ban.status == BAN_STATUS_ACTIVE,
                Ban.reason == TELEGRAM_BAN_REASON,
            )
        )
    ).all()
    if not learned:
        return
    policy = await get_effective_channel_policy(session, channel_id)
    for ban in learned:
        ban.reason = reason
        ban.category = category.value
        ban.severity = severity.value
        ban.shared = policy.share_bans_to_network
    await session.commit()
    for ban in learned:
        await _mirror_to_chain(session, ban, policy)


async def _banned_by_this_source(
    session: AsyncSession, telegram_user_id: int, channel_id: int
) -> bool:
    """True when this community, or for channel 0 the operator, has an active ban on the account.

    Another community's ban, also a trusted one, and the operator's do not count for a chat.
    Nor does a record that only a refusal for an existing ban wrote.
    """
    source = (
        Ban.channel_id == channel_id
        if channel_id
        else or_(Ban.channel_id == 0, Ban.channel_id.is_(None))
    )
    found = await session.scalar(
        select(Ban.id)
        .where(
            Ban.telegram_user_id == telegram_user_id,
            Ban.status == BAN_STATUS_ACTIVE,
            Ban.reason != EXISTING_BAN_REASON,
            source,
        )
        .limit(1)
    )
    return found is not None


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
    device_profile_hash: str | None = None,
    username_snapshot: str | None = None,
    display_name_snapshot: str | None = None,
    share: bool = True,
    further: bool = False,
) -> str:
    """Ban one account and its own devices; returns the primary fingerprint hash.

    Cross-device coverage: if the user verified on both mobile and desktop, a ban
    record is created for each fingerprint so rejoining on either device is blocked.
    Other accounts are never banned here, whatever they share with this one.

    When no Profile exists yet (verify-flow auto-BLOCK), pass the submit-time
    ``fingerprint_hash`` / ``ip_hash`` / ``device_token_hash`` so the device itself
    is banned — not a synthetic hash of the Telegram user id.

    ``share=False`` keeps the ban inside this community and off the chain.
    A community's ban uses only its own profile rows; devices known only from another
    community are left out. The operator's ban (``channel_id`` 0) covers every row.

    Only the first ban of an account by one source (a community, or the operator) stores a
    device profile. A banned account chooses what a later attempt sends, and R5b would hold
    strangers on it. ``further=True`` marks a record written only because the account was
    refused for an existing ban: it never stores one.
    """
    # Read before anything is written: the records of one first ban all keep their profile.
    already_banned = further or await _banned_by_this_source(session, telegram_user_id, channel_id)
    # A banned person no longer waits. Committed with the ban below.
    await forget_waiting(session, channel_id, telegram_user_id)
    # Banned again: what an earlier appeal cleared is over. The operator's ban and a trusted
    # chat's also apply in other chats.
    everywhere = not channel_id or channel_id in get_settings().trusted_channel_id_list
    await session.execute(
        delete(AppealClearance).where(
            AppealClearance.telegram_user_id == telegram_user_id,
            *([] if everywhere else [AppealClearance.channel_id == channel_id]),
        )
    )
    # A link sent earlier would put the browser of whoever opens it on this account's ban.
    await expire_unused_tokens(session, telegram_user_id, None if everywhere else channel_id)
    if share:
        await _categorise_telegram_bans(
            session,
            telegram_user_id,
            channel_id,
            reason=reason,
            category=category,
            severity=severity,
        )
    scope = [of_this_chat(Profile.channel_id, channel_id)] if channel_id else []
    profiles = (
        await session.scalars(
            select(Profile).where(Profile.telegram_user_id == telegram_user_id, *scope)
        )
    ).all()

    stylo = await session.get(StylometryProfile, telegram_user_id)
    stylo_hash = stylometry_hash(stylo.feature_vector) if stylo and stylo.feature_vector else None

    async def _ban_device(
        device_hash: str,
        *,
        ip: str | None,
        token: str | None,
        machine: str | None,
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
            "device_profile_hash": None if already_banned else machine,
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
            machine=device_profile_hash,
            username=username_snapshot,
            display_name=display_name_snapshot,
        )
        # A ban already on record writes nothing, and the changes above still have to be kept.
        await session.commit()
        return device_hash

    primary_hash = profiles[0].fingerprint_hash
    for profile in profiles:
        # On the attempt's own device model, the attempt's token and address are the newer.
        same = profile.fingerprint_hash == fingerprint_hash
        await _ban_device(
            profile.fingerprint_hash,
            ip=(same and ip_hash) or profile.ip_hash,
            token=(same and device_token_hash) or profile.device_token_hash or device_token_hash,
            machine=(same and device_profile_hash) or profile.device_profile_hash,
            username=profile.username_snapshot or username_snapshot,
            display_name=profile.display_name_snapshot or display_name_snapshot,
        )
        profile.status = "banned"

    # A denied attempt from another device, so that device is recognised too.
    if fingerprint_hash:
        unrecorded = all(p.fingerprint_hash != fingerprint_hash for p in profiles)
    else:
        unrecorded = bool(device_token_hash) and all(
            p.device_token_hash not in (None, device_token_hash) for p in profiles
        )
    if unrecorded:
        await _ban_device(
            fingerprint_hash or hash_fingerprint(str(telegram_user_id)),
            ip=ip_hash,
            token=device_token_hash,
            machine=device_profile_hash,
            username=username_snapshot,
            display_name=display_name_snapshot,
        )

    await session.commit()
    return primary_hash
