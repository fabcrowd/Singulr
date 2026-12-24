"""Which stored rows belong to one chat."""

from __future__ import annotations

from sqlalchemy import or_

from singulr.config import get_settings


def of_this_chat(column, channel_id: int):
    """Filter for rows of this chat. A row with no chat predates scoping: the primary's.

    The primary chat is the configured one only. With none, such rows are nobody's.
    """
    primary = get_settings().channel_id
    if not primary or channel_id != primary:
        return column == channel_id
    return or_(column == channel_id, column.is_(None), column == 0)
