"""Internal identity clustering — one person across accounts and devices.

Hard evidence only: profiles sharing a device fingerprint or a Telegram
account belong to the same identity. Identity IDs are deployment-internal —
never sent to users, clients, or the chain. Merges are audited in
IdentityMergeLog so a false merge (e.g. a shared household device) can be
unwound by hand.
"""

from __future__ import annotations

import logging
from uuid import uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import Identity, IdentityMergeLog, Profile

logger = logging.getLogger(__name__)


async def resolve_identity(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    fingerprint_hash: str,
    device_token_hash: str | None = None,
) -> str:
    """Return the identity for this account+device, minting or merging as needed.

    Any profile sharing the account, fingerprint, or durable device token is
    hard evidence of the same person. A verification that bridges two existing
    identities merges them (oldest identity id wins) with an audit log entry.
    """
    clauses = [
        Profile.telegram_user_id == telegram_user_id,
        Profile.fingerprint_hash == fingerprint_hash,
    ]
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


async def backfill_identities(session: AsyncSession) -> int:
    """Assign identities to profiles predating clustering; returns count assigned.

    Idempotent: only touches profiles with NULL identity_id. Grouping happens
    through resolve_identity, so fingerprint/account links form naturally.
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
