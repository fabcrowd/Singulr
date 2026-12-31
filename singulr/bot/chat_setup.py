"""Invite-to-setup onboarding: assign chat roles when the bot is added to a chat.

Multi-tenant: each protected channel is a tenant owned by whoever registered it.
Admin alerts groups and log channels attach to a specific protected channel, so
independent channel owners can each install the bot without interfering.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import MessageEntityType
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from singulr.bot.admin_guide import PROTECTION_EXPLAINED, admin_guide
from singulr.bot.callbacks import answer_callback
from singulr.bot.install_help import (
    INVITE_RIGHT,
    bot_rights,
    missing_rights,
    rights_text,
    send_share_link,
)
from singulr.config import Settings, get_settings
from singulr.copy.chat import chat_word
from singulr.services.action_log import Action, admin_actor, chat_filing, record_action
from singulr.services.channel_policy import format_policy_short_summary
from singulr.services.chat_migration import current_chat_id, hold_question, release_question
from singulr.services.markers import owe_link, owed_link_recipient, take_owed_link
from singulr.services.telegram_actions import (
    resolve_admin_ops_chat_id,
    resolve_log_chat_id,
    tell_in_private,
)
from singulr.db import SessionLocal
from singulr.models import ChannelSecuritySettings, ChatRole

logger = logging.getLogger(__name__)

ROLE_PENDING = "pending"
ROLE_CHANNEL = "channel"
ROLE_OPS = "ops"
ROLE_LOG = "log"

# How long a question waits when the new supergroup may be an upgraded group of the adder.
UPGRADE_QUESTION_DELAY_SECONDS = 3
UPGRADE_QUESTION_JOB = "held_back_role_question"

ROLE_LABELS = {
    ROLE_CHANNEL: "Protected channel",
    ROLE_OPS: "Alerts group",
    ROLE_LOG: "Log chat",
}

# The primary chat (channel_id) comes from configuration only: it inherits every old
# record that names no chat, so it is never guessed from the stored chats.
_ROLE_SETTINGS_ATTR = {
    ROLE_OPS: "admin_ops_chat_id",
    ROLE_LOG: "log_channel_id",
}

# Each text that describes the log chat says what is posted there.
_LOG_POSTS = (
    "a record of every decision: one line each time someone is let in, held, refused, "
    "approved, declined, banned or unbanned, an appeal is opened or answered, a join request "
    "is closed after 14 days or a name changes"
)
_LOG_OPTION = (
    "• A log chat: add me to a group or channel and tap Log chat. I post there "
    f"{_LOG_POSTS}."
)

_JOINED_STATUSES = {"member", "administrator"}
_DEPARTED_STATUSES = frozenset({"left", "kicked", "banned"})


def role_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    """Inline keyboard offering the three chat roles plus Skip."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🛡 Protect this chat", callback_data=f"chatsetup_channel_{chat_id}")],
            [InlineKeyboardButton("🛎 Alerts group", callback_data=f"chatsetup_ops_{chat_id}")],
            [InlineKeyboardButton("📋 Log chat", callback_data=f"chatsetup_log_{chat_id}")],
            [InlineKeyboardButton("Skip — not one of these", callback_data=f"chatsetup_skip_{chat_id}")],
        ]
    )


def admin_install_guide_text(*, bot_username: str | None = None) -> str:
    """Numbered install walkthrough for channel admins (DM /help and first /start).

    Central Singulr deployment: any Telegram channel admin can install by adding
    the bot — same UX as commercial Telegram bots.
    """
    bot_ref = f"@{bot_username}" if bot_username else "me"
    return "\n".join(
        [
            "Install me in your chat",
            "",
            PROTECTION_EXPLAINED,
            "",
            f"1. Add {bot_ref} as an administrator of the chat you want to protect. "
            f"Turn on {INVITE_RIGHT}. "
            "In a group also turn on Ban Users.",
            "2. I will message you here. Tap Protect this chat.",
            "3. Share the invite link I give you. Revoke direct links that skip approval.",
            "",
            "With consent, Singulr checks browser and device signals for links to prior bans. "
            "A match alone cannot prove identity.",
            "",
            "That is all you need. Anything that needs your decision comes to you here.",
            "",
            f"Already added me to a group? Mention {bot_ref} there and I will message "
            "you here.",
            "",
            "Optional, any time:",
            "• Alerts in a staff group: add me to that group and tap Alerts group.",
            _LOG_OPTION,
            "• /security changes how careful I am. It starts at Balanced.",
            "",
            "Commands: /setup, /security, /held, /help",
        ]
    )


_ALERTS_LINE = "🛎 Alerts group: I post here when something needs your decision"
_LOG_LINE = f"📋 Log chat: I post here {_LOG_POSTS}"
# An admin who already protects one chat may want this one protected as well.
_PROTECT_TOO_LINE = (
    "🛡 Protect this chat too: new members are checked before they get in\n\n"
    + PROTECTION_EXPLAINED
)


def _prompt_text(title: str) -> str:
    return (
        f'👋 I have been added to "{title}".\n\n'
        f"{PROTECTION_EXPLAINED}\n\n"
        "What is this chat for? Tap one.\n\n"
        "🛡 Protect this chat: new members are checked before they get in\n"
        f"{_ALERTS_LINE}\n"
        f"{_LOG_LINE}\n\n"
        "Bans you make are shared with other communities that use me, so they are "
        "warned about the same people. You can turn this off in /security."
    )


async def _join_setup_reply(
    session: AsyncSession,
    *,
    user_id: int,
    chat_id: int,
    title: str,
    chat_type: str,
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Context-aware setup message when the bot joins or is @mentioned in a chat."""
    row = await session.get(ChatRole, chat_id)
    if row and row.role == ROLE_CHANNEL:
        return _tenant_status_text(row, *await _support_names(session, chat_id)), None
    if row and row.role in (ROLE_OPS, ROLE_LOG):
        channel_name = str(row.attached_channel_id)
        if row.attached_channel_id:
            channel = await session.get(ChatRole, row.attached_channel_id)
            if channel:
                channel_name = channel.title or str(channel.chat_id)
        return (
            f'"{title}" is already your {ROLE_LABELS[row.role]} for "{channel_name}".',
            None,
        )

    owned_channels = [
        ch
        for ch in (await session.scalars(select(ChatRole).where(ChatRole.role == ROLE_CHANNEL))).all()
        if ch.assigned_by == user_id
    ]
    skip_row = [
        InlineKeyboardButton("Skip — not one of these", callback_data=f"chatsetup_skip_{chat_id}")
    ]
    protect_row = [
        InlineKeyboardButton(
            "🛡 Protect this chat too", callback_data=f"chatsetup_channel_{chat_id}"
        )
    ]

    if len(owned_channels) == 1:
        channel = owned_channels[0]
        channel_name = channel.title or str(channel.chat_id)
        ops = await get_ops_chat_for_channel(session, channel.chat_id)
        log = await get_log_chat_for_channel(session, channel.chat_id)
        can_be_ops = chat_type in ("group", "supergroup") and not ops
        # Log chat may be a Telegram channel or a group — both work for audit posts.
        can_be_log = chat_type in ("group", "supergroup", "channel") and not log
        if can_be_ops and can_be_log:
            return (
                f'What role should "{title}" play for "{channel_name}"?\n\n'
                f"{_ALERTS_LINE}\n"
                f"{_LOG_LINE}\n"
                f"{_PROTECT_TOO_LINE}",
                InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "🛎 Alerts group",
                                callback_data=f"chatsetup_ops_{chat_id}",
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                "📋 Log chat",
                                callback_data=f"chatsetup_log_{chat_id}",
                            )
                        ],
                        protect_row,
                        skip_row,
                    ]
                ),
            )
        if can_be_ops:
            return (
                f'Use "{title}" as the alerts group for "{channel_name}"?\n\n'
                f"{_ALERTS_LINE}\n"
                f"{_PROTECT_TOO_LINE}",
                InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "🛎 Alerts group",
                                callback_data=f"chatsetup_ops_{chat_id}",
                            )
                        ],
                        protect_row,
                        skip_row,
                    ]
                ),
            )
        if can_be_log:
            return (
                f'Use "{title}" as the log chat for "{channel_name}"?\n\n'
                f"{_LOG_LINE}\n"
                f"{_PROTECT_TOO_LINE}",
                InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "📋 Log chat",
                                callback_data=f"chatsetup_log_{chat_id}",
                            )
                        ],
                        protect_row,
                        skip_row,
                    ]
                ),
            )

    return _prompt_text(title), role_keyboard(chat_id)


def apply_role_to_settings(
    role: str, chat_id: int, attached_channel_id: int | None = None
) -> bool:
    """Fill the primary chat's global fallback when it is still unset. True when filled."""
    attr = _ROLE_SETTINGS_ATTR.get(role)
    settings = get_settings()
    # The fallback serves the primary chat, so another community's chat must not fill it.
    # A row attached to nothing predates attachments and belongs to the primary.
    if attached_channel_id and attached_channel_id != settings.channel_id:
        return False
    if not attr or getattr(settings, attr):
        return False
    setattr(settings, attr, chat_id)
    return True


def _release_fallback(role: str, chat_id: int) -> None:
    """Empty the primary chat's fallback when the chat that filled it stops doing that job."""
    attr = _ROLE_SETTINGS_ATTR.get(role)
    settings = get_settings()
    if not attr or getattr(settings, attr) != chat_id:
        return
    # A configured chat stays: the next start reads it again.
    if current_chat_id(getattr(Settings(), attr)) != chat_id:
        setattr(settings, attr, 0)


async def load_chat_roles_into_settings() -> None:
    """At startup, fill settings gaps from DB role assignments (env vars win)."""
    async with SessionLocal() as session:
        rows = (
            await session.scalars(select(ChatRole).where(ChatRole.role != ROLE_PENDING))
        ).all()
    for row in rows:
        if apply_role_to_settings(row.role, row.chat_id, row.attached_channel_id):
            logger.info("Chat role %s -> %s loaded from DB", row.role, row.chat_id)


async def get_ops_chat_for_channel(session: AsyncSession, channel_id: int) -> int | None:
    """Ops chat attached to this protected channel, if any."""
    return await session.scalar(
        select(ChatRole.chat_id).where(
            ChatRole.role == ROLE_OPS, ChatRole.attached_channel_id == channel_id
        )
    )


async def get_log_chat_for_channel(session: AsyncSession, channel_id: int) -> int | None:
    """Log chat attached to this protected channel, if any."""
    return await session.scalar(
        select(ChatRole.chat_id).where(
            ChatRole.role == ROLE_LOG, ChatRole.attached_channel_id == channel_id
        )
    )


async def get_registered_channel_ids(session: AsyncSession) -> list[int]:
    """All protected channel ids registered via onboarding."""
    return list(
        (await session.scalars(select(ChatRole.chat_id).where(ChatRole.role == ROLE_CHANNEL))).all()
    )


async def purge_install_on_bot_departure(chat_id: int) -> None:
    """Drop database rows when the bot leaves or is removed from a chat."""
    async with SessionLocal() as session:
        row = await session.get(ChatRole, chat_id)
        if not row:
            return
        if row.role == ROLE_CHANNEL:
            attached_ids = list(
                (
                    await session.scalars(
                        select(ChatRole.chat_id).where(ChatRole.attached_channel_id == chat_id)
                    )
                ).all()
            )
            await session.execute(
                delete(ChannelSecuritySettings).where(
                    ChannelSecuritySettings.channel_id == chat_id
                )
            )
            ids_to_delete = {chat_id, *attached_ids}
            await session.execute(delete(ChatRole).where(ChatRole.chat_id.in_(ids_to_delete)))
        else:
            await session.delete(row)
        await session.commit()
    logger.info("Purged Singulr install rows after bot departed chat %s", chat_id)


def _member_actor(cmu, bot) -> dict:
    """Who changed the bot's membership: a person, else the bot itself."""
    if cmu.from_user and cmu.from_user.id != bot.id:
        return admin_actor(cmu.from_user)
    return {}


def _rights_reason(member, row: ChatRole | None, chat_type: str) -> str:
    """What the bot now lacks; an alerts or log chat needs no protected-chat switches."""
    if row and row.role in (ROLE_OPS, ROLE_LOG):
        is_admin = member.status == "administrator"
        return "The bot is now an administrator" if is_admin else "The bot is not an administrator"
    # The invite right's label explains other apps' names in brackets; the log keeps the name.
    missing = [label.split(" (")[0] for label in missing_rights(member, chat_type)]
    return f"Missing: {' and '.join(missing)}" if missing else "All needed rights are present"


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """When the bot is added to a chat, prompt the adder to assign the chat a role."""
    cmu = update.my_chat_member
    if not cmu or not cmu.chat:
        return
    old_status = cmu.old_chat_member.status if cmu.old_chat_member else "left"
    new_status = cmu.new_chat_member.status if cmu.new_chat_member else "left"
    chat = cmu.chat
    if chat.type == "private":
        return

    if new_status in _DEPARTED_STATUSES and old_status not in _DEPARTED_STATUSES:
        async with SessionLocal() as session:
            row = await session.get(ChatRole, chat.id)
        await purge_install_on_bot_departure(chat.id)
        await record_action(
            Action.BOT_REMOVED,
            **chat_filing(row, chat.id, chat.title),
            **_member_actor(cmu, context.bot),
        )
        # The row is gone now, so a repeated update tells nobody.
        if row and row.role == ROLE_CHANNEL and row.assigned_by:
            tell_in_private(
                context.bot,
                row.assigned_by,
                f"I was removed from {row.title or chat.id}. People who ask to join are no "
                "longer checked. Add me back as an administrator to continue.",
            )
        return

    if new_status not in _JOINED_STATUSES:
        return
    if old_status not in _DEPARTED_STATUSES:
        async with SessionLocal() as session:
            held = await session.get(ChatRole, chat.id)
        reason = _rights_reason(cmu.new_chat_member, held, chat.type)
        # An update can change nothing that is logged, such as the bot's custom title.
        if old_status != new_status or reason != _rights_reason(cmu.old_chat_member, held, chat.type):
            await record_action(
                Action.RIGHTS_CHANGED,
                **chat_filing(held, chat.id, chat.title, reason),
                **_member_actor(cmu, context.bot),
            )
        if old_status == "member" and new_status == "administrator" and cmu.from_user:
            promoter = cmu.from_user.id
            async with SessionLocal() as session:
                pending = await session.get(ChatRole, chat.id)
            if (pending and pending.role == ROLE_PENDING and pending.assigned_by != promoter
                    and await _user_administers_chat(context.bot, chat.id, promoter)):
                async with SessionLocal() as session:
                    current = await session.get(ChatRole, chat.id)
                    if not current or current.role != ROLE_PENDING or current.assigned_by == promoter:
                        return
                    current.assigned_by = promoter
                    await session.commit()
                await _ask_role(context.bot, cmu)
                return
        await _report_rights_change(context.bot, cmu)
        return

    async with SessionLocal() as session:
        row = await session.get(ChatRole, chat.id)
        if row and row.role != ROLE_PENDING:
            return
        already_pending = row is not None
        user_id = cmu.from_user.id if cmu.from_user else 0
        if not row:
            session.add(
                ChatRole(
                    chat_id=chat.id,
                    role=ROLE_PENDING,
                    title=chat.title or "",
                    chat_type=chat.type,
                    assigned_by=user_id,
                )
            )
        else:
            row.title = chat.title or ""
            if cmu.from_user:
                row.assigned_by = user_id
        await session.flush()
        if already_pending:
            await session.commit()
            return
        upgrading = await _may_be_an_upgrade(session, chat, user_id)
        await session.commit()

    await record_action(
        Action.BOT_ADDED,
        channel_id=chat.id,
        chat_title=chat.title,
        reason="May be an earlier group under a new id" if upgrading else "",
        **_member_actor(cmu, context.bot),
    )

    if upgrading and context.job_queue:
        hold_question(chat.id)

        async def _ask_unless_moved(_context) -> None:
            release_question(chat.id)
            async with SessionLocal() as session:
                row = await session.get(ChatRole, chat.id)
            if row and row.role == ROLE_PENDING:
                await _ask_role(context.bot, cmu)

        context.job_queue.run_once(
            _ask_unless_moved, UPGRADE_QUESTION_DELAY_SECONDS, name=UPGRADE_QUESTION_JOB
        )
        return
    await _ask_role(context.bot, cmu)


async def _may_be_an_upgrade(session: AsyncSession, chat, user_id: int) -> bool:
    """True when the adder has a group of this name, which this supergroup may replace."""
    if chat.type != "supergroup" or not chat.title:
        return False
    found = await session.scalar(
        select(ChatRole.chat_id)
        .where(
            ChatRole.assigned_by == user_id,
            ChatRole.chat_type == "group",
            ChatRole.title == chat.title,
            ChatRole.chat_id != chat.id,
        )
        .limit(1)
    )
    return found is not None


async def _ask_role(bot, cmu) -> None:
    """Ask the adder what the chat is for; in the chat itself when they cannot be messaged."""
    chat = cmu.chat
    title = chat.title or str(chat.id)
    async with SessionLocal() as session:
        text, keyboard = await _join_setup_reply(
            session,
            user_id=cmu.from_user.id if cmu.from_user else 0,
            chat_id=chat.id,
            title=title,
            chat_type=chat.type,
        )

    offers_protected = keyboard is not None and any(
        button.callback_data == f"chatsetup_channel_{chat.id}"
        for buttons in keyboard.inline_keyboard
        for button in buttons
    )
    missing = missing_rights(cmu.new_chat_member, chat.type) if offers_protected else []
    if missing:
        hint = rights_text(title, missing, cmu.new_chat_member.status)
        text = f"{text}\n\nIf this is the chat to protect:\n{hint}"

    if cmu.from_user:
        try:
            kwargs: dict = {"chat_id": cmu.from_user.id, "text": text}
            if keyboard is not None:
                kwargs["reply_markup"] = keyboard
            await bot.send_message(**kwargs)
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not DM adder %s: %s", cmu.from_user.id, exc)

    try:
        if chat.type in ("group", "supergroup"):
            kwargs = {"chat_id": chat.id, "text": text}
            if keyboard is not None:
                kwargs["reply_markup"] = keyboard
            await bot.send_message(**kwargs)
        else:
            await bot.send_message(
                chat_id=chat.id,
                text=(
                    "Almost set up! The admin who added me: open a private chat "
                    "with me and send /setup to finish configuration."
                ),
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not post setup prompt in chat %s: %s", chat.id, exc)


async def _report_rights_change(bot, cmu) -> None:
    """Tell the installer when a protected chat loses a switch the bot needs."""
    chat = cmu.chat
    async with SessionLocal() as session:
        row = await session.get(ChatRole, chat.id)
    if not row or row.role != ROLE_CHANNEL or not row.assigned_by:
        return
    # The link message has already told the installer about a switch still off.
    _, told = await _send_owed_link(bot, cmu.new_chat_member, row)
    if told == row.assigned_by:
        return
    missing = missing_rights(cmu.new_chat_member, chat.type)
    if not missing or missing == missing_rights(cmu.old_chat_member, chat.type):
        return
    try:
        await bot.send_message(
            chat_id=row.assigned_by,
            text=rights_text(chat.title or str(chat.id), missing, cmu.new_chat_member.status),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not tell %s about missing rights: %s", row.assigned_by, exc)


async def send_links_owed_to(bot, user_id: int, rows: Sequence[ChatRole]) -> bool:
    """Retry the links promised to this admin; a private message fails until they tap Start.

    Returns True when one was sent, or the admin was told that theirs is still to come.
    """
    sent = False
    for row in rows:
        async with SessionLocal() as session:
            recipient = await owed_link_recipient(session, row.chat_id, row.assigned_by)
        if recipient != user_id:
            continue
        try:
            member = await bot.get_chat_member(row.chat_id, bot.id)
        except TelegramError as exc:
            logger.warning("Could not check the rights in %s: %s", row.chat_id, exc)
            continue
        missing = missing_rights(member, row.chat_type)
        if INVITE_RIGHT in missing:
            if await _user_administers_chat(bot, row.chat_id, user_id):
                text = rights_text(
                    row.title or str(row.chat_id),
                    missing,
                    member.status,
                    then="When that is done I will send you the invite link here.",
                )
                try:
                    await bot.send_message(chat_id=user_id, text=text)
                    sent = True
                except TelegramError as exc:
                    logger.warning("Could not tell %s about the owed link: %s", user_id, exc)
            continue
        answered, _ = await _send_owed_link(bot, member, row)
        sent = answered or sent
    return sent


async def _send_owed_link(bot, member, row: ChatRole) -> tuple[bool, int | None]:
    """Send the link promised at Protect this chat, once the invite right is there.

    Returns whether a message about the link went out, and who was told in it about
    a switch still off.
    """
    if member.status != "administrator" or member.can_invite_users is not True:
        return False, None
    async with SessionLocal() as session:
        recipient = await owed_link_recipient(session, row.chat_id, row.assigned_by)
    # Someone who no longer administers the chat gets nothing; /setup offers it to others.
    if recipient is None or not await _user_administers_chat(bot, row.chat_id, recipient):
        return False, None
    async with SessionLocal() as session:
        if not await take_owed_link(session, row.chat_id):
            return False, None
    title = row.title or str(row.chat_id)
    missing = missing_rights(member, row.chat_type)
    still_off = ""
    if missing:
        still_off = rights_text(
            title, missing, member.status, then="The invite link works without it."
        )

    told = None

    async def reply(text: str) -> None:
        nonlocal told
        # Making the link can reveal an upgrade; its notice then carries the link.
        if current_chat_id(row.chat_id) == row.chat_id:
            await bot.send_message(chat_id=recipient, text=text)
            if still_off and still_off in text:
                told = recipient

    try:
        named_rights = await send_share_link(
            bot,
            reply,
            row.chat_id,
            title,
            intro=f'✅ "{title}" is now protected.',
            link_outro="\n\n".join(filter(None, (still_off, admin_guide()))),
            chat_type=row.chat_type,
        )
    except Exception as exc:  # noqa: BLE001 — still owed; /setup offers it too
        logger.warning("Could not send the invite link for %s: %s", row.chat_id, exc)
        named_rights = True
    if named_rights:
        async with SessionLocal() as session:
            await owe_link(session, row.chat_id, recipient)
    return not named_rights, told


_ADMIN_STATUSES = {"administrator", "creator"}


async def _user_administers_chat(bot, chat_id: int, user_id: int) -> bool:
    """True when the user is an administrator of the given chat."""
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        if member.status in _ADMIN_STATUSES:
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        admins = await bot.get_chat_administrators(chat_id)
    except Exception:  # noqa: BLE001
        return False
    return any(a.user.id == user_id and a.status in _ADMIN_STATUSES for a in admins)


async def _bot_is_active_in_chat(bot, chat_id: int) -> bool:
    """False only when Telegram says the bot is no longer in the chat."""
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id, me.id)
    except Forbidden:
        return False
    except BadRequest as exc:
        return "chat not found" not in str(exc).lower()
    except Exception as exc:  # noqa: BLE001 — a passing error must not delete an install
        logger.info("Could not check my membership of %s: %s", chat_id, exc)
        return True
    return member.status not in _DEPARTED_STATUSES


async def reconcile_stale_installs(bot, user_id: int) -> list[str]:
    """Remove this user's rows for chats the bot no longer belongs to. Returns purged titles."""
    # Only their own: anyone may send /setup, and the titles are shown to the sender.
    async with SessionLocal() as session:
        rows = (
            await session.scalars(select(ChatRole).where(ChatRole.assigned_by == user_id))
        ).all()
    purged_titles: list[str] = []
    checked: set[int] = set()
    titles = {row.chat_id: row.title for row in rows}
    for row in rows:
        if row.chat_id in checked:
            continue
        checked.add(row.chat_id)
        if await _bot_is_active_in_chat(bot, row.chat_id):
            continue
        if row.role == ROLE_CHANNEL:
            purged_titles.append(row.title or str(row.chat_id))
        await purge_install_on_bot_departure(row.chat_id)
        filing = chat_filing(row, row.chat_id, reason="Found gone at a later check")
        if filing["channel_id"] != row.chat_id:
            # The protected chat's own row may have been purged earlier in this loop.
            filing["chat_title"] = titles.get(filing["channel_id"])
        await record_action(Action.BOT_REMOVED, **filing)
    return purged_titles


async def user_can_remove_channel_install(
    bot,
    user_id: int,
    channel: ChatRole,
) -> tuple[bool, str | None]:
    """Return whether the user may remove one protected-channel install."""
    if await _user_administers_chat(bot, channel.chat_id, user_id):
        return True, None
    title = channel.title or str(channel.chat_id)
    return (
        False,
        f"Only a current administrator of {title} can remove it. "
        f"Re-join as admin if you left that {chat_word(channel.chat_type)}.",
    )


async def setup_rows_for_user(bot, user_id: int) -> tuple[list[ChatRole], list[str]]:
    """ChatRole rows visible in this user's /setup status."""
    purged_titles = await reconcile_stale_installs(bot, user_id)
    # A membership check can be the call that reveals a group's upgrade to a supergroup.
    # The rows read before it then name a chat id that no longer exists, so read again.
    for _attempt in range(2):
        async with SessionLocal() as session:
            rows = (await session.scalars(select(ChatRole))).all()

        visible_channel_ids: set[int] = set()
        selected: list[ChatRole] = []

        for row in rows:
            if row.role == ROLE_PENDING and row.assigned_by == user_id:
                selected.append(row)
                continue
            if row.role != ROLE_CHANNEL:
                continue
            if await _user_administers_chat(bot, row.chat_id, user_id):
                selected.append(row)
                visible_channel_ids.add(row.chat_id)

        for row in rows:
            if (
                row.role in (ROLE_OPS, ROLE_LOG)
                and row.attached_channel_id in visible_channel_ids
                and row not in selected
            ):
                selected.append(row)

        async with SessionLocal() as session:
            current = {
                (row.chat_id, row.role) for row in (await session.scalars(select(ChatRole))).all()
            }
        if all((row.chat_id, row.role) in current for row in rows):
            break

    return selected, purged_titles


def message_mentions_bot(message: Message, *, bot_id: int, bot_username: str | None) -> bool:
    """True when the message text/caption @mentions this bot."""
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []
    for entity in entities:
        if entity.type == MessageEntityType.MENTION and bot_username:
            mention = text[entity.offset : entity.offset + entity.length]
            if mention.lower() == f"@{bot_username}".lower():
                return True
        if (
            entity.type == MessageEntityType.TEXT_MENTION
            and entity.user is not None
            and entity.user.id == bot_id
        ):
            return True
    if bot_username and f"@{bot_username}".lower() in text.lower():
        return True
    return False


async def _setup_dm_text_and_keyboard(
    session: AsyncSession, row: ChatRole | None, *, title: str, chat_id: int, user_id: int
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Build DM body and optional role keyboard for one chat."""
    chat_type = row.chat_type if row else "channel"
    if row is None or row.role == ROLE_PENDING:
        return await _join_setup_reply(
            session,
            user_id=user_id,
            chat_id=chat_id,
            title=title,
            chat_type=chat_type,
        )

    if row.role == ROLE_CHANNEL:
        return _tenant_status_text(row, *await _support_names(session, chat_id)), None

    if row.role in (ROLE_OPS, ROLE_LOG) and row.attached_channel_id:
        channel = await session.get(ChatRole, row.attached_channel_id)
        if channel:
            return (
                f'"{title}" is your {ROLE_LABELS[row.role]} for '
                f'"{channel.title or channel.chat_id}".\n\n'
                + _tenant_status_text(channel, *await _support_names(session, channel.chat_id)),
                None,
            )

    label = ROLE_LABELS.get(row.role, row.role)
    return f'"{title}" is already configured as {label}.', None


def _admin_setup_commands_help(*, chat_title: str, bot_username: str | None) -> str:
    """Command cheat sheet for admins — sent in DM, not in the public chat."""
    return "\n".join(
        [
            f'👋 Setup help for "{chat_title}"',
            "",
            admin_install_guide_text(bot_username=bot_username),
            "",
            "Commands (this private chat):",
            "• /setup — see how your chats are set up",
            "• /security — change how careful I am",
            "• /reset — remove your installs (confirmation required)",
            "• /help — full install guide + commands",
            "• /cancel — exit a wizard",
        ]
    )


async def initiate_setup_for_chat(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    chat_id: int,
    title: str,
    chat_type: str,
    bot_username: str | None = None,
) -> bool:
    """DM a chat admin setup steps for the chat where they @mentioned the bot."""
    async with SessionLocal() as session:
        row = await session.get(ChatRole, chat_id)
        if row is None:
            row = ChatRole(
                chat_id=chat_id,
                role=ROLE_PENDING,
                title=title,
                chat_type=chat_type,
                assigned_by=user_id,
            )
            session.add(row)
        elif row.role == ROLE_PENDING:
            row.title = title
            row.assigned_by = user_id
        await session.commit()
        await session.refresh(row)
        text, keyboard = await _setup_dm_text_and_keyboard(
            session, row, title=title, chat_id=chat_id, user_id=user_id
        )

    help_block = _admin_setup_commands_help(chat_title=title, bot_username=bot_username)
    dm_text = f"{help_block}\n\n{text}"

    try:
        await context.bot.send_message(
            chat_id=user_id,
            text=dm_text,
            reply_markup=keyboard,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not DM admin %s for setup mention: %s", user_id, exc)
        return False


async def on_setup_mention(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """When an admin @mentions the bot, DM setup help; keep the group reply short."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not message or not user or not chat or chat.type == "private":
        return
    if not (message.text or message.caption):
        return

    # Set by the group gate for someone who does not administer this chat.
    if getattr(context, "stranger_mention", False) is True:
        return

    bot = await context.bot.get_me()
    if not message_mentions_bot(message, bot_id=bot.id, bot_username=bot.username):
        return

    # An anonymous administrator writes as the chat itself, so there is nobody to message.
    if message.sender_chat and message.sender_chat.id == chat.id:
        try:
            await message.reply_text(
                "You are writing anonymously, so I cannot message you. Turn off "
                '"Remain anonymous" in your administrator settings here and mention me again.'
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not answer an anonymous admin in chat %s: %s", chat.id, exc)
        return

    if not await _user_administers_chat(context.bot, chat.id, user.id):
        return

    title = chat.title or str(chat.id)
    sent = await initiate_setup_for_chat(
        context,
        user_id=user.id,
        chat_id=chat.id,
        title=title,
        chat_type=chat.type,
        bot_username=bot.username,
    )
    try:
        if sent:
            await message.reply_text("Sent setup instructions to your DM.")
        else:
            bot_ref = f"@{bot.username}" if bot.username else "me"
            await message.reply_text(
                f"I couldn't DM you yet — open a private chat with {bot_ref}, "
                "tap Start, then send /setup."
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not post setup mention ack in chat %s: %s", chat.id, exc)


async def _is_chat_admin(query, chat_id: int) -> bool:
    """True when the callback sender administers the given chat."""
    user = query.from_user
    if not user:
        return False
    return await _user_administers_chat(query.get_bot(), chat_id, user.id)


async def _owned_channels(session: AsyncSession, query, user_id: int) -> list[ChatRole]:
    """Protected channels this user may attach ops/log chats to."""
    rows = (await session.scalars(select(ChatRole).where(ChatRole.role == ROLE_CHANNEL))).all()
    await session.commit()
    admined = []
    for row in rows:
        if await _is_chat_admin(query, row.chat_id):
            admined.append(row)
    # The ones this user installed come first, when they still administer them.
    return [r for r in admined if r.assigned_by == user_id] or admined


_PROTECTED_STAYS_TEXT = (
    "That chat is a protected {word}. To change it, send /setup to me in private "
    "and tap Remove."
)


async def _support_names(
    session: AsyncSession, channel_id: int
) -> tuple[str | None, str | None]:
    """Names of the alerts group and log chat attached to a protected chat."""
    names: list[str | None] = []
    for chat_id in (
        await get_ops_chat_for_channel(session, channel_id),
        await get_log_chat_for_channel(session, channel_id),
    ):
        row = await session.get(ChatRole, chat_id) if chat_id else None
        names.append(str(row.title or row.chat_id) if row else None)
    return names[0], names[1]


def _tenant_status_text(channel: ChatRole, ops_name: str | None, log_name: str | None) -> str:
    """Where things go for one protected chat."""
    title = channel.title or str(channel.chat_id)
    return (
        f'Alerts for "{title}" go to {ops_name or "you in private"}.\n'
        f"Log chat: {log_name or 'none'}.\n\n"
        "For your invite link, send /setup and tap Get invite link."
    )


def _level_name(security: ChannelSecuritySettings | None) -> str:
    """The level in force for a chat: the saved one, else the starting one."""
    preset = security.security_preset if security else None
    return (preset or get_settings().default_security_preset).title()


async def _reply_now_protected(
    update: Update, context: ContextTypes.DEFAULT_TYPE, channel: ChatRole
) -> bool:
    """One message after Protect this chat: the invite link and what is optional.

    Returns True when it already named the rights the bot lacks.
    """
    query = update.callback_query
    if not query or not query.message:
        return False
    title = channel.title or str(channel.chat_id)
    intro = f'✅ "{title}" is now protected.'
    # The link is for the admin, so it is never posted into a group.
    if query.message.chat.type != "private":
        missing, status = await bot_rights(context.bot, channel.chat_id, channel.chat_type)
        if missing:
            then = (
                "Open a private chat with me and tap Start, so that I can send you "
                "the invite link in private when that is done."
            )
            await query.message.reply_text(
                f'"{title}" is registered. One step is left before I can protect it.\n\n'
                + rights_text(title, missing, status, then=then)
            )
            async with SessionLocal() as session:
                await owe_link(session, channel.chat_id, query.from_user.id)
            return True
        await query.message.reply_text(
            f"{intro}\n\nOpen a private chat with me, send /setup and tap Get invite link."
        )
        return False
    async with SessionLocal() as session:
        level = _level_name(await session.get(ChannelSecuritySettings, channel.chat_id))
    outro = "\n".join(
        [
            "Anything that needs your decision comes to you here.",
            "",
            "Optional, any time:",
            "• Alerts in a staff group: add me to that group and tap Alerts group.",
            _LOG_OPTION,
            f"• /security changes how careful I am. It is now at {level}.",
        ]
    )
    named_rights = await send_share_link(
        context.bot,
        query.message.reply_text,
        channel.chat_id,
        title,
        intro=intro,
        outro=outro,
        link_outro=admin_guide(),
        chat_type=channel.chat_type,
        intro_without_rights=(
            f'"{title}" is registered. One step is left before I can protect it.'
        ),
    )
    if named_rights:
        async with SessionLocal() as session:
            await owe_link(session, channel.chat_id, query.from_user.id)
    return named_rights


def _attached_text(role: str, channel: ChatRole, title: str) -> str:
    """What changes once a chat is attached."""
    protected = channel.title or str(channel.chat_id)
    if role == ROLE_OPS:
        return f"Alerts for {protected} now go to {title}."
    return f"{title} is now the log chat for {protected}."


async def _post_refusal(
    bot, role: str, row: ChatRole, channel: ChatRole, title: str
) -> str | None:
    """Post a first line in the chat; what to tell the admin when that fails.

    Accepting a chat the bot cannot post in would promise alerts or a record that never come.
    """
    protected = channel.title or str(channel.chat_id)
    if role == ROLE_OPS:
        line = f"Alerts for {protected} will be posted here."
    else:
        line = f"For {protected} I will post here {_LOG_POSTS}."
    try:
        await bot.send_message(chat_id=row.chat_id, text=line)
    except (BadRequest, Forbidden) as exc:
        logger.warning("Cannot post in %s: %s", row.chat_id, exc)
        if row.chat_type == "channel":
            switch = "tap Administrators, tap me, turn on Post Messages and save"
        else:
            switch = "allow me to send messages (in Permissions, or make me an administrator)"
        return (
            f'I cannot post in "{title}", so nothing was changed.\n'
            f'Open "{title}", tap its name, {switch}. Then tap the button again.'
        )
    except TelegramError as exc:
        logger.warning("Could not post in %s: %s", row.chat_id, exc)
        return (
            f'Telegram did not answer, so nothing was changed for "{title}". '
            "Tap the button again."
        )
    return None


def _job_of(row: ChatRole | None) -> tuple[str, int] | None:
    """The (role, channel id) this chat serves as an alerts group or log chat."""
    if row and row.role in (ROLE_OPS, ROLE_LOG) and row.attached_channel_id:
        return row.role, row.attached_channel_id
    return None


async def _attach_support_chat(
    session: AsyncSession, row: ChatRole, role: str, channel_id: int
) -> tuple[str, int] | None:
    """Attach an ops/log chat to a protected channel, displacing any previous holder.

    A chat holds one role: returns the (role, channel id) it gives up for another role.
    """
    given_up = None
    if (row.role, row.attached_channel_id) != (role, channel_id):
        given_up = _job_of(row)
        _release_fallback(row.role, row.chat_id)
    others = (
        await session.scalars(
            select(ChatRole).where(
                ChatRole.role == role,
                ChatRole.attached_channel_id == channel_id,
                ChatRole.chat_id != row.chat_id,
            )
        )
    ).all()
    for other in others:
        _release_fallback(role, other.chat_id)
        await session.delete(other)
    row.role = role
    row.attached_channel_id = channel_id
    return given_up


async def _record_attached(role: str, channel: ChatRole, title: str, admin) -> None:
    """Log that a chat became the alerts or log chat of a protected chat."""
    await record_action(
        Action.ALERTS_CHAT_SET if role == ROLE_OPS else Action.LOG_CHAT_SET,
        channel_id=channel.chat_id,
        chat_title=channel.title,
        reason=title,
        **admin_actor(admin),
    )


async def _given_up_note(
    given_up: tuple[str, int] | None, chat_id: int, title: str, user_id: int
) -> str:
    """What a chat no longer does since it took its new role; empty when nothing stopped."""
    if not given_up:
        return ""
    role, channel_id = given_up
    resolve = resolve_admin_ops_chat_id if role == ROLE_OPS else resolve_log_chat_id
    now = await resolve(channel_id)
    # The primary chat's configured fallback can still name this chat.
    if now == chat_id:
        return ""
    async with SessionLocal() as session:
        channel = await session.get(ChatRole, channel_id)
    protected = (channel.title if channel else None) or str(channel_id)
    if role == ROLE_LOG:
        return f"\n\n{title} is no longer the log chat for {protected}."
    instead = "."
    if not now and channel and channel.assigned_by != user_id:
        instead = ": they now go to the admin who installed it, in private."
    elif not now:
        instead = ": they now come to you in private."
    return f"\n\nAlerts for {protected} no longer go to {title}{instead}"


def _channel_pick_keyboard(role: str, chat_id: int, channels: list[ChatRole]) -> InlineKeyboardMarkup:
    """Ask which protected channel an ops/log chat should serve."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    ch.title or str(ch.chat_id),
                    callback_data=f"chatattach_{role}_{chat_id}_{ch.chat_id}",
                )
            ]
            for ch in channels
        ]
    )


async def _role_access_note(bot, row: ChatRole) -> str:
    _, status = await bot_rights(bot, row.chat_id, row.chat_type)
    if status == "administrator":
        return (
            " I am an administrator there, but I could not verify your account as one. "
            "Ask a group admin to run /setup in that group. To connect two chats, "
            "use an account that administers both chats."
        )
    return " Ask a chat admin to check my permissions and run /setup in the group."


async def on_chat_setup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle role button presses from the setup prompt."""
    query = update.callback_query
    if not query or not query.data:
        return
    await answer_callback(query)
    payload = query.data.removeprefix("chatsetup_")
    role, _, chat_id_str = payload.partition("_")
    try:
        chat_id = int(chat_id_str)
    except ValueError:
        return
    if role not in (ROLE_CHANNEL, ROLE_OPS, ROLE_LOG, "skip"):
        return

    async with SessionLocal() as session:
        row = await session.get(ChatRole, chat_id)
        # No connection is held while Telegram is called.
        await session.commit()
        if not await _is_chat_admin(query, chat_id):
            if query.message:
                reason = "Only an administrator of that chat can assign roles."
                if row and query.message.chat.type == "private":
                    reason += await _role_access_note(context.bot, row)
                await query.message.reply_text(reason)
            return

        if row and row.role == ROLE_CHANNEL and role != ROLE_CHANNEL:
            if query.message:
                await query.message.reply_text(_PROTECTED_STAYS_TEXT.format(word=chat_word(row.chat_type)))
            return

        if role == "skip":
            given_up = _job_of(row)
            skipped_title = (row.title if row else None) or str(chat_id)
            if row:
                _release_fallback(row.role, chat_id)
                await session.delete(row)
                await session.commit()
            if query.message:
                note = await _given_up_note(given_up, chat_id, skipped_title, query.from_user.id)
                await query.message.reply_text("Okay — I'll ignore that chat." + note)
            return

        if not row:
            # Skip dropped the row but left the buttons; rights depend on the chat type.
            try:
                chat = await context.bot.get_chat(chat_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not read chat %s: %s", chat_id, exc)
                if query.message:
                    await query.message.reply_text(
                        "I could not read that chat just now. Tap the button again."
                    )
                return
            row = ChatRole(
                chat_id=chat_id,
                role=ROLE_PENDING,
                title=chat.title or "",
                chat_type=chat.type,
                assigned_by=query.from_user.id if query.from_user else 0,
            )
            session.add(row)
        title = row.title or str(chat_id)

        if role == ROLE_CHANNEL:
            if row.role == ROLE_CHANNEL:
                if query.message:
                    body = _tenant_status_text(row, *await _support_names(session, chat_id))
                    await session.commit()
                    await query.message.reply_text(
                        f'"{title}" is already your protected {chat_word(row.chat_type)}.\n\n{body}'
                    )
                return
            given_up = _job_of(row)
            _release_fallback(row.role, chat_id)
            row.role = ROLE_CHANNEL
            row.attached_channel_id = None
            # Whoever added the bot may not administer the chat; this person just passed the check.
            row.assigned_by = query.from_user.id
            await session.commit()
            apply_role_to_settings(ROLE_CHANNEL, chat_id)
            await record_action(
                Action.PROTECTION_ON,
                channel_id=chat_id,
                chat_title=row.title,
                **admin_actor(query.from_user),
            )
            if query.message:
                if not await _reply_now_protected(update, context, row):
                    missing, status = await bot_rights(context.bot, chat_id, row.chat_type)
                    if missing:
                        await query.message.reply_text(rights_text(title, missing, status))
                note = await _given_up_note(given_up, chat_id, title, query.from_user.id)
                if note:
                    await query.message.reply_text(note.strip())
            return

        # ops/log chats must attach to one of the clicker's protected channels
        user_id = query.from_user.id if query.from_user else 0
        # Read apart, so that a row added above is not written before it is wanted.
        async with SessionLocal() as lookup:
            channels = await _owned_channels(lookup, query, user_id)
        if not channels:
            if query.message:
                await query.message.reply_text(
                    "Register your protected chat first — add me to the group or channel "
                    "you want me to guard, then assign this chat again."
                )
            return
        if len(channels) > 1:
            await session.commit()
            if query.message:
                await query.message.reply_text(
                    f'Which protected chat should "{title}" serve?',
                    reply_markup=_channel_pick_keyboard(role, chat_id, channels),
                )
            return

        channel = channels[0]
        # Saves a row added above; no connection is held while Telegram is called.
        await session.commit()
        refusal = await _post_refusal(context.bot, role, row, channel, title)
        if refusal:
            if query.message:
                await query.message.reply_text(refusal)
            return
        changed = (row.role, row.attached_channel_id) != (role, channel.chat_id)
        given_up = await _attach_support_chat(session, row, role, channel.chat_id)
        await session.commit()
        apply_role_to_settings(role, chat_id, channel.chat_id)
        if changed:
            await _record_attached(role, channel, title, query.from_user)
        if query.message:
            note = await _given_up_note(given_up, chat_id, title, user_id)
            await query.message.reply_text(_attached_text(role, channel, title) + note)


async def on_chat_attach_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle channel-pick buttons when an owner has multiple protected channels."""
    query = update.callback_query
    if not query or not query.data:
        return
    await answer_callback(query)
    parts = query.data.removeprefix("chatattach_").split("_")
    if len(parts) != 3:
        return
    role, chat_id_str, channel_id_str = parts
    try:
        chat_id = int(chat_id_str)
        channel_id = int(channel_id_str)
    except ValueError:
        return
    if role not in (ROLE_OPS, ROLE_LOG):
        return

    async with SessionLocal() as session:
        row = await session.get(ChatRole, chat_id)
        channel = await session.get(ChatRole, channel_id)
        await session.commit()
        if not row or not channel or channel.role != ROLE_CHANNEL:
            return
        if not (
            await _is_chat_admin(query, channel_id) and await _is_chat_admin(query, chat_id)
        ):
            if query.message:
                await query.message.reply_text(
                    "Only an administrator of both chats can attach one to the other."
                )
            return
        if row.role == ROLE_CHANNEL:
            if query.message:
                await query.message.reply_text(_PROTECTED_STAYS_TEXT.format(word=chat_word(row.chat_type)))
            return
        title = row.title or str(chat_id)
        refusal = await _post_refusal(context.bot, role, row, channel, title)
        if refusal:
            if query.message:
                await query.message.reply_text(refusal)
            return
        changed = (row.role, row.attached_channel_id) != (role, channel_id)
        given_up = await _attach_support_chat(session, row, role, channel_id)
        await session.commit()
        apply_role_to_settings(role, chat_id, channel_id)
        if changed:
            await _record_attached(role, channel, title, query.from_user)
        if query.message:
            note = await _given_up_note(given_up, chat_id, title, query.from_user.id)
            await query.message.reply_text(_attached_text(role, channel, title) + note)


def _channel_display_name(channel: ChatRole, *, duplicate_titles: set[str]) -> str:
    """Label a protected channel, disambiguating duplicate titles."""
    name = channel.title or str(channel.chat_id)
    if channel.title and channel.title in duplicate_titles:
        return f"{name} (id {channel.chat_id})"
    return name


def _policy_manage_keyboard(channel_id: int) -> list[list[InlineKeyboardButton]]:
    """View policy and per-setting change buttons for one channel."""
    from singulr.bot.security_wizard import SETUP_POLICY_STEP_LABELS

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("📋 View security policy", callback_data=f"setup_pv_{channel_id}")]
    ]
    change_row: list[InlineKeyboardButton] = []
    for step, label in SETUP_POLICY_STEP_LABELS.items():
        short = label if len(label) <= 14 else f"{label[:11]}…"
        change_row.append(
            InlineKeyboardButton(short, callback_data=f"setup_ed_{step}_{channel_id}")
        )
        if len(change_row) == 2:
            rows.append(change_row)
            change_row = []
    if change_row:
        rows.append(change_row)
    return rows


async def format_setup_status(rows: list[ChatRole]) -> tuple[str, InlineKeyboardMarkup | None]:
    """Build /setup status text and action buttons."""
    channels = [r for r in rows if r.role == ROLE_CHANNEL]
    if not channels:
        return (
            "No chats configured yet.\n\n"
            + admin_install_guide_text()
            + "\n\n"
            "Telegram bots cannot list chats they are already in, so after a "
            "reset I need a nudge from the chat:\n\n"
            "1. Open the group you want to protect\n"
            "2. @mention me there (I must still be an administrator)\n"
            "3. I will message you here. Tap Protect this chat.\n\n"
            "For a channel, remove me and add me again as an administrator.",
            None,
        )

    by_attachment: dict[tuple[str, int], ChatRole] = {
        (r.role, r.attached_channel_id): r
        for r in rows
        if r.role in (ROLE_OPS, ROLE_LOG) and r.attached_channel_id
    }

    def _name(row: ChatRole | None, unset: str) -> str:
        if not row:
            return unset
        return str(row.title or row.chat_id)

    title_counts: dict[str, int] = {}
    for channel in channels:
        if channel.title:
            title_counts[channel.title] = title_counts.get(channel.title, 0) + 1
    duplicate_titles = {title for title, count in title_counts.items() if count > 1}

    security_by_channel: dict[int, ChannelSecuritySettings | None] = {}
    async with SessionLocal() as session:
        for channel in channels:
            security_by_channel[channel.chat_id] = await session.get(
                ChannelSecuritySettings, channel.chat_id
            )

    lines = ["Current setup:"]

    keyboard_rows: list[list[InlineKeyboardButton]] = []
    for channel in channels:
        ops = by_attachment.get((ROLE_OPS, channel.chat_id))
        log = by_attachment.get((ROLE_LOG, channel.chat_id))
        security = security_by_channel.get(channel.chat_id)
        label = _channel_display_name(channel, duplicate_titles=duplicate_titles)
        lines.append(f"\n🛡 {label}")
        lines.append(f"  🛎 Alerts: {_name(ops, 'to you in private')}")
        lines.append(f"  📋 Log chat: {_name(log, 'none')}")
        if security is not None and security.wizard_completed_at is not None:
            lines.append(f"  🔒 Level: {format_policy_short_summary(security)}")
        else:
            lines.append(f"  🔒 Level: {_level_name(security)}. Send /security to change it.")

        short = channel.title or str(channel.chat_id)
        if len(short) > 28:
            short = f"{short[:25]}..."
        if security is not None and security.wizard_completed_at is not None:
            keyboard_rows.extend(_policy_manage_keyboard(channel.chat_id))
        keyboard_rows.append(
            [
                InlineKeyboardButton(
                    f"🔗 Get invite link for {short}",
                    callback_data=f"setup_link_{channel.chat_id}",
                )
            ]
        )
        keyboard_rows.append(
            [
                InlineKeyboardButton(
                    f"🗑 Remove {short}",
                    callback_data=f"setup_rm_{channel.chat_id}",
                )
            ]
        )

    if duplicate_titles:
        lines.append(
            "\n⚠️ Duplicate names above are separate installs (different chat ids). "
            "Remove the one you do not use if you only meant to add it once."
        )

    return "\n".join(lines), InlineKeyboardMarkup(keyboard_rows)


def _setup_remove_confirm_keyboard(channel_id: int) -> InlineKeyboardMarkup:
    """Confirm or cancel removing one protected channel install."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "⚠️ Yes, remove this install",
                    callback_data=f"setup_rm_ok_{channel_id}",
                )
            ],
            [InlineKeyboardButton("Cancel", callback_data=f"setup_rm_no_{channel_id}")],
        ]
    )


async def _with_rights_notes(bot, rows: list[ChatRole], text: str) -> str:
    """Append which switches are still off in each protected chat."""
    for row in rows:
        if row.role in (ROLE_LOG, ROLE_OPS):
            title = row.title or str(row.chat_id)
            try:
                member = await bot.get_chat_member(row.chat_id, bot.id)
            except TelegramError:
                text += f"\n\nI could not check posting rights in {title}. Try /setup again."
                continue
            if (
                member.status in ("left", "kicked")
                or (row.chat_type == "channel" and member.status != "creator"
                    and getattr(member, "can_post_messages", None) is not True)
                or (member.status == "restricted" and not member.can_send_messages)
            ):
                text += f"\n\nI cannot post in {title}. Restore posting rights and send /setup."
            continue
        if row.role != ROLE_CHANNEL:
            continue
        missing, status = await bot_rights(bot, row.chat_id, row.chat_type)
        if missing:
            text = f"{text}\n\n{rights_text(row.title or str(row.chat_id), missing, status)}"
    return text[:4096]


async def on_setup_link_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Give a channel admin a fresh invite link from the /setup menu."""
    query = update.callback_query
    if not query or not query.data or not query.from_user:
        return
    await answer_callback(query)
    if not query.message or query.message.chat.type != "private":
        return
    try:
        channel_id = int(query.data.removeprefix("setup_link_"))
    except ValueError:
        return
    async with SessionLocal() as session:
        channel = await session.get(ChatRole, channel_id)
    if not channel or channel.role != ROLE_CHANNEL:
        await query.message.reply_text("That chat is not set up any more. Send /setup.")
        return
    if not await _user_administers_chat(context.bot, channel_id, query.from_user.id):
        await query.message.reply_text("Only an administrator of that chat can get its link.")
        return
    await send_share_link(
        context.bot,
        query.message.reply_text,
        channel_id,
        channel.title or str(channel_id),
        chat_type=channel.chat_type,
        link_outro=admin_guide(),
    )


async def _send_setup_status(message, *, user_id: int, bot) -> None:
    """Post the current /setup status with remove buttons."""
    rows, _purged = await setup_rows_for_user(bot, user_id)
    text, keyboard = await format_setup_status(rows)
    text = await _with_rights_notes(bot, rows, text)
    kwargs: dict = {"text": text}
    if keyboard is not None:
        kwargs["reply_markup"] = keyboard
    await message.reply_text(**kwargs)


async def on_setup_remove_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remove one protected-channel install after confirmation."""
    from singulr.bot.tenant_reset import clear_single_tenant

    query = update.callback_query
    if not query or not query.data or not query.from_user:
        return
    await answer_callback(query)
    if not query.message or query.message.chat.type != "private":
        return

    data = query.data
    if data.startswith("setup_rm_no_"):
        if query.message:
            await query.edit_message_text("Remove cancelled — nothing was changed.")
        return

    if data.startswith("setup_rm_ok_"):
        try:
            channel_id = int(data.removeprefix("setup_rm_ok_"))
        except ValueError:
            return
        channel, left, manual, error = await clear_single_tenant(
            context.bot, query.from_user.id, channel_id, admin=query.from_user
        )
        if error or not channel:
            await query.message.reply_text(error or "Could not remove that install.")
            return
        title = channel.title or str(channel.chat_id)
        summary = [f'✅ Removed Singulr install for "{title}".']
        if left:
            summary.append("\nI left: " + ", ".join(left))
        if manual:
            summary.append(
                "\nRemove me manually from: " + ", ".join(manual)
            )
        await query.message.reply_text("\n".join(summary))
        if query.message:
            await _send_setup_status(query.message, user_id=query.from_user.id, bot=context.bot)
        return

    if data.startswith("setup_rm_"):
        try:
            channel_id = int(data.removeprefix("setup_rm_"))
        except ValueError:
            return
        async with SessionLocal() as session:
            channel = await session.get(ChatRole, channel_id)
        if not channel or channel.role != ROLE_CHANNEL:
            await query.message.reply_text("That install was not found.")
            return
        allowed, denial = await user_can_remove_channel_install(
            context.bot, query.from_user.id, channel
        )
        if not allowed:
            await query.message.reply_text(
                denial
                or f"Only an administrator of that {chat_word(channel.chat_type)} can remove it."
            )
            return
        title = channel.title or str(channel_id)
        await query.message.reply_text(
            f'⚠️ Remove Singulr from "{title}"?\n\n'
            "This deletes its setup, unlinks admin/log chats, and tries to leave those chats. "
            "Shared ban history on the network is not erased.",
            reply_markup=_setup_remove_confirm_keyboard(channel_id),
        )


async def ask_pending_setups(message: Message, rows: Sequence[ChatRole]) -> None:
    """Ask again what each chat is for.

    The question sent on adding cannot reach someone who had not started the bot.
    """
    for row in rows:
        await message.reply_text(
            _prompt_text(row.title or str(row.chat_id)),
            reply_markup=role_keyboard(row.chat_id),
        )


async def _group_setup(message, chat, user_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Keep the group reply public and all controls scoped to a verified admin's DM."""
    if message.sender_chat:
        await message.reply_text("Send /setup as yourself so I can open your private chat.")
        return
    bot = context.bot
    if not await _user_administers_chat(bot, chat.id, user_id):
        return
    async with SessionLocal() as session:
        row = await session.get(ChatRole, chat.id)
    if not row or row.role == ROLE_PENDING:
        sent = await initiate_setup_for_chat(
            context, user_id=user_id, chat_id=chat.id, title=chat.title or str(chat.id),
            chat_type=chat.type, bot_username=bot.username,
        )
    else:
        target = chat.id if row.role == ROLE_CHANNEL else row.attached_channel_id
        if not target or (target != chat.id and not await _user_administers_chat(bot, target, user_id)):
            await message.reply_text("Only an admin of both chats can manage the linked setup.")
            return
        async with SessionLocal() as session:
            protected = await session.get(ChatRole, target)
            support = list((await session.scalars(
                select(ChatRole).where(ChatRole.attached_channel_id == target)
            )).all())
        if not protected or protected.role != ROLE_CHANNEL:
            await message.reply_text("The linked install was removed. Send /setup in our private chat.")
            return
        rows = [protected, *support]
        text, keyboard = await format_setup_status(rows)
        text = await _with_rights_notes(bot, rows, text)
        configure = InlineKeyboardButton("Configure security", callback_data=f"setup_wizard_{target}")
        buttons = InlineKeyboardMarkup([[configure], *keyboard.inline_keyboard])
        try:
            await bot.send_message(chat_id=user_id, text=text, reply_markup=buttons)
            sent = True
        except TelegramError:
            sent = False
    await message.reply_text(
        "I sent this group's setup to our private chat." if sent else
        f"Open a private chat with @{bot.username}, tap Start, then send /setup here again."
    )


async def setup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Scope group commands to the source chat. Show all managed chats in private."""
    message = update.message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user:
        return
    if chat.type != "private":
        # The group gate has already stopped everyone who does not administer this group.
        if chat.type in ("group", "supergroup"):
            await _group_setup(message, chat, user.id, context)
        return
    rows, purged_titles = await setup_rows_for_user(context.bot, user.id)
    if purged_titles:
        cleaned = "\n".join(f"• {title}" for title in purged_titles)
        await message.reply_text(
            "I cleaned up installs for chats I'm no longer in:\n"
            f"{cleaned}\n\n"
            "Re-add me to those chats as admin to set up again."
        )
    pending = [r for r in rows if r.role == ROLE_PENDING]
    for row in pending:
        if await _user_administers_chat(context.bot, row.chat_id, user.id):
            await ask_pending_setups(message, [row])
        else:
            await message.reply_text(
                f'"{row.title or row.chat_id}" is waiting for a role.'
                + await _role_access_note(context.bot, row)
            )
    # A waiting chat the sender does not administer cannot be answered by them, so it
    # must not stand in front of the chats they do administer.
    if pending and not any(r.role == ROLE_CHANNEL for r in rows):
        return
    text, keyboard = await format_setup_status(rows)
    text = await _with_rights_notes(context.bot, rows, text)
    kwargs: dict = {"text": text}
    if keyboard is not None:
        kwargs["reply_markup"] = keyboard
    await message.reply_text(**kwargs)
