"""Whether the bot is really polling Telegram."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from telegram.error import Conflict, TelegramError

if TYPE_CHECKING:
    from telegram.ext import Application

logger = logging.getLogger(__name__)

# The library retries a failed poll at most 30 seconds apart, so a conflict that has not
# been reported for this long is over.
CONFLICT_CLEAR_SECONDS = 120

_last_conflict_at: float | None = None


def reset_polling_status() -> None:
    """Forget earlier polling errors."""
    global _last_conflict_at
    _last_conflict_at = None


def _in_conflict() -> bool:
    return (
        _last_conflict_at is not None
        and time.monotonic() - _last_conflict_at < CONFLICT_CLEAR_SECONDS
    )


def on_polling_error(error: TelegramError) -> None:
    """Error callback for `Updater.start_polling`; a conflict is said once while it lasts."""
    global _last_conflict_at
    if not isinstance(error, Conflict):
        logger.warning("Polling error, will retry: %s", error)
        return
    if not _in_conflict():
        logger.error(
            "Another program is polling Telegram with the same BOT_TOKEN. Stop it, or give "
            "this deployment its own token from @BotFather."
        )
    _last_conflict_at = time.monotonic()


def bot_running(app: Application | None) -> bool:
    """True when the application runs and its updater is receiving updates."""
    if app is None or not app.running or app.updater is None or not app.updater.running:
        return False
    # An invalid token ends the polling task but leaves `updater.running` true. The library
    # has no public way to ask for the task.
    task = getattr(app.updater, "_Updater__polling_task", None)
    if task is not None and task.done() is True:
        return False
    return not _in_conflict()
