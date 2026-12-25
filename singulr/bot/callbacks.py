"""Shared handling for inline-button presses."""

from __future__ import annotations

import logging

from telegram import CallbackQuery
from telegram.error import TelegramError

logger = logging.getLogger(__name__)


async def answer_callback(query: CallbackQuery) -> None:
    """Acknowledge a button press without ever failing the handler.

    Telegram refuses to answer a press that is too old, for example one queued
    while the app was down; the action behind the button must still run.
    """
    try:
        await query.answer()
    except TelegramError as exc:
        logger.info("Could not answer callback query: %s", exc)
