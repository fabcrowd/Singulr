"""Reconcile local bans with the on-chain registry.

Chain writes are best-effort at ban time (an outage never blocks a local
ban), so the canonical ledger can lag. This sweep re-pushes shared active
bans that never received a transaction hash, keeping the chain eventually
complete.
"""

from __future__ import annotations

import logging

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from singulr.domain.ban_taxonomy import BanCategory, BanSeverity
from singulr.models import Ban
from singulr.services.blockchain import ChainClient
from singulr.services.channel_policy import get_effective_channel_policy

logger = logging.getLogger(__name__)

_chain = ChainClient()

# Bound gas spend and job latency per sweep; stragglers catch the next run.
RECONCILE_BATCH_LIMIT = 20

# The last owed overturn tried, so that ones that can never go out take turns with the rest.
_owed_cursor = 0

# Bans whose overturn is being sent: an unban and the sweep can reach the same one.
_sending: set[int] = set()


async def send_overturn(session: AsyncSession, client: ChainClient, ban: Ban) -> bool:
    """Send one owed overturn and save it; False leaves it owed or to the send under way.

    The caller has no write pending, so none is held while the chain answers.
    """
    ban_id = ban.id
    if ban_id in _sending:
        return False
    _sending.add(ban_id)
    try:
        tx = await client.overturn_ban(
            ban.fingerprint_hash, ban.chain_ban_index, ban.record_channel_id
        )
        await session.refresh(ban)
        if not tx:
            return False
        if ban.status == "active":
            # Banned again during the send: that record is going, so push anew.
            ban.chain_tx, ban.chain_ban_index, ban.chain_channel_id = None, 0, None
        else:
            ban.chain_tx = tx
        ban.chain_overturn_pending = False
        # Before the next chain call, so no write is held while it waits.
        await session.commit()
        return True
    finally:
        # Only after the save, so the next sender reads that it is no longer owed.
        _sending.discard(ban_id)


async def _send_owed_overturns(session: AsyncSession, client: ChainClient, limit: int) -> None:
    global _owed_cursor
    owed = (
        await session.scalars(
            select(Ban)
            .where(Ban.chain_overturn_pending.is_(True))
            .order_by(Ban.id <= _owed_cursor, Ban.id)
            .limit(limit)
        )
    ).all()
    if owed:
        _owed_cursor = owed[-1].id
    sent = 0
    for ban in owed:
        # One that keeps failing must not stop the others.
        # A ban or unban may have changed the row while earlier ones waited for the chain.
        await session.refresh(ban)
        if not ban.chain_overturn_pending:
            continue
        # Banned again while owed: the record is wanted, if it still stands.
        wanted = ban.status == "active" and ban.shared
        if wanted:
            standing = await client.has_active_record(
                ban.fingerprint_hash, ban.record_channel_id or 0, ban.chain_ban_index
            )
            await session.refresh(ban)
            if standing is None or ban.status != "active":
                continue
            if not standing:
                ban.chain_tx, ban.chain_ban_index, ban.chain_channel_id = None, 0, None
        else:
            sent += await send_overturn(session, client, ban)
            continue
        ban.chain_overturn_pending = False
        # Before the next chain call, so no write is held while it waits.
        await session.commit()
    if sent:
        logger.info("Chain reconciliation sent %d owed overturn(s)", sent)


async def reconcile_chain_writes(
    session: AsyncSession,
    chain: ChainClient | None = None,
    *,
    limit: int = RECONCILE_BATCH_LIMIT,
) -> int:
    """Push shared active bans missing a chain_tx; returns how many landed.

    Overturns that could not be sent when the ban was lifted are sent first.
    """
    # Here, not at the top: bans imports reinstatement, which imports this module.
    from singulr.services.bans import is_account_stand_in, should_contribute_to_network

    client = chain if chain is not None else _chain
    if not client.writes_available:
        return 0

    await _send_owed_overturns(session, client, limit)

    # The chain holds one entry per fingerprint and community.
    other = aliased(Ban)
    mirrored = exists().where(
        other.fingerprint_hash == Ban.fingerprint_hash,
        func.coalesce(other.channel_id, 0) == func.coalesce(Ban.channel_id, 0),
        other.status == "active",
        other.chain_tx.is_not(None),
    )
    channel = func.coalesce(Ban.channel_id, 0)
    unwritten = (Ban.status == "active", Ban.shared.is_(True), Ban.chain_tx.is_(None), ~mirrored)
    # Only what a ban would write when made. Chosen before the limit, so that the bans
    # that are never written do not fill every batch.
    contributing = [
        channel_id
        for channel_id in await session.scalars(select(channel).where(*unwritten).distinct())
        if should_contribute_to_network(
            channel_id, await get_effective_channel_policy(session, channel_id)
        )
    ]
    candidates = await session.scalars(
        select(Ban).where(*unwritten, channel.in_(contributing)).order_by(Ban.id)
    )
    # The limit counts only bans that may be written, for the same reason.
    pending = [ban for ban in candidates if not is_account_stand_in(ban)][:limit]

    pushed = 0
    written: set[tuple[str, int]] = set()
    for ban in pending:
        key = (ban.fingerprint_hash, ban.channel_id or 0)
        if key in written:
            continue
        # An unban may have come while earlier ones waited for the chain.
        await session.refresh(ban)
        if ban.status != "active":
            continue
        written_under = ban.channel_id
        result = await client.record_ban(
            ban.fingerprint_hash,
            ban.stylometry_hash,
            written_under or 0,
            category=BanCategory(ban.category),
            severity=BanSeverity(ban.severity),
        )
        if result is None:
            # Chain down or write rejected — stop the batch, retry next run.
            logger.warning("Chain reconciliation halted after %d pushes", pushed)
            break
        ban.chain_tx, ban.chain_ban_index = result
        ban.chain_channel_id = None
        written.add(key)
        pushed += 1
        # At once: an unban from here on sees the record and overturns it itself.
        await session.commit()
        await session.refresh(ban)
        if ban.channel_id != written_under:
            # The group was upgraded during the write: the record stays under the old id.
            ban.chain_channel_id = written_under
            await session.commit()
        if ban.status != "active" and ban.chain_tx == result[0]:
            # Lifted during the write, so nothing was overturned. The record is not
            # mined yet: it is owed, and a later sweep sends the overturn.
            ban.chain_overturn_pending = True
            await session.commit()

    if pushed:
        logger.info("Chain reconciliation pushed %d ban(s)", pushed)
    return pushed
