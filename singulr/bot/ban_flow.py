"""Inline keyboard flow for admin ban category and severity selection."""

from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from singulr.domain.ban_taxonomy import BanCategory, BanSeverity

# In front of a button that gives a reason for a ban made in Telegram: it never bans.
REASON_PREFIX = "why_"


def category_keyboard(
    channel_id: int, user_id: int, *, reason_only: bool = False
) -> InlineKeyboardMarkup:
    """Build category picker buttons (callback: ban_cat_<value>_<chat>_<user>).

    Every step carries the chat and the user, so a restart or a second admin can go on.
    ``reason_only`` asks why a ban that is already in place was made: there is
    nothing to cancel.
    """
    prefix = REASON_PREFIX if reason_only else ""
    target = f"{channel_id}_{user_id}"
    rows: list[list[InlineKeyboardButton]] = []
    categories = list(BanCategory)
    for index in range(0, len(categories), 2):
        pair = categories[index : index + 2]
        rows.append(
            [
                InlineKeyboardButton(
                    cat.value.replace("_", " ").title(),
                    callback_data=f"{prefix}ban_cat_{cat.value}_{target}",
                )
                for cat in pair
            ]
        )
    if not reason_only:
        rows.append([InlineKeyboardButton("Cancel", callback_data=f"ban_cancel_{channel_id}")])
    return InlineKeyboardMarkup(rows)


def severity_keyboard(
    category: BanCategory, channel_id: int, user_id: int, *, reason_only: bool = False
) -> InlineKeyboardMarkup:
    """Build severity buttons (callback: ban_sev_<value>_<category number>_<chat>_<user>).

    The category is a number to stay within Telegram's 64 bytes of callback data.
    """
    target = f"{list(BanCategory).index(category)}_{channel_id}_{user_id}"
    prefix = REASON_PREFIX if reason_only else ""
    rows = [
        [
            InlineKeyboardButton(
                sev.value.title(), callback_data=f"{prefix}ban_sev_{sev.value}_{target}"
            )
            for sev in BanSeverity
        ]
    ]
    if not reason_only:
        rows.append([InlineKeyboardButton("Cancel", callback_data=f"ban_cancel_{channel_id}")])
    return InlineKeyboardMarkup(rows)


def parse_category_step(callback_data: str) -> tuple[BanCategory, int, int] | None:
    """Parse the category button into (category, chat, user)."""
    parts = callback_data.rsplit("_", 2)
    if len(parts) != 3:
        return None
    category = parse_ban_category(parts[0])
    try:
        channel_id, user_id = int(parts[1]), int(parts[2])
    except ValueError:
        return None
    return (category, channel_id, user_id) if category is not None else None


def parse_severity_step(
    callback_data: str,
) -> tuple[BanSeverity, BanCategory, int, int] | None:
    """Parse the severity button into (severity, category, chat, user)."""
    parts = callback_data.rsplit("_", 3)
    if len(parts) != 4:
        return None
    severity = parse_ban_severity(parts[0])
    try:
        index, channel_id, user_id = (int(part) for part in parts[1:])
    except ValueError:
        return None
    categories = list(BanCategory)
    if severity is None or not 0 <= index < len(categories):
        return None
    return severity, categories[index], channel_id, user_id


def parse_ban_category(callback_data: str) -> BanCategory | None:
    """Parse ban_cat_<category> callback payload."""
    if not callback_data.startswith("ban_cat_"):
        return None
    value = callback_data.removeprefix("ban_cat_")
    try:
        return BanCategory(value)
    except ValueError:
        return None


def parse_ban_severity(callback_data: str) -> BanSeverity | None:
    """Parse ban_sev_<severity> callback payload."""
    if not callback_data.startswith("ban_sev_"):
        return None
    value = callback_data.removeprefix("ban_sev_")
    try:
        return BanSeverity(value)
    except ValueError:
        return None


def parse_ban_user_id(callback_data: str) -> int | None:
    """Parse ban_<user_id> start-step callback payload."""
    if not callback_data.startswith("ban_"):
        return None
    if callback_data.startswith("ban_cat_") or callback_data.startswith("ban_sev_"):
        return None
    suffix = callback_data.removeprefix("ban_")
    if not suffix.isdigit():
        return None
    return int(suffix)


def is_ban_start(callback_data: str) -> bool:
    """True for a ban start payload: `ban_<user>` or `ban_<channel>_<user>`.

    Excludes the `ban_cat_`/`ban_sev_` follow-up steps.
    """
    if not callback_data.startswith("ban_"):
        return False
    if callback_data.startswith("ban_cat_") or callback_data.startswith("ban_sev_"):
        return False
    parts = callback_data.removeprefix("ban_").split("_")
    if len(parts) not in (1, 2):
        return False
    return all(part.lstrip("-").isdigit() for part in parts)
