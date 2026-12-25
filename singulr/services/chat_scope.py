"""Which stored rows belong to one chat."""

from __future__ import annotations

from sqlalchemy import or_

from singulr.config import get_settings


def of_this_chat(column, channel_id: int):
    """Filter for rows of this chat. A row with no chat predates scoping: the primary's.

    The primary chat is the configured one only. With none, such rows are nobody's.
    """
    values = chat_values(column, channel_id)
    return values[0] if len(values) == 1 else or_(*values)


def chat_values(column, channel_id: int) -> list:
    """``of_this_chat`` as one condition per stored value, so each can follow an index's order."""
    primary = get_settings().channel_id
    if not primary or channel_id != primary:
        return [column == channel_id]
    return [column == channel_id, column.is_(None), column == 0]
