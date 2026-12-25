"""Internal identity clustering — one person across accounts and devices.

Hard evidence only: profiles sharing a Telegram account or a device token
belong to the same identity. A shared fingerprint never merges, because
identical phones have the same one. Identity IDs are deployment-internal —
never sent to users, clients, or the chain. Merges are audited in
IdentityMergeLog so a false merge (e.g. a shared household device) can be
unwound by hand.
"""

from __future__ import annotations

import logging
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import (
    Ban,
    BanDeviceToken,
    IPSession,
    Identity,
    IdentityMergeLog,
    MessageLog,
    Profile,
    VerificationToken,
)
from singulr.services.markers import is_logged_message
from singulr.services.matching import _own_ban
from singulr.services.chat_scope import of_this_chat
from singulr.services.reverification import MEMBER_STATUSES

logger = logging.getLogger(__name__)


async def resolve_identity(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    fingerprint_hash: str,
    device_token_hash: str | None = None,
) -> str:
    """Return the identity for this account+device, minting or merging as needed.

    Any profile sharing the account or durable device token is hard evidence of
    the same person. A verification that bridges two existing identities merges
    them (oldest identity id wins) with an audit log entry.
    """
    clauses = [Profile.telegram_user_id == telegram_user_id]
    if device_token_hash:
        clauses.append(Profile.device_token_hash == device_token_hash)
    related = (await session.scalars(select(Profile).where(or_(*clauses)))).all()
    existing_ids = sorted({p.identity_id for p in related if p.identity_id})

    if not existing_ids:
        identity = Identity(id=str(uuid4()))
        session.add(identity)
        primary = identity.id
    else:
        primary = existing_ids[0]
        for other in existing_ids[1:]:
            await _merge(
                session,
                from_identity=other,
                into_identity=primary,
                evidence=(
                    f"bridged by account {telegram_user_id} on device "
                    f"{fingerprint_hash[:18]}..."
                ),
            )

    for profile in related:
        if profile.identity_id != primary:
            profile.identity_id = primary
    await session.commit()
    return primary


async def _merge(
    session: AsyncSession,
    *,
    from_identity: str,
    into_identity: str,
    evidence: str,
) -> None:
    """Re-point one identity's profiles onto another, keeping an audit trail."""
    await session.execute(
        update(Profile)
        .where(Profile.identity_id == from_identity)
        .values(identity_id=into_identity)
    )
    session.add(
        IdentityMergeLog(
            from_identity=from_identity,
            into_identity=into_identity,
            evidence=evidence,
        )
    )
    logger.info("Merged identity %s into %s (%s)", from_identity, into_identity, evidence)


async def linked_accounts_for_user(
    session: AsyncSession, telegram_user_id: int
) -> list[int]:
    """Every Telegram account on the same identity as this user."""
    identity_id = await session.scalar(
        select(Profile.identity_id).where(
            Profile.telegram_user_id == telegram_user_id,
            Profile.identity_id.is_not(None),
        )
    )
    if not identity_id:
        return [telegram_user_id]
    accounts = (
        await session.scalars(
            select(Profile.telegram_user_id)
            .where(Profile.identity_id == identity_id)
            .distinct()
        )
    ).all()
    return sorted(set(accounts))


async def is_known_in_chat(session: AsyncSession, telegram_user_id: int, channel_id: int) -> bool:
    """True when this chat has its own record of the account.

    A verification link, a profile, a recorded verification attempt, a message or a ban.
    """
    for model in (VerificationToken, Profile, IPSession, MessageLog, Ban):
        found = await session.scalar(
            select(model.telegram_user_id)
            .where(
                model.telegram_user_id == telegram_user_id,
                of_this_chat(model.channel_id, channel_id),
                *([is_logged_message()] if model is MessageLog else []),
            )
            .limit(1)
        )
        if found is not None:
            return True
    return False


async def accounts_known_in_chat(
    session: AsyncSession, accounts: list[int], channel_id: int, user_id: int
) -> list[int]:
    """The account asked about, and those of its linked ones that this chat knows."""
    return [
        account
        for account in accounts
        if account == user_id or await is_known_in_chat(session, account, channel_id)
    ]


async def find_linked_members(
    session: AsyncSession, telegram_user_id: int, channel_id: int
) -> list[tuple[int, str | None, str]]:
    """Admitted members of this community that a banned account is linked to.

    Returns (user id, username, link) for accounts that share the banned
    account's device token, or both its fingerprint and its IP address.
    Only this community's own records are compared.
    """
    own_bans = [*_own_ban(channel_id), Ban.status == "active"]
    evidence = [
        *await session.scalars(
            select(Profile).where(
                Profile.telegram_user_id == telegram_user_id,
                of_this_chat(Profile.channel_id, channel_id),
            )
        ),
        *await session.scalars(
            select(Ban).where(Ban.telegram_user_id == telegram_user_id, *own_bans)
        ),
    ]
    tokens = {row.device_token_hash for row in evidence if row.device_token_hash}
    tokens.update(
        await session.scalars(
            select(BanDeviceToken.device_token_hash)
            .join(Ban, Ban.id == BanDeviceToken.ban_id)
            .where(Ban.telegram_user_id == telegram_user_id, *own_bans)
        )
    )
    pairs = {(row.fingerprint_hash, row.ip_hash) for row in evidence if row.ip_hash}
    links = [
        and_(Profile.fingerprint_hash == fingerprint, Profile.ip_hash == ip)
        for fingerprint, ip in pairs
    ]
    if tokens:
        links.append(Profile.device_token_hash.in_(tokens))
    if not links:
        return []
    banned_here = select(Ban.telegram_user_id).where(
        Ban.telegram_user_id.is_not(None), *own_bans
    )
    members = await session.scalars(
        select(Profile)
        .where(
            Profile.status.in_(MEMBER_STATUSES),
            Profile.telegram_user_id != telegram_user_id,
            Profile.telegram_user_id.not_in(banned_here),
            of_this_chat(Profile.channel_id, channel_id),
            or_(*links),
        )
        .order_by(Profile.id)
    )
    found: dict[int, tuple[int, str | None, str]] = {}
    for member in members:
        by_token = member.device_token_hash in tokens
        if member.telegram_user_id not in found or by_token:
            found[member.telegram_user_id] = (
                member.telegram_user_id,
                member.username_snapshot,
                "same browser" if by_token else "same device model and IP address",
            )
    for account in await _admitted_without_a_record(session, channel_id, pairs, banned_here):
        if account != telegram_user_id and account not in found:
            found[account] = (account, None, "same device model and IP address")
    return list(found.values())


async def _admitted_without_a_record(
    session: AsyncSession, channel_id: int, pairs: set[tuple[str, str]], banned_here
) -> list[int]:
    """Members admitted here before each chat had its own profile row.

    Such a row names one chat only, so this chat's own verification attempts are read.
    """
    if not pairs:
        return []
    has_row_here = select(Profile.telegram_user_id).where(
        of_this_chat(Profile.channel_id, channel_id)
    )
    member_somewhere = select(Profile.telegram_user_id).where(
        Profile.status.in_(MEMBER_STATUSES)
    )
    rows = await session.scalars(
        select(IPSession.telegram_user_id)
        .where(
            IPSession.channel_id == channel_id,
            IPSession.action.in_(["approve", "flag"]),
            or_(
                *[
                    and_(IPSession.fingerprint_hash == fingerprint, IPSession.ip_hash == ip)
                    for fingerprint, ip in pairs
                ]
            ),
            IPSession.telegram_user_id.in_(member_somewhere),
            IPSession.telegram_user_id.not_in(has_row_here),
            IPSession.telegram_user_id.not_in(banned_here),
        )
        .order_by(IPSession.id)
    )
    return list(rows)


async def backfill_identities(session: AsyncSession) -> int:
    """Assign identities to profiles predating clustering; returns count assigned.

    Idempotent: only touches profiles with NULL identity_id. Grouping happens
    through resolve_identity, so token/account links form naturally.
    """
    assigned = 0
    while True:
        profile = await session.scalar(
            select(Profile).where(Profile.identity_id.is_(None)).order_by(Profile.id)
        )
        if profile is None:
            break
        before = (
            await session.scalars(
                select(Profile.id).where(Profile.identity_id.is_(None))
            )
        ).all()
        await resolve_identity(
            session,
            telegram_user_id=profile.telegram_user_id,
            fingerprint_hash=profile.fingerprint_hash,
            device_token_hash=profile.device_token_hash,
        )
        after = (
            await session.scalars(
                select(Profile.id).where(Profile.identity_id.is_(None))
            )
        ).all()
        assigned += len(before) - len(after)
        if len(after) >= len(before):  # safety: avoid infinite loop
            logger.warning("Identity backfill made no progress; aborting")
            break
    if assigned:
        logger.info("Identity backfill assigned %d profile(s)", assigned)
    return assigned
