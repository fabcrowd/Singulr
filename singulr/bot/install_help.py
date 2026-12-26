"""What an admin needs to hear during install: invite link, open doors, missing rights."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from sqlalchemy.exc import SQLAlchemyError
from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden, TelegramError

from singulr import db
from singulr.services.markers import take_owed_link

logger = logging.getLogger(__name__)

INVITE_LINK_NAME = "Singulr verified"

# Telegram's own words for the switches. Apps differ in what they call the invite right,
# and a channel has its own name for it, so all are given.
INVITE_RIGHT = (
    "Invite Users via Link (some apps call it Add Users, a channel calls it Add Subscribers)"
)
_CHANNEL_RIGHTS = (("can_invite_users", INVITE_RIGHT),)
_GROUP_RIGHTS = (
    ("can_invite_users", INVITE_RIGHT),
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


def rights_text(
    title: str,
    missing: list[str],
    status: str | None = None,
    *,
    then: str = "Then send /setup to check again.",
) -> str:
    """Which switch to turn on, and where; `status` is the bot's own in that chat."""
    effect = "Without this I cannot check new members."
    if missing == ["Ban Users"]:
        effect = "Without this I can check new members but cannot ban anyone."
    rights = " and ".join(missing)
    if status in ("member", "restricted"):
        # A plain member is not in the Administrators list, so it has to be added there.
        steps = (
            f'Open "{title}", tap its name, tap Edit, tap Administrators, tap Add Admin '
            "and pick me. Turn on what is named above and save."
        )
    else:
        steps = (
            f'Open "{title}", tap its name, tap Administrators, tap me. '
            "Turn it on and save."
        )
    return f'In "{title}" I am missing: {rights}.\n{effect}\n{steps} {then}'


async def bot_rights(bot, chat_id: int, chat_type: str) -> tuple[list[str], str | None]:
    """The rights the bot lacks in a chat and its status; empty when it cannot be read."""
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id, me.id)
    except Exception as exc:  # noqa: BLE001 — a failed check must not stop setup
        logger.info("Could not read my rights in %s: %s", chat_id, exc)
        return [], None
    return missing_rights(member, chat_type), getattr(member, "status", None)


async def _link_refused_text(
    bot, chat_id: int, title: str, chat_type: str | None, *, link_later: bool
) -> tuple[str, bool]:
    """What to tell the admin when Telegram refused the link; True if it names the rights."""
    if chat_type is None:
        try:
            chat_type = (await bot.get_chat(chat_id)).type
        except TelegramError as exc:
            logger.info("Could not read chat %s: %s", chat_id, exc)
            chat_type = ""
    missing, status = await bot_rights(bot, chat_id, chat_type)
    opening = f'I could not make the invite link for "{title}".\n'
    then = "Then send /setup and tap Get invite link."
    if missing:
        if link_later:
            then = "When that is done I will send you the invite link here."
        return opening + rights_text(title, missing, status, then=then), True
    return (
        f"{opening}"
        f'Open "{title}", tap its name, tap Administrators, tap me. '
        f"Turn on {INVITE_RIGHT} and save.\n{then}"
    ), False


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
    link_outro: str = "",
    chat_type: str | None = None,
    intro_without_rights: str = "",
) -> bool:
    """Make an invite link that needs approval, give it to the admin, warn once.

    intro and outro go into the same message as the link, or as the failure text.
    link_outro goes only into the message that carries the link.
    intro_without_rights replaces intro when rights are missing, and then the text
    promises the link for later; the caller records that it is owed.
    Returns True when that message already named the rights the bot lacks.
    """

    def _framed(text: str, opening: str = intro) -> str:
        return "\n\n".join(part for part in (opening, text, outro) if part)

    try:
        link = await bot.create_chat_invite_link(
            chat_id=chat_id, name=INVITE_LINK_NAME, creates_join_request=True
        )
    except (BadRequest, Forbidden) as exc:
        logger.warning("Could not create an invite link for %s: %s", chat_id, exc)
        text, named_rights = await _link_refused_text(
            bot, chat_id, title, chat_type, link_later=bool(intro_without_rights)
        )
        opening = intro_without_rights if named_rights and intro_without_rights else intro
        await reply(_framed(text, opening))
        return named_rights
    except TelegramError as exc:
        logger.warning("Could not create an invite link for %s: %s", chat_id, exc)
        await reply(
            _framed(
                f'Telegram did not answer, so I have no invite link for "{title}" yet.\n'
                "Send /setup and tap Get invite link to try again."
            )
        )
        return False
    text = _framed(
        f'Here is the invite link for "{title}":\n{link.invite_link}\n\n'
        "Share this link. Everyone who uses it is checked before they get in."
    )
    await reply("\n\n".join(part for part in (text, link_outro) if part))
    try:
        async with db.SessionLocal() as session:
            await take_owed_link(session, chat_id)
    except SQLAlchemyError:
        logger.warning("Could not record that %s has its invite link", chat_id)
    warning = await door_warning(bot, chat_id, title)
    if warning:
        await reply(warning)
    return False
