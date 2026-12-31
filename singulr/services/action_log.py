"""One row per thing the bot, an admin or the operator did about a person."""

from __future__ import annotations

import logging
from enum import StrEnum

from sqlalchemy import select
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
    session: AsyncSession | None = None,
) -> None:
    """Store one row. A failure is logged and never reaches the caller.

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
        )
        if session is None:
            async with db.SessionLocal() as own:
                await _add(own, row)
                await own.commit()
        else:
            await _add(session, row)
    except Exception:  # noqa: BLE001 — the row is a record: the action goes on without it
        logger.exception("Could not log the %s action in chat %s", action, channel_id)


async def _add(session: AsyncSession, row: ActionLog) -> None:
    if row.channel_id:
        # The caller's pending rows are not flushed for this read.
        with session.no_autoflush:
            title = await session.scalar(
                select(ChatRole.title).where(ChatRole.chat_id == row.channel_id)
            )
        row.chat_title = title or None
    session.add(row)
