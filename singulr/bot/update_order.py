"""Handle different chats at the same time, and each chat and person in order."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable
from typing import Any, NamedTuple

from telegram import Update
from telegram.ext import BaseUpdateProcessor

from singulr.config import get_settings

# Bounds the database sessions and Bot API calls in use at once.
MAX_CHATS_AT_ONCE = 8


# Buttons whose data ends in the chat and the account or appeal they decide about.
_PERSON_TAPS = ("approve_", "permit_", "letin_", "decline_", "deny_", "ban_", "why_", "details_")
_APPEAL_TAPS = "apl_"


def _tapped_about(data: str) -> tuple | None:
    """What a button decides about, or None for a button that names no one."""
    if not data.startswith((*_PERSON_TAPS, _APPEAL_TAPS)):
        return None
    kind = "appeal" if data.startswith(_APPEAL_TAPS) else "person"
    parts = data.split("_")
    try:
        # Older cards name the account alone, in the configured chat.
        if len(parts) == 2:
            return kind, get_settings().channel_id, int(parts[1])
        return kind, int(parts[-2]), int(parts[-1])
    except ValueError:
        return None


def _order_keys(update: object) -> tuple[set[int], set[object]]:
    """What must be finished first: the update's chats, and whatever else concerns it."""
    chats: set[int] = set()
    others: set[object] = set()
    if not isinstance(update, Update):
        return chats, others
    if update.effective_chat:
        chats.add(update.effective_chat.id)
    user = update.effective_user
    # Anonymous admins and channel posters share one bot account each, across all chats.
    if user and not user.is_bot:
        others.add(user.id)
    # An upgraded group is announced under its old id and under its new one.
    message = update.effective_message
    if message:
        chats.update(
            i for i in (message.migrate_to_chat_id, message.migrate_from_chat_id) if i
        )
    if update.chat_join_request:
        request = update.chat_join_request
        others.add(("person", request.chat.id, request.from_user.id))
    elif update.chat_member:
        change = update.chat_member
        others.add(("person", change.chat.id, change.new_chat_member.user.id))
    elif update.callback_query and update.callback_query.data:
        about = _tapped_about(update.callback_query.data)
        if about:
            others.add(about)
    return chats, others


class _Turn(NamedTuple):
    done: asyncio.Future
    chats: set[int]
    # Waiting for something outside its own chats.
    held: bool


class PerChatUpdateProcessor(BaseUpdateProcessor):
    """The library hands updates over in arrival order; this keeps that order per key."""

    def __init__(self) -> None:
        # The library takes its own limit before an update's turn is known, so one chat's
        # backlog would fill it. The real limit is taken below, once the turn has come.
        super().__init__(sys.maxsize)
        self._slots = asyncio.Semaphore(MAX_CHATS_AT_ONCE)
        self._latest: dict[object, _Turn] = {}

    async def do_process_update(self, update: object, coroutine: Awaitable[Any]) -> None:
        chats, others = _order_keys(update)
        done = asyncio.get_running_loop().create_future()
        # Nothing may be awaited before this, or a later update could take the turn first.
        earlier = {self._latest[k].done for k in chats | others if k in self._latest}
        held = any(
            turn.held or not turn.chats & chats
            for turn in (self._latest[k] for k in others if k in self._latest)
        )
        # A chat's later updates must not inherit a wait on another chat, or one person
        # asking to join a flooded chat and this one would stall everyone here.
        keys = others if held else chats | others
        self._latest.update(dict.fromkeys(keys, _Turn(done, chats, held)))
        try:
            if earlier:
                await asyncio.wait(earlier)
            async with self._slots:
                await coroutine
        finally:
            done.set_result(None)
            for key in keys:
                if self._latest[key].done is done:
                    del self._latest[key]

    async def initialize(self) -> None:
        """Nothing to set up."""

    async def shutdown(self) -> None:
        """Nothing to release."""
