"""Admin-triggered member reverification."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import Profile
from singulr.services.chat_scope import of_this_chat

STATUS_REVERIFICATION_REQUIRED = "reverification_required"
STATUS_APPROVED = "approved"
# A held joiner's evidence is kept under this status until an admin approves or bans them.
STATUS_HELD = "held"
# Not a member of the chat and nothing pending there: they left, or were unbanned.
STATUS_LEFT = "left"
# A member asked to reverify is still a member; held and banned profiles are not.
MEMBER_STATUSES = (STATUS_APPROVED, STATUS_REVERIFICATION_REQUIRED)


async def get_profile(
    session: AsyncSession,
    telegram_user_id: int,
    device_type: str | None = None,
    *,
    channel_id: int | None = None,
) -> Profile | None:
    """Load a member profile by Telegram user id, optionally filtered by device type and chat."""
    query = select(Profile).where(Profile.telegram_user_id == telegram_user_id)
    if device_type is not None:
        query = query.where(Profile.device_type == device_type)
    if channel_id is not None:
        query = query.where(of_this_chat(Profile.channel_id, channel_id))
    return await session.scalar(query)


async def get_all_profiles(session: AsyncSession, telegram_user_id: int) -> list[Profile]:
    """Return all device-type profiles for a Telegram user (mobile + desktop)."""
    rows = await session.scalars(
        select(Profile).where(Profile.telegram_user_id == telegram_user_id)
    )
    return list(rows.all())


async def require_reverification(session: AsyncSession, telegram_user_id: int) -> Profile | None:
    """Flag all device profiles for mandatory reverification; returns one profile or None.

    The operator's request, so it covers every chat. Only where the person is a member:
    flagging a held, banned or left row would turn it into a member's.
    """
    profiles = [
        profile
        for profile in await get_all_profiles(session, telegram_user_id)
        if profile.status in MEMBER_STATUSES
    ]
    if not profiles:
        return None
    for profile in profiles:
        profile.status = STATUS_REVERIFICATION_REQUIRED
    await session.commit()
    return profiles[0]


def is_reverification_required(profile: Profile | None) -> bool:
    """True when the profile must complete verification again."""
    return profile is not None and profile.status == STATUS_REVERIFICATION_REQUIRED
