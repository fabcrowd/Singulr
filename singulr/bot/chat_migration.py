"""Learn that Telegram upgraded a group, follow it to its new id and tell the installer."""

from __future__ import annotations

import logging
from typing import Any

from telegram import Update
from telegram.error import ChatMigrated
from telegram.ext import Application, ContextTypes, ExtBot

from singulr.bot.chat_setup import ROLE_CHANNEL, ROLE_LOG, ROLE_OPS
from singulr.bot.group_gate import forget_admins
from singulr.bot.install_help import send_share_link
from singulr.bot.security_wizard import WIZARD_CHANNEL_KEY, WIZARD_OPS_KEY
from singulr.config import Settings, get_settings
from singulr.services.chat_migration import MovedChat, move_chat, register_protected_chat
from singulr.services.join_velocity import move_join_velocity
from singulr.services.telegram_actions import move_alert_limits, tell_in_private

logger = logging.getLogger(__name__)

_JOBS = {ROLE_OPS: "alerts group", ROLE_LOG: "log chat"}


async def follow_migration(app: Application, old_id: int, new_id: int, title: str = "") -> None:
    """Move what is stored and remembered to the new id; tell the installer once."""
    moved = await move_chat(old_id, new_id)
    from_environment = _move_memory(app, old_id, new_id)
    if moved is None:
        admin_id = get_settings().admin_telegram_id
        if "channel_id" in from_environment and admin_id:
            await register_protected_chat(new_id, title, admin_id)
        return
    logger.info("Chat %s is now %s", old_id, new_id)
    try:
        await _tell_installer(app, moved, new_id)
    except Exception:  # noqa: BLE001 — the move is done; the call that found it goes on
        logger.exception("Could not tell the installer of %s about its new id", new_id)


def _move_memory(app: Application, old_id: int, new_id: int) -> list[str]:
    """Return the corrected settings that the environment still gives the old id."""
    settings = get_settings()
    from_environment = []
    for name in ("channel_id", "admin_ops_chat_id", "log_channel_id"):
        if getattr(settings, name) == old_id:
            setattr(settings, name, new_id)
            # A fresh read holds what the next start will see.
            if getattr(Settings(), name) == old_id:
                from_environment.append(name)
                variable = name.upper()
                logger.error(
                    "%s names group %s that Telegram upgraded to a supergroup with id %s. "
                    "Set %s=%s in the environment; until then I correct it after each restart "
                    "only when a call to the old id fails.",
                    variable,
                    old_id,
                    new_id,
                    variable,
                    new_id,
                )
    trusted = settings.trusted_channel_id_list
    if old_id in trusted:
        # Bans are stored under the new id now, so the list has to name it too.
        settings.trusted_channel_ids = ",".join(
            str(new_id if chat_id == old_id else chat_id) for chat_id in trusted
        )
        if old_id in Settings().trusted_channel_id_list:
            from_environment.append("trusted_channel_ids")
            logger.error(
                "TRUSTED_CHANNEL_IDS lists group %s that Telegram upgraded to a supergroup with "
                "id %s. Put %s in place of %s in TRUSTED_CHANNEL_IDS in the environment; until "
                "then each restart brings the old id back, and bans from that group stop counting "
                "in the other chats.",
                old_id,
                new_id,
                new_id,
                old_id,
            )
    forget_admins(old_id)
    move_alert_limits(old_id, new_id)
    move_join_velocity(old_id, new_id)
    # Per-chat state of the handlers; all of it is rebuilt from the database when needed.
    for value in app.bot_data.values():
        if isinstance(value, dict):
            value.pop(old_id, None)
    for data in app.user_data.values():
        for key in (WIZARD_CHANNEL_KEY, WIZARD_OPS_KEY):
            if data.get(key) == old_id:
                data[key] = new_id
    return from_environment


async def _tell_installer(app: Application, moved: MovedChat, new_id: int) -> None:
    if not moved.assigned_by:
        return
    if moved.role in _JOBS:
        tell_in_private(
            app.bot,
            moved.assigned_by,
            f'"{moved.title}" was upgraded by Telegram to a supergroup and is still your '
            f"{_JOBS[moved.role]}.",
        )
        return
    if moved.role != ROLE_CHANNEL:
        return

    # Queued, not awaited: this may run inside a send to the same person.
    async def reply(text: str) -> None:
        tell_in_private(app.bot, moved.assigned_by, text)

    await send_share_link(
        app.bot,
        reply,
        new_id,
        moved.title,
        intro=f'"{moved.title}" was upgraded by Telegram to a supergroup. It is still protected.',
        outro="You can ignore my earlier question about this chat." if moved.asked_again else "",
        chat_type="supergroup",
    )


async def on_chat_migrate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The service message in the old group, or the one in the new supergroup."""
    message = update.effective_message
    if not message:
        return
    if message.migrate_to_chat_id:
        old_id, new_id = message.chat.id, message.migrate_to_chat_id
    elif message.migrate_from_chat_id:
        old_id, new_id = message.migrate_from_chat_id, message.chat.id
    else:
        return
    await follow_migration(context.application, old_id, new_id, message.chat.title or "")


class MigrationBot(ExtBot):
    """A bot whose calls follow an upgraded group: a refused one is repeated once.

    Every Bot API call goes through `_do_post`, so no call site has to know.
    """

    # Set once the application exists; without it a refused call is just refused.
    # Private names, because the library freezes a bot's public attributes.
    _app: Application | None = None

    def follow_for(self, app: Application) -> None:
        self._app = app

    async def _do_post(self, endpoint: str, data: dict[str, Any], **kwargs):
        try:
            return await super()._do_post(endpoint, data, **kwargs)
        except ChatMigrated as exc:
            old_id = data.get("chat_id")
            if not isinstance(old_id, int) or self._app is None:
                raise
            try:
                await follow_migration(self._app,old_id, exc.new_chat_id)
            except Exception:  # noqa: BLE001 — the call is still worth repeating
                logger.exception("Could not move chat %s to %s", old_id, exc.new_chat_id)
            return await super()._do_post(
                endpoint, {**data, "chat_id": exc.new_chat_id}, **kwargs
            )
