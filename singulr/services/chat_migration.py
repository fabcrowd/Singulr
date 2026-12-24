"""Move everything stored for a chat to the new id Telegram gave it.

A group that is upgraded to a supergroup gets a new chat id, and the old one stops working.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from singulr import db
from singulr.models import (
    AppealRecord,
    Ban,
    ChannelSecuritySettings,
    ChatRole,
    IPSession,
    MessageLog,
    Profile,
    VerificationToken,
    WaitingPerson,
)

# The service messages and a refused call can report the same move at once.
_lock = asyncio.Lock()


@dataclass(frozen=True)
class MovedChat:
    """The registered chat that moved, as it was stored under the old id."""

    role: str
    title: str
    assigned_by: int
    # The bot had already asked what the new id is for.
    asked_again: bool


async def move_chat(old_id: int, new_id: int) -> MovedChat | None:
    """Move every row of `old_id` to `new_id` in one transaction; safe to run twice.

    A row already stored for the new id gives way to the old chat's row. Returns None
    when the old id had no registration, as on every later run.
    """
    async with _lock, db.SessionLocal() as session:
        moved = await _move_registration(session, old_id, new_id)
        await _drop_duplicates(session, old_id, new_id)
        for column in (
            VerificationToken.channel_id,
            Profile.channel_id,
            WaitingPerson.channel_id,
            Ban.channel_id,
            MessageLog.channel_id,
            IPSession.channel_id,
            ChatRole.attached_channel_id,
            ChannelSecuritySettings.channel_id,
            ChannelSecuritySettings.admin_ops_chat_id,
        ):
            await session.execute(
                update(column.class_).where(column == old_id).values({column.key: new_id})
            )
        await session.commit()
    return moved


async def _move_registration(
    session: AsyncSession, old_id: int, new_id: int
) -> MovedChat | None:
    old = await session.get(ChatRole, old_id)
    if old is None:
        return None
    new = await session.get(ChatRole, new_id)
    moved = MovedChat(
        role=old.role,
        title=old.title or str(old_id),
        assigned_by=old.assigned_by,
        asked_again=new is not None and new.role == "pending",
    )
    if new is not None:
        await session.delete(new)
        await session.flush()
    # An alerts group or log chat attached to the new id gives way to the old chat's.
    attached = aliased(ChatRole)
    await session.execute(
        delete(ChatRole)
        .where(
            ChatRole.attached_channel_id == new_id,
            ChatRole.role.in_(
                select(attached.role).where(attached.attached_channel_id == old_id)
            ),
        )
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(ChatRole)
        .where(ChatRole.chat_id == old_id)
        .values(chat_id=new_id, chat_type="supergroup")
        .execution_options(synchronize_session=False)
    )
    return moved


async def _drop_duplicates(session: AsyncSession, old_id: int, new_id: int) -> None:
    """Remove rows of the new id that would sit beside a row of the old one."""
    # An appeal against a ban that gives way is about the ban that stays.
    newer, older = aliased(Ban), aliased(Ban)
    pairs = await session.execute(
        select(newer.id, older.id).where(
            newer.channel_id == new_id,
            older.channel_id == old_id,
            older.fingerprint_hash == newer.fingerprint_hash,
            older.telegram_user_id.is_not_distinct_from(newer.telegram_user_id),
        )
    )
    for newer_id, older_id in pairs.all():
        await session.execute(
            update(AppealRecord).where(AppealRecord.ban_id == newer_id).values(ban_id=older_id)
        )
        await session.execute(delete(Ban).where(Ban.id == newer_id))

    for column, key in (
        (ChannelSecuritySettings.channel_id, ()),
        (Profile.channel_id, ("telegram_user_id", "device_type")),
        (WaitingPerson.channel_id, ("telegram_user_id",)),
    ):
        model = column.class_
        old = aliased(model)
        same = select(old).where(
            old.channel_id == old_id,
            *(getattr(old, name) == getattr(model, name) for name in key),
        )
        await session.execute(
            delete(model)
            .where(column == new_id, same.exists())
            .execution_options(synchronize_session=False)
        )
