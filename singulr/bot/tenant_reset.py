"""Remove Singulr from all channels owned by an admin (/reset)."""

from __future__ import annotations

import logging
import time
import uuid

from sqlalchemy import delete, select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes

from singulr.bot.callbacks import answer_callback
from singulr.bot.chat_setup import ROLE_CHANNEL, _user_administers_chat, user_can_remove_channel_install
from singulr.copy.chat import chat_word
from singulr.db import SessionLocal
from singulr.models import ChannelSecuritySettings, ChatRole
from singulr.services.action_log import Action, admin_actor, record_action

logger = logging.getLogger(__name__)

# user_data key: the last /reset warning (its button, when it was sent, the chats it named).
_LISTED_KEY = "reset_listed"
# How long a warning can be confirmed: after that its list is not what the admin just read.
RESET_WARNING_MINUTES = 10
_clock = time.monotonic


def _confirm_keyboard(confirm_data: str) -> InlineKeyboardMarkup:
    """Yes / cancel buttons for tenant reset."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⚠️ Yes, remove everything", callback_data=confirm_data)],
            [InlineKeyboardButton("Cancel", callback_data="reset_cancel")],
        ]
    )


async def _owned_protected_channels(bot, user_id: int) -> list[ChatRole]:
    """Protected channels this user currently administers."""
    async with SessionLocal() as session:
        rows = (
            await session.scalars(select(ChatRole).where(ChatRole.role == ROLE_CHANNEL))
        ).all()
    owned: list[ChatRole] = []
    for row in rows:
        if await _user_administers_chat(bot, row.chat_id, user_id):
            owned.append(row)
    return owned


async def _collect_tenant_rows(user_id: int, channel_ids: list[int]) -> list[ChatRole]:
    """All chat-role rows belonging to the user's tenant bundle."""
    channel_set = set(channel_ids)
    async with SessionLocal() as session:
        rows = (await session.scalars(select(ChatRole))).all()
    selected: list[ChatRole] = []
    seen: set[int] = set()
    for row in rows:
        include = (row.role == ROLE_CHANNEL and row.chat_id in channel_set) or (
            row.attached_channel_id is not None and row.attached_channel_id in channel_set
        )
        if include and row.chat_id not in seen:
            selected.append(row)
            seen.add(row.chat_id)
    return selected


def _reset_warning_text(channels: list[ChatRole]) -> str:
    """Warning copy before clearing installs."""
    names = "\n".join(f"• {ch.title or ch.chat_id}" for ch in channels)
    return (
        "⚠️ Reset Singulr for ALL of your chats?\n\n"
        f"This will remove Singulr configuration for:\n{names}\n\n"
        "What happens:\n"
        "• I will delete your install settings and try to leave each linked chat\n"
        "• Verification will stop until you add me again and run /setup\n"
        "• Historical ban records already shared to the network are NOT erased\n\n"
        "Are you sure?"
    )


def _new_warning(user_data: dict, channels: list[ChatRole]) -> tuple[str, InlineKeyboardMarkup]:
    """A warning whose button confirms only this list."""
    confirm_data = f"reset_confirm:{uuid.uuid4().hex[:8]}"
    user_data[_LISTED_KEY] = (confirm_data, _clock(), [ch.chat_id for ch in channels])
    return _reset_warning_text(channels), _confirm_keyboard(confirm_data)


def _reset_complete_text(
    channels: list[ChatRole], *, left: list[str], manual: list[str], failed: list[ChatRole]
) -> str:
    """Summary after a confirmed reset."""
    lines = []
    if channels:
        lines.append("✅ Singulr reset complete for:")
        lines.extend(f"• {ch.title or ch.chat_id}" for ch in channels)
        lines.append("")
    if failed:
        lines.append("⚠️ I could not remove these, so they are still set up. Send /reset again:")
        lines.extend(f"• {ch.title or ch.chat_id}" for ch in failed)
        lines.append("")
    if left:
        lines.append("I left these chats automatically:")
        lines.extend(f"• {name}" for name in left)
        lines.append("")
    if manual:
        lines.append("Remove me manually from these chats (Settings → Administrators):")
        lines.extend(f"• {name}" for name in manual)
        lines.append("")
    if channels:
        lines.append("To use Singulr again, add me to a group or channel and send /setup in DM.")
    return "\n".join(lines).rstrip()


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List install steps and common DM commands for admins and members."""
    from singulr.bot.admin_guide import admin_guide
    from singulr.bot.chat_setup import admin_install_guide_text

    message = update.message
    chat = update.effective_chat
    if not message or not chat:
        return
    if chat.type != ChatType.PRIVATE:
        # The group gate has already stopped everyone who does not administer this group.
        if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            await message.reply_text("Open a private chat with me and send /help.")
        return
    bot = await context.bot.get_me()
    guide = admin_install_guide_text(bot_username=bot.username)
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("📖 Readme: what Singulr does", callback_data="readme_show")]]
    )
    await message.reply_text(f"{guide}\n\n{admin_guide()}", reply_markup=keyboard)


async def readme_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send admins the short summary of what the bot does for them."""
    from singulr.bot.admin_guide import ADMIN_README

    message = update.message
    chat = update.effective_chat
    if not message or not chat:
        return
    if chat.type != ChatType.PRIVATE:
        if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            await message.reply_text("Open a private chat with me and send /readme.")
        return
    await message.reply_text(ADMIN_README)


async def on_readme_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send the summary for the Readme button under /help."""
    from singulr.bot.admin_guide import ADMIN_README

    query = update.callback_query
    if not query:
        return
    await answer_callback(query)
    if query.message and query.message.chat.type == ChatType.PRIVATE:
        await context.bot.send_message(query.message.chat.id, ADMIN_README)


async def reset_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Start tenant reset flow with a confirmation prompt."""
    message = update.message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user or chat.type != ChatType.PRIVATE:
        if message:
            await message.reply_text("Open a private chat with me and send /reset again.")
        return

    channels = await _owned_protected_channels(context.bot, user.id)
    if not channels:
        await message.reply_text(
            "You don't have any Singulr chat installs to reset.\n\n"
            "If you only added me to a log or admin group, remove me manually from "
            "that chat's administrator list."
        )
        return

    text, keyboard = _new_warning(context.user_data, channels)
    await message.reply_text(text, reply_markup=keyboard)


async def clear_single_tenant(
    bot,
    user_id: int,
    channel_id: int,
    *,
    admin=None,
) -> tuple[ChatRole | None, list[str], list[str], str | None]:
    """Delete one tenant bundle. Returns (channel, left, manual, error)."""
    async with SessionLocal() as session:
        channel = await session.get(ChatRole, channel_id)
    if not channel or channel.role != ROLE_CHANNEL:
        return None, [], [], "That protected chat install was not found."
    allowed, denial = await user_can_remove_channel_install(bot, user_id, channel)
    if not allowed:
        return None, [], [], denial or f"Only an administrator of that {chat_word(channel.chat_type)} can remove its install."

    rows = await _collect_tenant_rows(user_id, [channel_id])
    chat_ids = {row.chat_id for row in rows}

    async with SessionLocal() as session:
        await session.execute(
            delete(ChannelSecuritySettings).where(ChannelSecuritySettings.channel_id == channel_id)
        )
        if chat_ids:
            await session.execute(delete(ChatRole).where(ChatRole.chat_id.in_(chat_ids)))
        await session.commit()
    await record_action(
        Action.SETUP_REMOVED,
        channel_id=channel_id,
        chat_title=channel.title,
        **(admin_actor(admin) if admin else {"actor_kind": "admin", "actor_id": user_id}),
    )

    left: list[str] = []
    manual: list[str] = []
    title_by_id = {row.chat_id: row.title or str(row.chat_id) for row in rows}
    for chat_id in sorted(chat_ids):
        name = title_by_id.get(chat_id, str(chat_id))
        try:
            await bot.leave_chat(chat_id)
            left.append(name)
        except Exception as exc:  # noqa: BLE001
            logger.info("leave_chat(%s) failed: %s", chat_id, exc)
            manual.append(name)
    return channel, left, manual, None


async def clear_user_tenants(
    bot,
    user_id: int,
    listed: list[int] | None = None,
    *,
    admin=None,
) -> tuple[list[ChatRole], list[str], list[str], list[ChatRole]] | None:
    """Delete tenant rows and attempt to leave linked chats.

    Returns (removed, left, manual, failed): a chat is in removed or failed, never both.
    Returns None, with nothing removed, when the user's chats are no longer the listed ones.
    """
    removed: list[ChatRole] = []
    failed: list[ChatRole] = []
    all_left: list[str] = []
    all_manual: list[str] = []
    owned = await _owned_protected_channels(bot, user_id)
    if listed is not None and owned:
        async with SessionLocal() as session:
            registered = await session.scalars(
                select(ChatRole.chat_id).where(ChatRole.role == ROLE_CHANNEL)
            )
        added = {ch.chat_id for ch in owned} - set(listed)
        if added or set(listed) - set(registered):
            return None
    for channel in owned:
        _, left, manual, error = await clear_single_tenant(
            bot, user_id, channel.chat_id, admin=admin
        )
        if error:
            logger.warning("clear_single_tenant(%s): %s", channel.chat_id, error)
            failed.append(channel)
            continue
        removed.append(channel)
        all_left.extend(left)
        all_manual.extend(manual)
    # An admin check that fails leaves a chat out of the loop above, and it must still be
    # named. Without a warning's list, the user's own installs are named.
    handled = {ch.chat_id for ch in (*removed, *failed)}
    async with SessionLocal() as session:
        rows = (
            await session.scalars(select(ChatRole).where(ChatRole.role == ROLE_CHANNEL))
        ).all()
    for row in rows:
        expected = row.assigned_by == user_id if listed is None else row.chat_id in listed
        if expected and row.chat_id not in handled:
            failed.append(row)
    return removed, all_left, all_manual, failed


async def on_reset_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle reset confirmation or cancel."""
    query = update.callback_query
    if not query or not query.data or not query.from_user:
        return
    await answer_callback(query)
    if not query.message or query.message.chat.type != ChatType.PRIVATE:
        return

    if query.data == "reset_cancel":
        await query.edit_message_text("Reset cancelled - nothing was changed.")
        return

    if not query.data.startswith("reset_confirm"):
        return

    outcome = None
    warned = context.user_data.get(_LISTED_KEY)
    if warned and warned[0] == query.data and _clock() - warned[1] <= RESET_WARNING_MINUTES * 60:
        outcome = await clear_user_tenants(
            context.bot, query.from_user.id, warned[2], admin=query.from_user
        )
    if outcome is None:
        owned = await _owned_protected_channels(context.bot, query.from_user.id)
        if not owned:
            await query.edit_message_text(
                "Nothing was removed: that warning is out of date. Send /reset again."
            )
            return
        text, keyboard = _new_warning(context.user_data, owned)
        await query.edit_message_text(
            f"Nothing was removed: that warning is out of date.\n\n{text}", reply_markup=keyboard
        )
        return

    channels, left, manual, failed = outcome
    if not channels and not failed:
        await query.edit_message_text("Nothing to reset — your installs were already cleared.")
        return

    await query.edit_message_text(
        _reset_complete_text(channels, left=left, manual=manual, failed=failed)
    )
