"""Who waits for an admin's decision, read from stored state.

Held people have a held profile row. People the bot could not send a link to, and join
requests that were too old to message, have a row in `waiting_people`.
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
from singulr.services.reverification import STATUS_HELD

logger = logging.getLogger(__name__)

HELD = "held"
LINK_NOT_SENT = "link_not_sent"
LATE_REQUEST = "late_request"


@dataclass(frozen=True)
class Waiting:
    """One person waiting in one chat. Times are UTC."""

    channel_id: int
    user_id: int
    name: str | None
    kind: str
    since: datetime
    announced: bool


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
            name = f"{row.name} (@{row.username})" if row.username else row.name
            people.setdefault(
                (channel_id, row.telegram_user_id),
                Waiting(
                    channel_id,
                    row.telegram_user_id,
                    name or None,
                    row.kind,
                    utc(row.created_at),
                    row.announced_at is not None,
                ),
            )
    found = [
        person
        for person in people.values()
        if not await active_account_ban(session, person.user_id, person.channel_id)
    ]
    return sorted(found, key=lambda person: person.since)


async def record_waiting(
    channel_id: int, user_id: int, kind: str, name: str, username: str | None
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
            row.kind = kind
            row.name = name[:256]
            row.username = username
            row.created_at = datetime.now(UTC)
            row.announced_at = None
            await session.commit()
    except SQLAlchemyError:
        logger.exception("Could not record that %s is waiting in %s", user_id, channel_id)


async def forget_waiting(session: AsyncSession, channel_id: int, user_id: int) -> None:
    """Drop the waiting row; the caller commits."""
    await session.execute(
        delete(WaitingPerson).where(
            WaitingPerson.telegram_user_id == user_id, WaitingPerson.channel_id == channel_id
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
