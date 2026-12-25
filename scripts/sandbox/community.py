"""The protected chat as the admin account sees it: Telegram state, the bot's cards, buttons."""

from __future__ import annotations

import time

from telethon.tl import functions, types

from scripts.sandbox import guard, install
from scripts.sandbox.expected import Ledger, Seen
from scripts.sandbox.results import Results
from scripts.sandbox.tg import Account, buttons

BUDGET_SECONDS = 45 * 60


class OutOfTime(RuntimeError):
    """The run reached its cap."""


class Community:
    def __init__(self, admin: Account, state: dict, results: Results) -> None:
        self.admin, self.results = admin, results
        self.bot = state["bot_username"]
        self.chat_id = state["group_id"]
        self.invite = state["invite"]
        self.ledger = Ledger()
        self.seen_up_to = admin.last_id(self.bot)
        self.deadline = time.monotonic() + BUDGET_SECONDS
        self._chat = admin.run(lambda: admin.client.get_entity(self.chat_id), "find the group")

    def check_time(self) -> None:
        if time.monotonic() > self.deadline:
            raise OutOfTime("the 45 minute cap is reached")

    def _participants(self, kind=None) -> dict:
        client = self.admin.client
        found = self.admin.run(
            lambda: client.get_participants(self._chat, filter=kind), "list participants"
        )
        return {user.id: user for user in found}

    def _pending(self) -> set[int]:
        client = self.admin.client
        found = self.admin.call(
            functions.messages.GetChatInviteImportersRequest(
                peer=self.admin.run(
                    lambda: client.get_input_entity(self._chat), "find the group"
                ),
                offset_date=None, offset_user=types.InputUserEmpty(), limit=100, requested=True,
            )
        )
        return {importer.user_id for importer in found.importers}

    def state_of(self, user_id: int) -> str:
        """member, banned, pending or outside."""
        if user_id in self._participants():
            return "member"
        if user_id in self._participants(types.ChannelParticipantsKicked(q="")):
            return "banned"
        return "pending" if user_id in self._pending() else "outside"

    def user_entity(self, user_id: int):
        return self._participants()[user_id]

    def settle(self, quiet: float = 4, limit: float = 45) -> None:
        """Wait until the bot has sent the admin nothing new for a moment."""
        deadline = time.monotonic() + limit
        newest, since = self.admin.last_id(self.bot), time.monotonic()
        while time.monotonic() - since < quiet and time.monotonic() < deadline:
            time.sleep(1.5)
            now = self.admin.last_id(self.bot)
            if now != newest:
                newest, since = now, time.monotonic()
        self.seen_up_to = install.read_bot(self.admin, self.bot, self.results, self.seen_up_to)

    def cards(self, user_id: int) -> list:
        """The bot's messages to the admin about this account."""
        return [
            m for m in self.admin.messages(self.bot)
            if str(user_id) in (m.message or "")
            or any(data.endswith(f"_{user_id}") for data in buttons(m))
        ]

    def outcome(self, user_id: int) -> str:
        """The row of the Outcomes table that the Telegram state and the cards amount to."""
        state = self.state_of(user_id)
        if state == "banned":
            return "DENY"
        if state == "pending":
            return "HOLD"
        if state != "member":
            return "NONE"
        return "ADMIT+NOTE" if self.cards(user_id) else "ADMIT"

    def wait_outcome(self, user_id: int, expected: str, timeout: float = 30) -> str:
        deadline = time.monotonic() + timeout
        while True:
            found = self.outcome(user_id)
            if found == expected or time.monotonic() > deadline:
                break
            time.sleep(3)
        self.settle()
        return self.outcome(user_id)

    def press(self, data: str) -> None:
        install.press(self.admin, self.bot, data)

    def decide_hold(self, label: str, user_id: int, approve: bool, seen: Seen) -> None:
        """Press Approve or Deny & Ban on the card and check what Telegram then says."""
        action = "permit" if approve else "deny"
        want = "member" if approve else "banned"
        try:
            self.press(f"{action}_{self.chat_id}_{user_id}")
        except RuntimeError as exc:
            self.results.step(f"{label}: admin {action}", want, "no button", detail=str(exc))
            return
        deadline = time.monotonic() + 30
        while (found := self.state_of(user_id)) != want and time.monotonic() < deadline:
            time.sleep(3)
        self.settle()
        self.results.step(f"{label}: admin {action}", want, found)
        if found == "banned":
            self.ledger.ban(user_id, seen)
        elif found == "member":
            self.ledger.members[user_id] = seen

    def cards_text(self, user_id: int) -> str:
        return " | ".join(guard.mask(m.message or "")[:200] for m in self.cards(user_id))
