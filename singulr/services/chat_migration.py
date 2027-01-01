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
    ActionLog,
    AppealClearance,
    AppealRecord,
    Ban,
    BanDeviceToken,
    ChannelSecuritySettings,
    ChatFormerId,
    ChatRole,
    IPSession,
    MessageLog,
    Profile,
    TypingPattern,
    VerificationToken,
    WaitingPerson,
)
from singulr.services.action_log import Action, chat_filing, record_action
from singulr.services.bans import remember_token
from singulr.services.pattern_store import trim_patterns
from singulr.services.reinstatement import BAN_STATUS_ACTIVE

# The service messages and a refused call can report the same move at once.
_lock = asyncio.Lock()

# Buttons sent before an upgrade still name the old id. Held in memory only.
MOVED_IDS_KEPT = 1000
_moved_ids: dict[int, int] = {}

# Of two profiles of one person the higher state stays; states not listed rank lowest.
_STATE_RANK = {"approved": 1, "reverification_required": 2, "held": 3, "banned": 4}


# Pending chats whose question is still held back, so the installer has not seen it.
_unasked: set[int] = set()


def hold_question(chat_id: int) -> None:
    _unasked.add(chat_id)


def release_question(chat_id: int) -> None:
    _unasked.discard(chat_id)


def current_chat_id(chat_id: int) -> int:
    """The id a moved chat has now, or the id itself."""
    return _moved_ids.get(chat_id, chat_id)


def forget_moves() -> None:
    _moved_ids.clear()


async def register_protected_chat(chat_id: int, title: str, assigned_by: int) -> None:
    """Store a protected chat that only the settings named, so a restart knows its new id."""
    async with _lock, db.SessionLocal() as session:
        row = await session.get(ChatRole, chat_id)
        if row is None:
            row = ChatRole(chat_id=chat_id, title="")
            session.add(row)
        elif row.role != "pending":
            return
        row.role = "channel"
        row.chat_type = "supergroup"
        row.title = title or row.title
        row.assigned_by = assigned_by
        await session.commit()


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

    A row already stored for the new id gives way to the old chat's row, except an
    active ban or a stricter profile state. Returns None when the old id had no
    registration, as on every later run.
    """
    if old_id == new_id:
        return None
    async with _lock, db.SessionLocal() as session:
        held = await session.get(ChatRole, old_id)
        moved = await _move_registration(session, old_id, new_id)
        await _drop_duplicates(session, old_id, new_id)
        # A registry record stays under the id it was written with. Before `channel_id` moves.
        await session.execute(
            update(Ban)
            .where(
                Ban.channel_id == old_id,
                Ban.chain_tx.is_not(None),
                Ban.chain_channel_id.is_(None),
            )
            .values(chain_channel_id=old_id)
        )
        stored = 0
        for column in (
            VerificationToken.channel_id,
            Profile.channel_id,
            WaitingPerson.channel_id,
            Ban.channel_id,
            AppealClearance.channel_id,
            MessageLog.channel_id,
            IPSession.channel_id,
            TypingPattern.channel_id,
            ChatRole.attached_channel_id,
            ChannelSecuritySettings.channel_id,
            ChannelSecuritySettings.admin_ops_chat_id,
            ActionLog.channel_id,
            ChatFormerId.channel_id,
        ):
            result = await session.execute(
                update(column.class_).where(column == old_id).values({column.key: new_id})
            )
            stored += result.rowcount
        # Kept apart from the bans: a ban row can be rewritten, and the registry still knows
        # the chat by this id.
        if await session.get(ChatFormerId, old_id) is None:
            session.add(ChatFormerId(former_id=old_id, channel_id=new_id))
        await trim_patterns(session, new_id)
        await session.commit()
        _moved_ids[old_id] = new_id
        if len(_moved_ids) > MOVED_IDS_KEPT:
            del _moved_ids[next(iter(_moved_ids))]
    # A chat named only by the settings has no registration; its stored rows show it moved.
    # A later report of the same move finds nothing left and writes no second row.
    if moved is not None or stored:
        await record_action(
            Action.CHAT_MOVED, **chat_filing(held, new_id, reason=f"Was {old_id}")
        )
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
        asked_again=new is not None and new.role == "pending" and new_id not in _unasked,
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


async def _drop_duplicate_profiles(session: AsyncSession, old_id: int, new_id: int) -> None:
    newer, older = aliased(Profile), aliased(Profile)
    pairs = await session.execute(
        select(newer.id, older.id, newer.status, older.status).where(
            newer.channel_id == new_id,
            older.channel_id == old_id,
            older.telegram_user_id == newer.telegram_user_id,
            older.device_type == newer.device_type,
        )
    )
    for newer_id, older_id, newer_status, older_status in pairs.all():
        stricter = _STATE_RANK.get(newer_status, 0) > _STATE_RANK.get(older_status, 0)
        await session.execute(delete(Profile).where(Profile.id == (older_id if stricter else newer_id)))


async def _move_remembered_tokens(session: AsyncSession, goes: int, stays: int) -> None:
    """Hand a dropped ban's browsers to the one that stays; no row outlives its ban.

    The dropped ban's own token comes first. A later ban can get the dropped id. The browsers of a lifted ban are not handed to an
    active one, which would make them block again.
    """
    going, staying = await session.get(Ban, goes), await session.get(Ban, stays)
    if going.status == BAN_STATUS_ACTIVE or staying.status != BAN_STATUS_ACTIVE:
        tokens = await session.scalars(
            select(BanDeviceToken.device_token_hash)
            .where(BanDeviceToken.ban_id == goes)
            .order_by(BanDeviceToken.id)
        )
        own = [going.device_token_hash] if going.device_token_hash else []
        for token in [*own, *tokens.all()]:
            await remember_token(session, staying, token)
    await session.execute(delete(BanDeviceToken).where(BanDeviceToken.ban_id == goes))


async def _drop_duplicates(session: AsyncSession, old_id: int, new_id: int) -> None:
    """Remove rows of the new id that would sit beside a row of the old one."""
    # An appeal against a ban that gives way is about the ban that stays.
    newer, older = aliased(Ban), aliased(Ban)
    pairs = await session.execute(
        select(
            older.fingerprint_hash, older.telegram_user_id,
            newer.id, older.id, newer.status, older.status,
        )
        .where(
            newer.channel_id == new_id,
            older.channel_id == old_id,
            older.fingerprint_hash == newer.fingerprint_hash,
            older.telegram_user_id.is_not_distinct_from(newer.telegram_user_id),
        )
        .order_by(older.id, newer.id)
    )
    # Several pairs can name one row, so all rows of one ban are settled together.
    groups: dict[tuple[str, int | None], tuple[dict[int, str], dict[int, str]]] = {}
    for fingerprint, user_id, newer_id, older_id, newer_status, older_status in pairs.all():
        old_rows, new_rows = groups.setdefault((fingerprint, user_id), ({}, {}))
        old_rows[older_id], new_rows[newer_id] = older_status, newer_status
    for old_rows, new_rows in groups.values():
        rows = old_rows | new_rows
        # An active ban is never given up for one that no longer counts.
        stays = next(
            (ban_id for ban_id, status in rows.items() if status == BAN_STATUS_ACTIVE),
            next(iter(rows)),
        )
        for goes in [ban_id for ban_id in rows if ban_id != stays]:
            await session.execute(
                update(AppealRecord).where(AppealRecord.ban_id == goes).values(ban_id=stays)
            )
            await session.execute(
                update(AppealClearance)
                .where(AppealClearance.ban_id == goes)
                .values(ban_id=stays)
            )
            await _move_remembered_tokens(session, goes, stays)
            await session.execute(delete(Ban).where(Ban.id == goes))

    await _drop_duplicate_profiles(session, old_id, new_id)

    for column, key in (
        (ChannelSecuritySettings.channel_id, ()),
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
