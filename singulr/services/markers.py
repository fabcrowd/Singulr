"""The bot's own marks in the message log, told apart from logged messages."""

from __future__ import annotations

from sqlalchemy import and_, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import MessageLog

# Key under which a sent alert is remembered in MessageLog.message_features.
ALERT_MARK = "watcher_alert_ban"
# No longer written. Rows stored by earlier versions stay until the retention purge, and are
# still not messages.
PRIVATE_CARD_MARK = "private_card"
# Marks a protected chat whose installer was promised the invite link and has none yet.
LINK_OWED_MARK = "link_owed"
# Beside LINK_OWED_MARK: the id of the admin who was given that promise.
LINK_OWED_TO = "link_owed_to"


def is_logged_message(model=MessageLog):
    """Filter for rows that record a message the person wrote."""
    return and_(
        *(
            model.message_features[mark].as_string().is_(None)
            for mark in (ALERT_MARK, PRIVATE_CARD_MARK, LINK_OWED_MARK)
        )
    )


async def owe_link(session: AsyncSession, channel_id: int, promised_to: int) -> None:
    # No account: the mark is about the chat.
    features = {LINK_OWED_MARK: "1", LINK_OWED_TO: str(promised_to)}
    session.add(MessageLog(telegram_user_id=0, channel_id=channel_id, message_features=features))
    await session.commit()


async def owed_link_recipient(session: AsyncSession, channel_id: int, default: int) -> int | None:
    """Who the chat's link is owed to; None when none is owed."""
    features = await session.scalar(
        select(MessageLog.message_features)
        .where(
            MessageLog.channel_id == channel_id,
            MessageLog.message_features[LINK_OWED_MARK].as_string().is_not(None),
        )
        .limit(1)
    )
    if features is None:
        return None
    # A mark stored without a name goes to the chat's installer.
    return int(features.get(LINK_OWED_TO, default))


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
