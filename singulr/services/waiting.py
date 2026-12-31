"""Who waits for an admin's decision, read from stored state.

Held people have a held profile row. People the bot could not send a link to, join
requests that were too old to message, and banned people who sent /appeal have a row in
`waiting_people`. So does a join request whose link is not used yet: nobody is asked to
decide about it, and it is kept only so that it is closed in the end.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from singulr import db
from singulr.models import Profile, WaitingPerson
from singulr.services.chat_scope import of_this_chat
from singulr.services.matching import active_account_ban
from singulr.services.reinstatement import current_ban_since, pending_appeals, predates
from singulr.services.reverification import STATUS_HELD

logger = logging.getLogger(__name__)

HELD = "held"
LINK_NOT_SENT = "link_not_sent"
LATE_REQUEST = "late_request"
APPEAL = "appeal"
# A decision that was not carried out; the join request is still open.
UNDECIDED = "undecided"
# Refused, but the request could not be closed: stays listed despite the ban.
NOT_REMOVED = "not_removed"
_OUTLIVES_A_BAN = (APPEAL, NOT_REMOVED)
# A join request that has its link, or was refused one for now, and no finished check.
LINK_SENT = "link_sent"
DECIDING = "deciding"
REFUSING = "refusing"
# The waits that a delivered link turns into LINK_SENT.
_WAITS_FOR_A_LINK = (LINK_NOT_SENT, LATE_REQUEST)
# Join requests with no finished check: /verify gives a link for these at any age.
UNCHECKED = (LINK_SENT, *_WAITS_FOR_A_LINK)


@dataclass(frozen=True)
class Waiting:
    """One person waiting in one chat. Times are UTC."""

    channel_id: int
    user_id: int
    name: str | None
    kind: str
    since: datetime
    announced: bool
    # Of the appeal card; None for every other kind.
    appeal_id: int | None = None


def utc(moment: datetime) -> datetime:
    """Stored times are UTC; SQLite returns them without a zone."""
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


async def waiting_people(session: AsyncSession, chats: list[int]) -> list[Waiting]:
    """Everyone who waits in these chats, oldest first. Held wins over a waiting row."""
    people: dict[tuple[int, int], Waiting] = {}
    for channel_id in chats:
        profiles = await session.scalars(
            select(Profile)
            .where(Profile.status == STATUS_HELD, of_this_chat(Profile.channel_id, channel_id))
            .order_by(Profile.id)
            .execution_options(populate_existing=True)
        )
        for profile in profiles.all():
            name = profile.username_snapshot
            people.setdefault(
                (channel_id, profile.telegram_user_id),
                Waiting(
                    channel_id,
                    profile.telegram_user_id,
                    f"@{name}" if name else profile.display_name_snapshot,
                    HELD,
                    utc(profile.held_at or profile.created_at),
                    profile.announced_at is not None,
                ),
            )
        rows = await session.scalars(
            select(WaitingPerson)
            .where(WaitingPerson.channel_id == channel_id)
            .order_by(WaitingPerson.id)
            .execution_options(populate_existing=True)
        )
        for row in rows.all():
            if row.kind in (LINK_SENT, DECIDING, REFUSING):
                continue
            name = f"{row.name} (@{row.username})" if row.username else row.name
            appeal_id = None
            if row.kind == APPEAL:
                appeal_id = await _open_appeal_id(session, row.telegram_user_id, channel_id)
                if appeal_id is None:
                    continue
            people.setdefault(
                (channel_id, row.telegram_user_id),
                Waiting(
                    channel_id,
                    row.telegram_user_id,
                    name or None,
                    row.kind,
                    utc(row.created_at),
                    row.announced_at is not None,
                    appeal_id,
                ),
            )
    # A ban ends every wait but the wait for an answer about that ban, and the wait of
    # someone whose refused request is still open.
    found = [
        person
        for person in people.values()
        if person.kind in _OUTLIVES_A_BAN
        or not await active_account_ban(session, person.user_id, person.channel_id)
    ]
    return sorted(found, key=lambda person: person.since)


async def _open_appeal_id(session: AsyncSession, user_id: int, channel_id: int) -> int | None:
    """The appeal still to decide; None when the ban was lifted or replaced since."""
    since = await current_ban_since(session, user_id, channel_id)
    appeals = await pending_appeals(session, user_id, channel_id)
    if since is None or not appeals or predates(appeals[0], since):
        return None
    return appeals[0].id


async def record_waiting(
    channel_id: int, user_id: int, kind: str, name: str, username: str | None,
    *, evidence: dict | None = None,
) -> None:
    """Store a person with no profile who waits; a new request starts the wait again.

    Never raises: the alert about them is still sent.
    """
    try:
        async with db.SessionLocal() as session:
            row = await session.scalar(
                select(WaitingPerson).where(
                    WaitingPerson.telegram_user_id == user_id,
                    WaitingPerson.channel_id == channel_id,
                )
            )
            if row is None:
                row = WaitingPerson(channel_id=channel_id, telegram_user_id=user_id)
                session.add(row)
            row.retry_evidence = evidence
            row.kind = kind
            row.name = name[:256]
            row.username = username
            row.created_at = datetime.now(UTC)
            row.announced_at = None
            await session.commit()
    except SQLAlchemyError:
        logger.exception("Could not record that %s is waiting in %s", user_id, channel_id)


async def checkpoint_decision(session, token, *, blocked: bool, evidence=None) -> None:
    """Commit alongside the spent token, before releasing the database for Telegram."""
    await session.execute(update(WaitingPerson).where(
        WaitingPerson.channel_id == token.channel_id,
        WaitingPerson.telegram_user_id == token.telegram_user_id,
        WaitingPerson.kind.in_((LINK_SENT, *_WAITS_FOR_A_LINK)),
    ).values(kind=REFUSING if blocked else DECIDING, retry_evidence=evidence))


@dataclass(frozen=True)
class Recovered:
    """One person whose interrupted decision put them on the admins' list."""

    channel_id: int
    user_id: int
    name: str
    username: str | None
    # NOT_REMOVED or UNDECIDED.
    kind: str


async def _interrupted(session: AsyncSession) -> list[Recovered]:
    """The rows the recovery is about to change; empty when they cannot be read.

    It must be the first use of the session: a failed read is rolled back.
    """
    recovered_as = {REFUSING: NOT_REMOVED, DECIDING: UNDECIDED}
    try:
        rows = await session.execute(
            select(
                WaitingPerson.channel_id,
                WaitingPerson.telegram_user_id,
                WaitingPerson.name,
                WaitingPerson.username,
                WaitingPerson.kind,
            )
            .where(WaitingPerson.kind.in_(recovered_as))
            .order_by(WaitingPerson.id)
        )
        return [
            Recovered(chat, user, name, username, recovered_as[kind])
            for chat, user, name, username, kind in rows.all()
        ]
    except Exception:  # noqa: BLE001 — the list is only for the log: recovery goes on
        logger.exception("Could not read the interrupted decisions")
        await session.rollback()
        return []


async def recover_decisions(session: AsyncSession) -> list[Recovered]:
    """On single-poller startup, expose interrupted decisions without replaying them."""
    interrupted = await _interrupted(session)
    for original, recovered in ((REFUSING, NOT_REMOVED), (DECIDING, UNDECIDED)):
        await session.execute(update(WaitingPerson).where(
            WaitingPerson.kind == original
        ).values(kind=recovered, announced_at=None))
    return interrupted


async def forget_waiting(
    session: AsyncSession, channel_id: int, user_id: int, *, preserve_refusal: bool = False
) -> None:
    """Drop the waiting row; the caller commits.

    Not an appeal: only an admin's decision ends that wait.
    """
    await session.execute(
        delete(WaitingPerson).where(
            WaitingPerson.telegram_user_id == user_id,
            WaitingPerson.channel_id == channel_id,
            WaitingPerson.kind.not_in((APPEAL, REFUSING) if preserve_refusal else (APPEAL,)),
        )
    )


async def mark_refusing(
    session: AsyncSession, channel_id: int, user_id: int, name: str | None, username: str | None
) -> None:
    """Mark the person's wait as a refusal in progress; the caller commits.

    Not an appeal: a person has one row per chat, and that wait stays.
    """
    row = await session.scalar(
        select(WaitingPerson).where(
            WaitingPerson.telegram_user_id == user_id,
            WaitingPerson.channel_id == channel_id,
        )
    )
    if row is None:
        row = WaitingPerson(
            channel_id=channel_id,
            telegram_user_id=user_id,
            name=(name or "")[:256],
            username=username,
        )
        session.add(row)
    elif row.kind == APPEAL:
        return
    row.kind = REFUSING
    # Before a delete that spares this kind looks at the row.
    await session.flush()


async def forget_announced(session: AsyncSession, channel_id: int, user_id: int) -> None:
    """Count the person as not yet announced; the caller commits."""
    await session.execute(
        update(Profile)
        .where(
            Profile.telegram_user_id == user_id,
            Profile.status == STATUS_HELD,
            of_this_chat(Profile.channel_id, channel_id),
        )
        .values(announced_at=None)
    )
    await session.execute(
        update(WaitingPerson)
        .where(
            WaitingPerson.telegram_user_id == user_id,
            WaitingPerson.channel_id == channel_id,
            WaitingPerson.kind != APPEAL,
        )
        .values(announced_at=None)
    )


async def forget_appeal(session: AsyncSession, channel_id: int, user_id: int) -> None:
    """Drop the row of a decided appeal; the caller commits."""
    await session.execute(
        delete(WaitingPerson).where(
            WaitingPerson.telegram_user_id == user_id,
            WaitingPerson.channel_id == channel_id,
            WaitingPerson.kind == APPEAL,
        )
    )


async def remove_waiting(channel_id: int, user_id: int) -> None:
    """Drop the waiting row. Never fails the decision that ended the wait."""
    try:
        async with db.SessionLocal() as session:
            await forget_waiting(session, channel_id, user_id)
            await session.commit()
    except SQLAlchemyError:
        logger.exception("Could not remove %s from the waiting list", user_id)


async def end_wait_for_link(channel_id: int, user_id: int) -> None:
    """A link got through: no admin is needed for it, but the request is still open.

    A request that still needs a decision stays listed.
    """
    try:
        async with db.SessionLocal() as session:
            await session.execute(
                update(WaitingPerson)
                .where(
                    WaitingPerson.telegram_user_id == user_id,
                    WaitingPerson.channel_id == channel_id,
                    WaitingPerson.kind.in_(_WAITS_FOR_A_LINK),
                )
                .values(kind=LINK_SENT)
            )
            await session.commit()
    except SQLAlchemyError:
        logger.exception("Could not remove %s from the waiting list", user_id)


async def mark_announced(channel_id: int, user_ids: list[int]) -> None:
    """An admin destination received word of these people."""
    if not user_ids:
        return
    now = datetime.now(UTC)
    try:
        async with db.SessionLocal() as session:
            await session.execute(
                update(Profile)
                .where(
                    Profile.telegram_user_id.in_(user_ids),
                    of_this_chat(Profile.channel_id, channel_id),
                )
                .values(announced_at=now)
            )
            await session.execute(
                update(WaitingPerson)
                .where(
                    WaitingPerson.telegram_user_id.in_(user_ids),
                    WaitingPerson.channel_id == channel_id,
                )
                .values(announced_at=now)
            )
            await session.commit()
    except SQLAlchemyError:
        logger.exception("Could not mark people of chat %s as announced", channel_id)
