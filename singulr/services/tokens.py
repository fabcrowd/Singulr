"""Token generation and validation."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.models import VerificationToken

MAX_TOKENS_PER_USER_CHANNEL_PER_24H = 5


class TokenRateLimitError(Exception):
    """Raised when a user exceeds the per-day token generation limit for one chat."""

    def __init__(self, message: str, retry_at: datetime | None = None) -> None:
        super().__init__(message)
        self.retry_at = retry_at


async def _recent_token_times(
    session: AsyncSession, telegram_user_id: int, channel_id: int
) -> list[datetime]:
    """Issue times, oldest first, of this user's tokens for one chat in the last 24 hours."""
    window_start = datetime.now(UTC) - timedelta(hours=24)
    rows = await session.scalars(
        select(VerificationToken.created_at)
        .where(
            VerificationToken.telegram_user_id == telegram_user_id,
            VerificationToken.channel_id == channel_id,
            VerificationToken.created_at >= window_start,
        )
        .order_by(VerificationToken.created_at)
    )
    return list(rows.all())


async def expire_unused_tokens(
    session: AsyncSession, telegram_user_id: int, channel_id: int | None
) -> None:
    """Expire this user's unused links for one chat, or for every chat when it is None.

    They are not marked used: that is what a person who already sent the form is told.
    The caller commits.
    """
    conditions = [
        VerificationToken.telegram_user_id == telegram_user_id,
        VerificationToken.used.is_(False),
    ]
    if channel_id is not None:
        conditions.append(VerificationToken.channel_id == channel_id)
    rows = (await session.scalars(select(VerificationToken).where(*conditions))).all()
    ended = datetime.now(UTC) - timedelta(seconds=1)
    for row in rows:
        row.expires_at = min(row.expires_at.replace(tzinfo=UTC), ended)


async def create_token(
    session: AsyncSession,
    telegram_user_id: int,
    channel_id: int,
    *,
    join_username: str | None = None,
    join_display_name: str | None = None,
    join_language_code: str | None = None,
    join_has_profile_photo: bool | None = None,
    join_channel_title: str | None = None,
) -> str:
    """Create a single-use verification token."""
    issued = await _recent_token_times(session, telegram_user_id, channel_id)
    if len(issued) >= MAX_TOKENS_PER_USER_CHANNEL_PER_24H:
        oldest_counted = issued[-MAX_TOKENS_PER_USER_CHANNEL_PER_24H]
        raise TokenRateLimitError(
            f"User {telegram_user_id} exceeded {MAX_TOKENS_PER_USER_CHANNEL_PER_24H} "
            f"tokens per 24h for chat {channel_id}",
            # SQLite returns naive UTC timestamps.
            retry_at=oldest_counted.replace(tzinfo=oldest_counted.tzinfo or UTC)
            + timedelta(hours=24),
        )

    # Only the latest link works.
    await expire_unused_tokens(session, telegram_user_id, channel_id)
    await session.commit()

    settings = get_settings()
    token = secrets.token_urlsafe(32)
    expires = datetime.now(UTC) + timedelta(minutes=settings.token_expiry_minutes)
    row = VerificationToken(
        token=token,
        telegram_user_id=telegram_user_id,
        channel_id=channel_id,
        expires_at=expires,
        used=False,
        join_username=join_username,
        join_display_name=join_display_name,
        join_language_code=join_language_code,
        join_has_profile_photo=join_has_profile_photo,
        join_channel_title=join_channel_title,
    )
    session.add(row)
    await session.commit()
    return token


async def lookup_token(session: AsyncSession, token: str) -> VerificationToken | None:
    """Return token row regardless of used or expired state."""
    return await session.scalar(select(VerificationToken).where(VerificationToken.token == token))


async def validate_token(session: AsyncSession, token: str) -> VerificationToken | None:
    """Return token row if valid and unused."""
    row = await lookup_token(session, token)
    if not row or row.used:
        return None
    if row.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
        return None
    return row


async def claim_verification_token(session: AsyncSession, token: str) -> VerificationToken | None:
    """Atomically consume a valid token; None if missing, expired, or already used."""
    now = datetime.now(UTC)
    result = await session.execute(
        update(VerificationToken)
        .where(
            VerificationToken.token == token,
            VerificationToken.used.is_(False),
        )
        .values(used=True)
    )
    if result.rowcount == 0:
        return None
    # A row this session already read is returned without reading it again: a second select
    # would not overwrite its loaded values either, and the update above set ``used`` on it.
    row = await session.get(VerificationToken, token)
    if row is None:
        return None
    expires = row.expires_at.replace(tzinfo=UTC) if row.expires_at.tzinfo is None else row.expires_at
    if expires < now:
        row.used = True
        await session.flush()
        return None
    await session.flush()
    return row


async def mark_token_used(session: AsyncSession, token: str) -> None:
    """Mark token as consumed (idempotent if already marked)."""
    row = await session.scalar(select(VerificationToken).where(VerificationToken.token == token))
    if row and not row.used:
        row.used = True
        await session.commit()
