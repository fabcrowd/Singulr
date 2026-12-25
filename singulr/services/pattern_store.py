"""The stored timing patterns the copy check (R9d) reads. See ``copy_match``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.models import Profile, TypingPattern
from singulr.services.copy_match import SAMPLED_POSITIONS, Pattern, pattern_from_profile

# A sample is compared with those sent in this window, and deleted after it.
PATTERN_WINDOW_DAYS = 7
# The newest patterns of other accounts in the chat that one check reads.
PATTERN_ROWS = 100


def _chat(channel_id: int | None) -> int | None:
    """A row with no chat is the primary chat's (``chat_scope``), stored as that chat's."""
    return channel_id or get_settings().channel_id or None


def pattern_row(
    pattern: Pattern,
    *,
    telegram_user_id: int,
    channel_id: int | None,
    created_at: datetime | None = None,
) -> TypingPattern:
    """The row to add for one decided attempt."""
    return TypingPattern(
        channel_id=_chat(channel_id),
        telegram_user_id=telegram_user_id,
        created_at=created_at or datetime.now(UTC),
        down_gaps=pattern.down,
        client_gaps=pattern.client,
        sampled=pattern.sampled,
    )


async def recent_patterns(
    session: AsyncSession, *, telegram_user_id: int, channel_id: int | None
) -> list[Pattern]:
    """The newest patterns other accounts sent to this chat within the window."""
    since = datetime.now(UTC) - timedelta(days=PATTERN_WINDOW_DAYS)
    query = (
        select(TypingPattern.down_gaps, TypingPattern.client_gaps, TypingPattern.sampled)
        .where(
            TypingPattern.created_at >= since,
            TypingPattern.telegram_user_id != telegram_user_id,
        )
        .order_by(TypingPattern.created_at.desc(), TypingPattern.id.desc())
        .limit(PATTERN_ROWS)
    )
    if channel_id is not None:
        query = query.where(TypingPattern.channel_id == channel_id)
    return [Pattern(*row) for row in await session.execute(query)]


async def backfill_patterns(session: AsyncSession) -> int:
    """Give samples stored before patterns were kept a pattern; returns how many.

    Run at start. A person who already has a pattern in a chat is left alone, so a second
    run adds nothing.
    """
    since = datetime.now(UTC) - timedelta(days=PATTERN_WINDOW_DAYS)
    known = set(
        (
            await session.execute(
                select(TypingPattern.channel_id, TypingPattern.telegram_user_id)
            )
        ).all()
    )
    rows = await session.execute(
        select(
            Profile.channel_id,
            Profile.telegram_user_id,
            Profile.keystroke_profile,
            # A held write rewrites the sample and sets held_at.
            Profile.held_at,
            Profile.created_at,
        ).where((Profile.held_at >= since) | (Profile.created_at >= since))
    )
    added = 0
    for channel_id, user_id, profile, held_at, created_at in rows:
        written = held_at or created_at
        aware = written if written.tzinfo else written.replace(tzinfo=UTC)
        if aware < since or (_chat(channel_id), user_id) in known:
            continue
        count = (profile or {}).get("keystroke_count") or 0
        pattern = pattern_from_profile(profile, sampled=count > SAMPLED_POSITIONS)
        if not (pattern.down or pattern.client):
            continue
        session.add(
            pattern_row(
                pattern, telegram_user_id=user_id, channel_id=channel_id, created_at=aware
            )
        )
        added += 1
    await session.commit()
    return added
