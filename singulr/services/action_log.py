"""One row per thing the bot, an admin or the operator did about a person or a chat."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr import db
from singulr.models import ActionLog, ChatRole

logger = logging.getLogger(__name__)

_NAME_LIMIT = 256
_REASON_LIMIT = 1000


class Action(StrEnum):
    ADMITTED = "admitted"
    FLAGGED = "flagged"
    HELD = "held"
    DENIED = "denied"
    APPROVED = "approved"
    DECLINED = "declined"
    BANNED = "banned"
    UNBANNED = "unbanned"
    APPEAL_FILED = "appeal_filed"
    APPEAL_REFUSED = "appeal_refused"
    EXPIRED = "expired"
    BOT_ADDED = "bot_added"
    BOT_REMOVED = "bot_removed"
    RIGHTS_CHANGED = "rights_changed"
    PROTECTION_ON = "protection_on"
    ALERTS_CHAT_SET = "alerts_chat_set"
    LOG_CHAT_SET = "log_chat_set"
    CHAT_MOVED = "chat_moved"
    SETTINGS_CHANGED = "settings_changed"
    SETUP_REMOVED = "setup_removed"


def admin_actor(admin) -> dict:
    """The actor fields of a row about something an admin did to a chat."""
    parts = (getattr(admin, "first_name", None), getattr(admin, "last_name", None))
    name = " ".join(part for part in parts if isinstance(part, str) and part)
    username = getattr(admin, "username", None)
    return {
        "actor_kind": "admin",
        "actor_id": admin.id,
        "actor_name": person_name(name or None, username if isinstance(username, str) else None),
    }


def chat_filing(row: ChatRole | None, chat_id: int, title: str = "", reason: str = "") -> dict:
    """Where a row about the chat `chat_id` is filed; `row` is that chat's role, if any.

    An alerts or log chat's rows go under the protected chat it serves, naming it in the reason.
    """
    title = title or (row.title if row else "")
    if row and row.role in ("ops", "log") and row.attached_channel_id:
        name = title or str(chat_id)
        return {
            "channel_id": row.attached_channel_id,
            "reason": f"{name}: {reason}" if reason else name,
        }
    return {"channel_id": chat_id, "chat_title": title or None, "reason": reason}


def person_name(name: str | None, username: str | None) -> str | None:
    """One name to show for a person; None when there is neither."""
    handle = f"@{username}" if username else ""
    if name and handle:
        return f"{name} ({handle})"
    return name or handle or None


async def record_action(
    action: Action,
    *,
    channel_id: int | None = None,
    subject_id: int | None = None,
    subject_name: str | None = None,
    actor_kind: str = "bot",
    actor_id: int | None = None,
    actor_name: str | None = None,
    reason: str = "",
    chat_title: str | None = None,
    session: AsyncSession | None = None,
) -> None:
    """Store one row. A failure is logged and never reaches the caller.

    ``chat_title`` is for a chat whose role row is not stored yet or is already deleted.
    With ``session`` the row is only added, and the caller's commit stores it. Without one
    it is committed here, so the caller must hold no uncommitted write.
    """
    try:
        row = ActionLog(
            action=action.value,
            channel_id=channel_id or None,
            subject_id=subject_id,
            subject_name=subject_name[:_NAME_LIMIT] if subject_name else None,
            actor_kind=actor_kind,
            actor_id=actor_id,
            actor_name=actor_name[:_NAME_LIMIT] if actor_name else None,
            reason=(reason or "")[:_REASON_LIMIT],
            chat_title=chat_title[:_NAME_LIMIT] if chat_title else None,
        )
        if session is None:
            async with db.SessionLocal() as own:
                await _add(own, row)
                await own.commit()
        else:
            await _add(session, row)
    except Exception:  # noqa: BLE001 — the row is a record: the action goes on without it
        logger.exception("Could not log the %s action in chat %s", action, channel_id)


@dataclass(frozen=True)
class ChatLog:
    """What the log holds about one chat."""

    count: int
    latest: datetime
    # The title on the newest row that has one.
    title: str | None


def _rows_of(channel_id: int | None):
    """Filter for one chat's rows; None is the rows that are about no chat."""
    if channel_id is None:
        return ActionLog.channel_id.is_(None)
    return ActionLog.channel_id == channel_id


async def chats_with_rows(session: AsyncSession) -> dict[int | None, ChatLog]:
    """Every chat that has rows, keyed by its id (None: no chat)."""
    ranked = (
        select(
            ActionLog.channel_id,
            ActionLog.chat_title,
            func.row_number()
            .over(
                partition_by=ActionLog.channel_id,
                order_by=(ActionLog.at.desc(), ActionLog.id.desc()),
            )
            .label("place"),
        )
        .where(ActionLog.chat_title.is_not(None))
        .subquery()
    )
    titled = await session.execute(
        select(ranked.c.channel_id, ranked.c.chat_title).where(ranked.c.place == 1)
    )
    titles = {channel_id: title for channel_id, title in titled.all()}
    totals = await session.execute(
        select(ActionLog.channel_id, func.count(), func.max(ActionLog.at)).group_by(
            ActionLog.channel_id
        )
    )
    return {
        channel_id: ChatLog(count, latest, titles.get(channel_id))
        for channel_id, count, latest in totals.all()
    }


async def count_rows(session: AsyncSession, channel_id: int | None) -> int:
    """How many rows one chat has."""
    return await session.scalar(
        select(func.count()).select_from(ActionLog).where(_rows_of(channel_id))
    )


async def first_row_at(session: AsyncSession, channel_id: int | None) -> datetime | None:
    """When the earliest row of one chat was written."""
    return await session.scalar(select(func.min(ActionLog.at)).where(_rows_of(channel_id)))


async def newest_rows(
    session: AsyncSession, channel_id: int | None, *, limit: int, offset: int = 0
) -> list[ActionLog]:
    """One chat's rows, newest first."""
    rows = await session.scalars(
        select(ActionLog)
        .where(_rows_of(channel_id))
        .order_by(ActionLog.at.desc(), ActionLog.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(rows.all())


async def _add(session: AsyncSession, row: ActionLog) -> None:
    if row.channel_id and row.chat_title is None:
        # The caller's pending rows are not flushed for this read.
        with session.no_autoflush:
            title = await session.scalar(
                select(ChatRole.title).where(ChatRole.chat_id == row.channel_id)
            )
        row.chat_title = title or None
    session.add(row)
