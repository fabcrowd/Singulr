"""What an admin needs to hear during install: invite link, open doors, missing rights."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden, TelegramError

logger = logging.getLogger(__name__)

INVITE_LINK_NAME = "Singulr verified"

# Telegram's own words for the switches. A channel calls the invite right
# "Add Subscribers"; both names are given because apps differ.
_CHANNEL_RIGHTS = (("can_invite_users", "Invite Users via Link (or Add Subscribers)"),)
_GROUP_RIGHTS = (
    ("can_invite_users", "Invite Users via Link"),
    ("can_restrict_members", "Ban Users"),
)


def missing_rights(member, chat_type: str) -> list[str]:
    """Names of the administrator switches the bot lacks in a protected chat."""
    needed = _CHANNEL_RIGHTS if chat_type == ChatType.CHANNEL else _GROUP_RIGHTS
    status = getattr(member, "status", None)
    if status in ("member", "restricted"):
        return [label for _, label in needed]
    if status != "administrator":
        return []
    return [label for attr, label in needed if getattr(member, attr, None) is False]


def rights_text(title: str, missing: list[str]) -> str:
    """Which switch to turn on, and where."""
    effect = "Without this I cannot check new members."
    if missing == ["Ban Users"]:
        effect = "Without this I can check new members but cannot ban anyone."
    return (
        f'In "{title}" I am missing: {" and ".join(missing)}.\n'
        f"{effect}\n"
        f'Open "{title}", tap its name, tap Administrators, tap me. '
        "Turn it on and save. Then send /setup to check again."
    )


async def bot_missing_rights(bot, chat_id: int, chat_type: str) -> list[str]:
    """Ask Telegram what the bot may do in a chat; empty when it cannot be read."""
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id, me.id)
    except Exception as exc:  # noqa: BLE001 — a failed check must not stop setup
        logger.info("Could not read my rights in %s: %s", chat_id, exc)
        return []
    return missing_rights(member, chat_type)


async def door_warning(bot, chat_id: int, title: str) -> str | None:
    """Warning when people can get into the chat without sending a join request."""
    try:
        chat = await bot.get_chat(chat_id)
    except TelegramError as exc:
        logger.info("Could not read chat %s: %s", chat_id, exc)
        return None
    username = getattr(chat, "username", None)
    if not username:
        return None
    if chat.type == ChatType.CHANNEL:
        return (
            f'Warning: "{title}" is a public channel. Anyone can join through '
            f"@{username} without asking, and I cannot check them.\n"
            "I only check people who use my invite link. To check everyone, open the "
            "channel settings and make the channel private."
        )
    # join_by_request: "True, if all users directly joining the supergroup without
    # using an invite link need to be approved by supergroup administrators".
    if chat.type == ChatType.SUPERGROUP and getattr(chat, "join_by_request", None) is not True:
        return (
            f'Warning: "{title}" is a public group. People who join through '
            f"@{username} are not checked.\n"
            "Open the group settings and turn on Approve new members, or make the "
            "group private."
        )
    return None


async def send_share_link(
    bot,
    reply: Callable[[str], Awaitable[object]],
    chat_id: int,
    title: str,
    *,
    intro: str = "",
    outro: str = "",
) -> None:
    """Make an invite link that needs approval, give it to the admin, warn once.

    intro and outro go into the same message as the link, or as the failure text.
    """

    def _framed(text: str) -> str:
        return "\n\n".join(part for part in (intro, text, outro) if part)

    try:
        link = await bot.create_chat_invite_link(
            chat_id=chat_id, name=INVITE_LINK_NAME, creates_join_request=True
        )
    except (BadRequest, Forbidden) as exc:
        logger.warning("Could not create an invite link for %s: %s", chat_id, exc)
        await reply(
            _framed(
                f'I could not make the invite link for "{title}".\n'
                f'Open "{title}", tap its name, tap Administrators, tap me. '
                "Turn on Invite Users via Link (a channel may call it Add Subscribers) "
                "and save.\n"
                "Then send /setup and tap Get invite link."
            )
        )
        return
    except TelegramError as exc:
        logger.warning("Could not create an invite link for %s: %s", chat_id, exc)
        await reply(
            _framed(
                f'Telegram did not answer, so I have no invite link for "{title}" yet.\n'
                "Send /setup and tap Get invite link to try again."
            )
        )
        return
    await reply(
        _framed(
            f'Here is the invite link for "{title}":\n{link.invite_link}\n\n'
            "Share this link. Everyone who uses it is checked before they get in."
        )
    )
    warning = await door_warning(bot, chat_id, title)
    if warning:
        await reply(warning)
