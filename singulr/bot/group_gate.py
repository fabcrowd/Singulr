"""In groups and channels only that chat's administrators get an answer from the bot."""

from __future__ import annotations

import logging
import time

from telegram import CallbackQuery, Update
from telegram.constants import ChatType, MessageEntityType
from telegram.ext import ApplicationHandlerStop, ContextTypes, TypeHandler

from singulr.bot.callbacks import answer_callback
from singulr.bot.chat_setup import message_mentions_bot
from singulr.services.chat_migration import current_chat_id, forget_moves

logger = logging.getLogger(__name__)

# One list of administrators per chat answers any number of strangers for this long.
ADMIN_LIST_CACHE_SECONDS = 60
# After a list that could not be read, how soon it is asked for again.
ADMIN_LIST_RETRY_SECONDS = 5
# Per chat: until when, and who administers it.
_admin_cache: dict[int, tuple[float, frozenset[int]]] = {}


def forget_admins(chat_id: int) -> None:
    """Drop the cached list of a chat whose id is no longer used."""
    _admin_cache.pop(chat_id, None)


def _is_command(update: Update) -> bool:
    message = update.message or update.edited_message
    return bool(
        message
        and message.entities
        and message.entities[0].type == MessageEntityType.BOT_COMMAND
        and message.entities[0].offset == 0
    )


def _follow_moved_chat(query: CallbackQuery) -> None:
    """Point a button sent before an upgrade at the chat's new id.

    Chat ids are the negative numbers in the data. Every handler reads the data after
    this one, so none has to know.
    """
    if not query.data:
        return
    data = "_".join(
        str(current_chat_id(int(part))) if part[:1] == "-" and part[1:].isdigit() else part
        for part in query.data.split("_")
    )
    if data != query.data:
        # The library freezes what Telegram sent; this is its own way to change it.
        with query._unfrozen():
            query.data = data


def build_group_gate() -> TypeHandler:
    """The handler that runs before all others and stops a stranger's command or button."""
    cache = _admin_cache
    cache.clear()
    forget_moves()

    async def admins_of(bot, chat_id: int) -> frozenset[int]:
        now = time.monotonic()
        until, admins = cache.get(chat_id, (0.0, frozenset()))
        if now < until:
            return admins
        try:
            members = await bot.get_chat_administrators(chat_id)
            admins = frozenset(member.user.id for member in members)
            cache[chat_id] = (now + ADMIN_LIST_CACHE_SECONDS, admins)
        except Exception as exc:  # noqa: BLE001 — unknown means no answer
            logger.info("Could not list the administrators of %s: %s", chat_id, exc)
            admins = frozenset()
            cache[chat_id] = (now + ADMIN_LIST_RETRY_SECONDS, admins)
        return admins

    async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query:
            _follow_moved_chat(query)
        command = _is_command(update)
        mention = bool(
            not query
            and not command
            and update.message
            and message_mentions_bot(
                update.message, bot_id=context.bot.id, bot_username=context.bot.username
            )
        )
        if not (query or command or mention):
            return
        chat, user = update.effective_chat, update.effective_user
        if not chat or chat.type == ChatType.PRIVATE:
            return
        message = update.effective_message
        # An anonymous administrator writes as the chat itself.
        if not query and message and message.sender_chat and message.sender_chat.id == chat.id:
            return
        if user and user.id in await admins_of(context.bot, chat.id):
            return
        if mention:
            # Not stopped: the message is still read like any other. Only the reply is.
            context.stranger_mention = True
            return
        if query:
            await answer_callback(query)
        raise ApplicationHandlerStop

    return TypeHandler(Update, gate)
