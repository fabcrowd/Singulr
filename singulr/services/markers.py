"""The bot's own marks in the message log, told apart from logged messages."""

from __future__ import annotations

from sqlalchemy import and_, delete
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import MessageLog

# Key under which a sent alert is remembered in MessageLog.message_features.
ALERT_MARK = "watcher_alert_ban"
# Marks a stored row as "this account was sent an alert for this chat in private".
PRIVATE_CARD_MARK = "private_card"
# Marks a protected chat whose installer was promised the invite link and has none yet.
LINK_OWED_MARK = "link_owed"


def is_logged_message():
    """Filter for rows that record a message the person wrote."""
    return and_(
        *(
            MessageLog.message_features[mark].as_string().is_(None)
            for mark in (ALERT_MARK, PRIVATE_CARD_MARK, LINK_OWED_MARK)
        )
    )


async def owe_link(session: AsyncSession, channel_id: int) -> None:
    # No account: the mark is about the chat.
    session.add(
        MessageLog(telegram_user_id=0, channel_id=channel_id, message_features={LINK_OWED_MARK: "1"})
    )
    await session.commit()


async def take_owed_link(session: AsyncSession, channel_id: int) -> bool:
    """Remove the chat's mark; True when there was one, so only one caller sends the link."""
    result = await session.execute(
        delete(MessageLog)
        .where(
            MessageLog.channel_id == channel_id,
            MessageLog.message_features[LINK_OWED_MARK].as_string().is_not(None),
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return result.rowcount > 0
