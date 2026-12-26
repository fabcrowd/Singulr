"""Format ban history for admin-only review messages."""

from __future__ import annotations

from datetime import datetime

from singulr.models import Ban

# The reasons the admin buttons store, in words.
_REASON_WORDS = {
    "admin_ban": "an admin's decision",
    "admin_deny": "a check an admin denied",
}


def format_ban_history_list(
    bans: list[Ban], *, channel_id: int | None = None, title: str | None = None
) -> str:
    """Return admin lines: Banned on {date} for {reason} ({category}).

    channel_id and title are those of the chat the lines are for; no other chat is named.
    """
    if not bans:
        return "No prior ban records on file."
    lines: list[str] = []
    for ban in bans:
        banned_at: datetime | None = ban.banned_at
        date_label = banned_at.date().isoformat() if banned_at else "unknown date"
        # A record not yet stored has no category.
        category = (ban.category or "other").replace("_", " ")
        reason = ban.reason.strip()
        reason = _REASON_WORDS.get(reason, reason) or category
        status_note = f" [{ban.status}]" if ban.status != "active" else ""
        origin = ""
        if ban.channel_id and ban.channel_id == channel_id:
            origin = f' in "{title}"' if title else " in this chat"
        elif ban.channel_id:
            origin = " in a trusted chat"
        identity_parts = [
            f"@{ban.username_snapshot}" if ban.username_snapshot else None,
            ban.display_name_snapshot,
        ]
        known_identity = " / ".join(part for part in identity_parts if part)
        identity_note = f" — {known_identity}" if known_identity else ""
        lines.append(
            f"• Banned on {date_label}{origin} for {reason} "
            f"({category}){status_note}{identity_note}"
        )
    return "\n".join(lines)
