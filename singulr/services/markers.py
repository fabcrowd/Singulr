"""The bot's own marks in the message log, told apart from logged messages."""

from __future__ import annotations

from sqlalchemy import and_

from singulr.models import MessageLog

# Key under which a sent alert is remembered in MessageLog.message_features.
ALERT_MARK = "watcher_alert_ban"
# Marks a stored row as "this account was sent an alert for this chat in private".
PRIVATE_CARD_MARK = "private_card"


def is_logged_message():
    """Filter for rows that record a message the person wrote."""
    return and_(
        *(
            MessageLog.message_features[mark].as_string().is_(None)
            for mark in (ALERT_MARK, PRIVATE_CARD_MARK)
        )
    )
