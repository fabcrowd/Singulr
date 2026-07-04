"""Invite-to-setup onboarding: assign chat roles when the bot is added to a chat."""

from __future__ import annotations

import logging

from sqlalchemy import select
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
        "📋 Log channel — audit trail of verification decisions"
    )


def apply_role_to_settings(role: str, chat_id: int) -> None:
    """Apply an explicit role assignment to live settings immediately."""
    attr = _ROLE_SETTINGS_ATTR.get(role)
    if attr:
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


async def _is_authorized(query, row: ChatRole | None, chat_id: int) -> bool:
    """Clicker must be the user who added the bot or an admin of the chat."""
    user = query.from_user
    if not user:
        return False
    if row and row.assigned_by == user.id:
        return True
    try:
        member = await query.get_bot().get_chat_member(chat_id, user.id)
    except Exception:  # noqa: BLE001
        return False
    return member.status in {"administrator", "creator"}


def _next_steps_text(assigned_roles: set[str]) -> str:
    """Guidance after a role assignment: remaining roles or completion steps."""
    missing = [label for role, label in ROLE_LABELS.items() if role not in assigned_roles]
    if missing:
        remaining = "\n".join(f"• {label}" for label in missing)
        return (
            f"Still needed:\n{remaining}\n\n"
            "Add me to that chat and I'll prompt you to assign its role."
        )
    return (
        "🎉 Setup complete! All three chats are configured.\n\n"
        "Final steps:\n"
        "1. In your protected channel: Settings → Invite Links → enable "
        '"Request Admin Approval" so new joiners must verify with me.\n'
        "2. Send /security here to configure your security policy "
        "(presets, ban rules, alerts)."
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

        # one chat per role: reassignment clears the previous holder
        others = (
            await session.scalars(
                select(ChatRole).where(ChatRole.role == role, ChatRole.chat_id != chat_id)
            )
        ).all()
        for other in others:
            await session.delete(other)
        if not row:
            row = ChatRole(
                chat_id=chat_id,
                role=role,
                assigned_by=query.from_user.id if query.from_user else 0,
            )
            session.add(row)
        else:
            row.role = role
        title = row.title or str(chat_id)
        await session.commit()
        assigned = {
            r.role
            for r in (
                await session.scalars(select(ChatRole).where(ChatRole.role != ROLE_PENDING))
            ).all()
        }

    apply_role_to_settings(role, chat_id)
    if query.message:
        await query.message.reply_text(
            f'✅ "{title}" set as {ROLE_LABELS[role]}.\n\n{_next_steps_text(assigned)}'
        )


async def setup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """DM command: re-prompt pending chats or show current role assignments."""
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
    assigned = {r.role: r for r in rows if r.role != ROLE_PENDING}
    lines = ["Current setup:"]
    for role, label in ROLE_LABELS.items():
        row = assigned.get(role)
        if row:
            lines.append(f"• {label}: {row.title or row.chat_id}")
        else:
            lines.append(f"• {label}: not set — add me to that chat to configure it")
    await message.reply_text("\n".join(lines))
