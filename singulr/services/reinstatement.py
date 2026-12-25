"""Hybrid reinstatement: local unban, time decay, and appeals.

Time decay is not applied: nothing calls ``apply_decay``, so a ban counts until it is lifted.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.domain.ban_taxonomy import BanCategory, BanSeverity
from singulr.models import AppealRecord, Ban, Profile
from singulr.services.blockchain import ChainClient
from singulr.services.chain_reconcile import send_overturn
from singulr.services.chat_scope import of_this_chat
from singulr.services.reverification import STATUS_LEFT

BAN_STATUS_ACTIVE = "active"
BAN_STATUS_OVERTURNED = "overturned"
BAN_STATUS_EXPIRED = "expired"

APPEAL_STATUS_PENDING = "pending"
APPEAL_STATUS_APPROVED = "approved"
APPEAL_STATUS_DENIED = "denied"

PERMANENT_NO_DECAY_CATEGORIES = frozenset(
    {
        BanCategory.SCAM_FRAUD.value,
        BanCategory.RAID_COORDINATION.value,
    }
)

_DECAY_SEVERITIES = frozenset({BanSeverity.LOW.value, BanSeverity.MEDIUM.value})


def reinstatement_success_message() -> str:
    """DM copy after a successful local unban or approved appeal."""
    return (
        "Your reinstatement request was approved. "
        "You may verify again using the link from the channel join request."
    )


def is_ban_blocking(ban: Ban) -> bool:
    """True when a ban row should still block verification."""
    return ban.status == BAN_STATUS_ACTIVE


def decayed_score_multiplier(
    ban: Ban,
    *,
    now: datetime | None = None,
    decay_months: int | None = None,
) -> float:
    """Return 0.0–1.0 weight for a ban's network score contribution after decay."""
    if ban.status != BAN_STATUS_ACTIVE:
        return 0.0
    if ban.category in PERMANENT_NO_DECAY_CATEGORIES:
        return 1.0
    if ban.severity not in _DECAY_SEVERITIES:
        return 1.0
    settings = get_settings()
    months = decay_months if decay_months is not None else settings.ban_decay_months
    cutoff = (now or datetime.now(UTC)) - timedelta(days=months * 30)
    if ban.banned_at <= cutoff:
        return 0.0
    return 1.0


async def local_unban(
    session: AsyncSession,
    chain: ChainClient,
    *,
    ban_id: int | None = None,
    telegram_user_id: int | None = None,
    by_chat_admin: bool = False,
) -> Ban | None:
    """Mark bans overturned locally and on-chain when configured; returns the first.

    ``ban_id`` names one record, and lifts the account's others from the same source
    with it; ``by_chat_admin`` keeps a record with no chat from taking the operator's
    ban (chat id 0) with it. ``telegram_user_id`` alone is the
    operator, who has no community: every active ban of the account is overturned.
    """
    if ban_id is not None:
        ban = await session.get(Ban, ban_id)
        bans = [ban] if ban is not None and ban.status == BAN_STATUS_ACTIVE else []
        # A ban holds one row per device: the rest from the same source would keep them out.
        if bans and ban.telegram_user_id is not None:
            # The operator's records hold chat id 0 or no chat.
            source = Ban.channel_id == ban.channel_id
            if not ban.channel_id and not by_chat_admin:
                source = or_(Ban.channel_id == 0, Ban.channel_id.is_(None))
            bans += await session.scalars(
                select(Ban)
                .where(
                    Ban.id != ban.id,
                    Ban.telegram_user_id == ban.telegram_user_id,
                    source,
                    Ban.status == BAN_STATUS_ACTIVE,
                )
                .order_by(Ban.id)
            )
    elif telegram_user_id is not None:
        bans = list(
            await session.scalars(
                select(Ban)
                .where(
                    Ban.telegram_user_id == telegram_user_id,
                    Ban.status == BAN_STATUS_ACTIVE,
                )
                .order_by(Ban.id)
            )
        )
    else:
        return None

    if not bans:
        return None

    owed: list[Ban] = []
    for ban in bans:
        ban.status = BAN_STATUS_OVERTURNED
        ban.overturned_at = datetime.now(UTC)

        if ban.chain_tx:
            # Another account's ban of the same device keeps the chain entry.
            sibling = await session.scalar(
                select(Ban)
                .where(
                    Ban.id != ban.id,
                    Ban.fingerprint_hash == ban.fingerprint_hash,
                    Ban.channel_id == ban.channel_id,
                    Ban.status == BAN_STATUS_ACTIVE,
                    Ban.shared.is_(True),
                )
                .order_by(Ban.id)
                .limit(1)
            )
            if sibling is not None and sibling.chain_tx is None:
                sibling.chain_tx, sibling.chain_ban_index = ban.chain_tx, ban.chain_ban_index
                # A doubt about the record goes with it, for the sweep to settle.
                sibling.chain_overturn_pending = ban.chain_overturn_pending
                ban.chain_tx, ban.chain_overturn_pending = None, False
            else:
                ban.chain_overturn_pending = True
                owed.append(ban)

    for ban in bans:
        await _mark_left(session, ban)

    # Saved before the chain is asked: its answer can take long, and nothing is held for it.
    await session.commit()
    for ban in owed:
        await session.refresh(ban)
        # Banned again or already sent while earlier ones waited: the sweep's to settle.
        if ban.status == BAN_STATUS_OVERTURNED and ban.chain_overturn_pending:
            await send_overturn(session, chain, ban)
    await session.refresh(bans[0])
    return bans[0]


async def _mark_left(session: AsyncSession, ban: Ban) -> None:
    """Nobody has been let back in yet: where the ban was, the person is out, not held.

    A ban of one chat changes that chat's rows only. A ban without a chat was the
    operator's, and changes the rows it had marked banned.
    """
    if ban.telegram_user_id is None:
        return
    query = select(Profile).where(Profile.telegram_user_id == ban.telegram_user_id)
    if ban.channel_id:
        query = query.where(of_this_chat(Profile.channel_id, ban.channel_id))
    else:
        query = query.where(Profile.status == "banned")
    active = set(
        await session.scalars(
            select(Ban.channel_id).where(
                Ban.telegram_user_id == ban.telegram_user_id, Ban.status == BAN_STATUS_ACTIVE
            )
        )
    )
    primary = get_settings().channel_id
    for profile in await session.scalars(query):
        chat = profile.channel_id or primary
        still_banned = None in active or 0 in active or chat in active
        if not still_banned:
            profile.status = STATUS_LEFT


async def apply_decay(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    decay_months: int | None = None,
) -> int:
    """Expire low/medium bans older than the configured decay window."""
    settings = get_settings()
    months = decay_months if decay_months is not None else settings.ban_decay_months
    cutoff = (now or datetime.now(UTC)) - timedelta(days=months * 30)
    rows = (
        await session.scalars(select(Ban).where(Ban.status == BAN_STATUS_ACTIVE))
    ).all()
    expired = 0
    for ban in rows:
        if ban.category in PERMANENT_NO_DECAY_CATEGORIES:
            continue
        if ban.severity not in _DECAY_SEVERITIES:
            continue
        if ban.banned_at > cutoff:
            continue
        ban.status = BAN_STATUS_EXPIRED
        expired += 1
    if expired:
        await session.commit()
    return expired


async def pending_appeals(
    session: AsyncSession, telegram_user_id: int, channel_id: int
) -> list[AppealRecord]:
    """This person's undecided appeals about bans of this chat, newest first."""
    rows = await session.scalars(
        select(AppealRecord)
        .join(Ban, Ban.id == AppealRecord.ban_id)
        .where(
            AppealRecord.telegram_user_id == telegram_user_id,
            AppealRecord.status == APPEAL_STATUS_PENDING,
            Ban.channel_id == channel_id,
        )
        .order_by(AppealRecord.id.desc())
    )
    return list(rows.all())


async def current_ban_since(
    session: AsyncSession, telegram_user_id: int, channel_id: int
) -> datetime | None:
    """When the ban now in force in this chat began; None when there is none."""
    # A ban holds one row per device: the oldest active one is when it began.
    since = await session.scalar(
        select(Ban.banned_at)
        .where(
            Ban.telegram_user_id == telegram_user_id,
            Ban.channel_id == channel_id,
            Ban.status == BAN_STATUS_ACTIVE,
        )
        .order_by(Ban.banned_at)
        .limit(1)
    )
    # SQLite returns naive UTC timestamps.
    return since.replace(tzinfo=since.tzinfo or UTC) if since else None


def predates(appeal: AppealRecord, ban_since: datetime | None) -> bool:
    """True when the appeal is older than this ban, so is not about it."""
    if ban_since is None:
        return False
    asked = appeal.created_at.replace(tzinfo=appeal.created_at.tzinfo or UTC)
    return asked < ban_since


async def create_appeal(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    reason: str,
    ban_id: int | None = None,
    fingerprint_hash: str | None = None,
) -> AppealRecord:
    """Store a pending reinstatement appeal."""
    if ban_id is not None:
        ban = await session.get(Ban, ban_id)
        if ban is not None:
            fingerprint_hash = fingerprint_hash or ban.fingerprint_hash
    appeal = AppealRecord(
        telegram_user_id=telegram_user_id,
        ban_id=ban_id,
        fingerprint_hash=fingerprint_hash,
        reason=reason,
        status=APPEAL_STATUS_PENDING,
    )
    session.add(appeal)
    await session.commit()
    await session.refresh(appeal)
    # The refresh took a connection again; callers go on to message people.
    await session.commit()
    return appeal
