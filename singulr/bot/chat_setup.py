"""Invite-to-setup onboarding: assign chat roles when the bot is added to a chat.

Multi-tenant: each protected channel is a tenant owned by whoever registered it.
Admin alerts groups and log channels attach to a specific protected channel, so
independent channel owners can each install the bot without interfering.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.models import ChatRole

logger = logging.getLogger(__name__)

ROLE_PENDING = "pending"
ROLE_CHANNEL = "channel"
ROLE_OPS = "ops"
ROLE_LOG = "log"

ROLE_LABELS = {
    ROLE_CHANNEL: "Protected channel",
    ROLE_OPS: "Admin alerts group",
    ROLE_LOG: "Log channel",
}

_ROLE_SETTINGS_ATTR = {
    ROLE_CHANNEL: "channel_id",
    ROLE_OPS: "admin_ops_chat_id",
    ROLE_LOG: "log_channel_id",
}

_JOINED_STATUSES = {"member", "administrator"}


def role_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    """Inline keyboard offering the three chat roles plus Skip."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🛡 Protected channel", callback_data=f"chatsetup_channel_{chat_id}")],
            [InlineKeyboardButton("🛎 Admin alerts group", callback_data=f"chatsetup_ops_{chat_id}")],
            [InlineKeyboardButton("📋 Log channel", callback_data=f"chatsetup_log_{chat_id}")],
            [InlineKeyboardButton("Skip — not one of these", callback_data=f"chatsetup_skip_{chat_id}")],
        ]
    )


def _prompt_text(title: str) -> str:
    return (
        f'👋 I\'ve just been added to "{title}".\n\n'
        "What role should this chat play?\n\n"
        "🛡 Protected channel — the channel I guard; new members must verify\n"
        "🛎 Admin alerts group — where I send review alerts and approval buttons\n"
        "📋 Log channel — audit trail of verification decisions\n\n"
        "By installing, your channel participates in shared moderation intel "
        "(bans are shared with other protected communities by default — "
        "opt out anytime via /security)."
    )


def apply_role_to_settings(role: str, chat_id: int) -> None:
    """Fill the global settings fallback when it is still unset (first tenant)."""
    attr = _ROLE_SETTINGS_ATTR.get(role)
    if attr and not getattr(get_settings(), attr):
        setattr(get_settings(), attr, chat_id)


async def load_chat_roles_into_settings() -> None:
    """At startup, fill settings gaps from DB role assignments (env vars win)."""
    settings = get_settings()
    async with SessionLocal() as session:
        rows = (
            await session.scalars(select(ChatRole).where(ChatRole.role != ROLE_PENDING))
        ).all()
    for row in rows:
        attr = _ROLE_SETTINGS_ATTR.get(row.role)
        if attr and not getattr(settings, attr):
            setattr(settings, attr, row.chat_id)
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


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """When the bot is added to a chat, prompt the adder to assign the chat a role."""
    cmu = update.my_chat_member
    if not cmu or not cmu.chat:
        return
    old_status = cmu.old_chat_member.status if cmu.old_chat_member else "left"
    new_status = cmu.new_chat_member.status if cmu.new_chat_member else "left"
    if new_status not in _JOINED_STATUSES or old_status in _JOINED_STATUSES:
        return
    chat = cmu.chat
    if chat.type == "private":
        return

    async with SessionLocal() as session:
        row = await session.get(ChatRole, chat.id)
        if row and row.role != ROLE_PENDING:
            return
        if not row:
            session.add(
                ChatRole(
                    chat_id=chat.id,
                    role=ROLE_PENDING,
                    title=chat.title or "",
                    chat_type=chat.type,
                    assigned_by=cmu.from_user.id if cmu.from_user else 0,
                )
            )
        else:
            row.title = chat.title or ""
        await session.commit()

    title = chat.title or str(chat.id)
    if cmu.from_user:
        try:
            await context.bot.send_message(
                chat_id=cmu.from_user.id,
                text=_prompt_text(title),
                reply_markup=role_keyboard(chat.id),
            )
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not DM adder %s: %s", cmu.from_user.id, exc)

    try:
        if chat.type in ("group", "supergroup"):
            await context.bot.send_message(
                chat_id=chat.id,
                text=_prompt_text(title),
                reply_markup=role_keyboard(chat.id),
            )
        else:
            await context.bot.send_message(
                chat_id=chat.id,
                text=(
                    "Almost set up! The admin who added me: open a private chat "
                    "with me and send /setup to finish configuration."
                ),
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not post setup prompt in chat %s: %s", chat.id, exc)


async def _is_chat_admin(query, chat_id: int) -> bool:
    """True when the callback sender administers the given chat."""
    user = query.from_user
    if not user:
        return False
    try:
        member = await query.get_bot().get_chat_member(chat_id, user.id)
    except Exception:  # noqa: BLE001
        return False
    return member.status in {"administrator", "creator"}


async def _is_authorized(query, row: ChatRole | None, chat_id: int) -> bool:
    """Clicker must be the user who added the bot or an admin of the chat."""
    if row and query.from_user and row.assigned_by == query.from_user.id:
        return True
    return await _is_chat_admin(query, chat_id)


async def _owned_channels(session: AsyncSession, query, user_id: int) -> list[ChatRole]:
    """Protected channels this user may attach ops/log chats to."""
    rows = (await session.scalars(select(ChatRole).where(ChatRole.role == ROLE_CHANNEL))).all()
    owned = [r for r in rows if r.assigned_by == user_id]
    if owned:
        return owned
    admined = []
    for row in rows:
        if await _is_chat_admin(query, row.chat_id):
            admined.append(row)
    return admined


def _tenant_status_text(channel: ChatRole, ops_chat: int | None, log_chat: int | None) -> str:
    """Next steps or completion message for one protected channel."""
    title = channel.title or str(channel.chat_id)
    missing = []
    if not ops_chat:
        missing.append("🛎 Admin alerts group — create a group, add me to it")
    if not log_chat:
        missing.append("📋 Log channel — create a channel, add me as admin")
    if missing:
        lines = "\n".join(f"• {item}" for item in missing)
        return f'Still needed for "{title}":\n{lines}\n\nI\'ll prompt you when I see it.'
    return (
        f'🎉 Setup complete for "{title}"!\n\n'
        "Final steps:\n"
        "1. In the channel: Settings → Invite Links → enable "
        '"Request Admin Approval" so new joiners must verify with me.\n'
        "2. Send /security here to configure the channel's security policy."
    )


async def _attach_support_chat(
    session: AsyncSession, row: ChatRole, role: str, channel_id: int
) -> None:
    """Attach an ops/log chat to a protected channel, displacing any previous holder."""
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
        await session.delete(other)
    row.role = role
    row.attached_channel_id = channel_id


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


async def on_chat_setup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle role button presses from the setup prompt."""
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()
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
        if not await _is_authorized(query, row, chat_id):
            if query.message:
                await query.message.reply_text(
                    "Only the admin who added me (or an administrator of that chat) "
                    "can assign roles."
                )
            return

        if role == "skip":
            if row:
                await session.delete(row)
                await session.commit()
            if query.message:
                await query.message.reply_text("Okay — I'll ignore that chat.")
            return

        if not row:
            row = ChatRole(
                chat_id=chat_id,
                role=ROLE_PENDING,
                assigned_by=query.from_user.id if query.from_user else 0,
            )
            session.add(row)
        title = row.title or str(chat_id)

        if role == ROLE_CHANNEL:
            row.role = ROLE_CHANNEL
            row.attached_channel_id = None
            await session.commit()
            apply_role_to_settings(ROLE_CHANNEL, chat_id)
            ops_chat = await get_ops_chat_for_channel(session, chat_id)
            log_chat = await get_log_chat_for_channel(session, chat_id)
            if query.message:
                await query.message.reply_text(
                    f'✅ "{title}" registered as your protected channel.\n\n'
                    + _tenant_status_text(row, ops_chat, log_chat)
                )
            return

        # ops/log chats must attach to one of the clicker's protected channels
        user_id = query.from_user.id if query.from_user else 0
        channels = await _owned_channels(session, query, user_id)
        if not channels:
            if query.message:
                await query.message.reply_text(
                    "Register your protected channel first — add me to the channel "
                    "you want me to guard, then assign this chat again."
                )
            return
        if len(channels) > 1:
            await session.commit()
            if query.message:
                await query.message.reply_text(
                    f'Which channel should "{title}" serve?',
                    reply_markup=_channel_pick_keyboard(role, chat_id, channels),
                )
            return

        channel = channels[0]
        await _attach_support_chat(session, row, role, channel.chat_id)
        await session.commit()
        apply_role_to_settings(role, chat_id)
        ops_chat = await get_ops_chat_for_channel(session, channel.chat_id)
        log_chat = await get_log_chat_for_channel(session, channel.chat_id)
        if query.message:
            await query.message.reply_text(
                f'✅ "{title}" set as {ROLE_LABELS[role]} for '
                f'"{channel.title or channel.chat_id}".\n\n'
                + _tenant_status_text(channel, ops_chat, log_chat)
            )


async def on_chat_attach_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle channel-pick buttons when an owner has multiple protected channels."""
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()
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
        if not row or not channel or channel.role != ROLE_CHANNEL:
            return
        authorized = (
            query.from_user and channel.assigned_by == query.from_user.id
        ) or await _is_chat_admin(query, channel_id)
        if not authorized:
            if query.message:
                await query.message.reply_text(
                    "Only an administrator of that channel can attach chats to it."
                )
            return
        await _attach_support_chat(session, row, role, channel_id)
        title = row.title or str(chat_id)
        await session.commit()
        apply_role_to_settings(role, chat_id)
        ops_chat = await get_ops_chat_for_channel(session, channel_id)
        log_chat = await get_log_chat_for_channel(session, channel_id)
        if query.message:
            await query.message.reply_text(
                f'✅ "{title}" set as {ROLE_LABELS[role]} for '
                f'"{channel.title or channel.chat_id}".\n\n'
                + _tenant_status_text(channel, ops_chat, log_chat)
            )


async def setup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """DM command: re-prompt pending chats or show per-channel setup status."""
    message = update.message
    chat = update.effective_chat
    if not message or not chat or chat.type != "private":
        return
    async with SessionLocal() as session:
        rows = (await session.scalars(select(ChatRole))).all()
    pending = [r for r in rows if r.role == ROLE_PENDING]
    for row in pending:
        await message.reply_text(
            _prompt_text(row.title or str(row.chat_id)),
            reply_markup=role_keyboard(row.chat_id),
        )
    if pending:
        return
    channels = [r for r in rows if r.role == ROLE_CHANNEL]
    if not channels:
        await message.reply_text(
            "No channels configured yet. Add me to the channel you want me to "
            "guard and I'll walk you through setup."
        )
        return
    by_attachment: dict[tuple[str, int], ChatRole] = {
        (r.role, r.attached_channel_id): r
        for r in rows
        if r.role in (ROLE_OPS, ROLE_LOG) and r.attached_channel_id
    }
    def _name(row: ChatRole | None, hint: str) -> str:
        if not row:
            return f"not set — {hint}"
        return str(row.title or row.chat_id)

    lines = ["Current setup:"]
    for channel in channels:
        ops = by_attachment.get((ROLE_OPS, channel.chat_id))
        log = by_attachment.get((ROLE_LOG, channel.chat_id))
        lines.append(f"\n🛡 {channel.title or channel.chat_id}")
        lines.append(f"  🛎 Alerts: {_name(ops, 'add me to a group')}")
        lines.append(f"  📋 Log: {_name(log, 'add me to a log channel')}")
    await message.reply_text("\n".join(lines))
