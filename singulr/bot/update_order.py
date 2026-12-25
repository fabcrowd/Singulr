"""Handle different chats at the same time, and each chat and person in order."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable
from typing import Any

from telegram import Update
from telegram.ext import BaseUpdateProcessor

# Bounds the database sessions and Bot API calls in use at once.
MAX_CHATS_AT_ONCE = 8


def _order_keys(update: object) -> set[int]:
    """The chats and the person whose earlier updates must be finished first."""
    if not isinstance(update, Update):
        return set()
    keys = set()
    if update.effective_chat:
        keys.add(update.effective_chat.id)
    user = update.effective_user
    # Anonymous admins and channel posters share one bot account each, across all chats.
    if user and not user.is_bot:
        keys.add(user.id)
    # An upgraded group is announced under its old id and under its new one.
    message = update.effective_message
    if message:
        keys.update(
            i for i in (message.migrate_to_chat_id, message.migrate_from_chat_id) if i
        )
    return keys


class PerChatUpdateProcessor(BaseUpdateProcessor):
    """The library hands updates over in arrival order; this keeps that order per key."""

    def __init__(self) -> None:
        # The library takes its own limit before an update's turn is known, so one chat's
        # backlog would fill it. The real limit is taken below, once the turn has come.
        super().__init__(sys.maxsize)
        self._slots = asyncio.Semaphore(MAX_CHATS_AT_ONCE)
        self._latest: dict[int, asyncio.Future] = {}

    async def do_process_update(self, update: object, coroutine: Awaitable[Any]) -> None:
        keys = _order_keys(update)
        done = asyncio.get_running_loop().create_future()
        # Nothing may be awaited before this, or a later update could take the turn first.
        earlier = {self._latest[key] for key in keys if key in self._latest}
        self._latest.update(dict.fromkeys(keys, done))
        try:
            if earlier:
                await asyncio.wait(earlier)
            async with self._slots:
                await coroutine
        finally:
            done.set_result(None)
            for key in keys:
                if self._latest.get(key) is done:
                    del self._latest[key]

    async def initialize(self) -> None:
        """Nothing to set up."""

    async def shutdown(self) -> None:
        """Nothing to release."""
