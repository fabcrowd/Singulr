"""Which stored rows belong to one chat."""

from __future__ import annotations

from sqlalchemy import or_

from singulr.config import get_settings


def of_this_chat(column, channel_id: int):
    """Filter for rows of this chat. A row with no chat predates scoping: the primary's."""
    if channel_id != get_settings().channel_id:
        return column == channel_id
    return or_(column == channel_id, column.is_(None), column == 0)
