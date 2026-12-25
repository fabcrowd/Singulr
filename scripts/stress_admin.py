"""The admins of the load run: they act only through the bot's own buttons and Telegram."""

from __future__ import annotations

import asyncio
import time

import actions as a
from fake_telegram.client import FakeTelegramClient
from stress_client import Joiner, Net

PATIENCE = 180.0


class PatientClient(FakeTelegramClient):
    """Under load the bot works through its updates in order, so buttons answer late."""

    def wait_for(self, what, probe, timeout: float = 15):
        return super().wait_for(what, probe, max(timeout, PATIENCE))


class Admins:
    """One admin per chat, one action at a time each; many chats at once."""

    def __init__(self, communities: list[a.Community], net: Net) -> None:
        self.communities = communities
        self.net = net
        self.locks = [asyncio.Lock() for _ in communities]
        self.seconds: dict[str, list[float]] = {}
        self.failures: list[str] = []

    async def _act(self, what: str, joiner: Joiner, work, *args) -> None:
        async with self.locks[joiner.spec.chat]:
            started = time.monotonic()
            try:
                await asyncio.to_thread(work, *args)
            except AssertionError as exc:
                self.failures.append(f"{what} of {joiner.spec.kind} {joiner.user}: {exc}"[:600])
            self.seconds.setdefault(what, []).append(time.monotonic() - started)

    async def ban_button(self, joiner: Joiner) -> None:
        community = self.communities[joiner.spec.chat]
        await self._act("Ban button", joiner, a.ban_from_note, community, joiner.user)

    async def ban_in_telegram(self, joiner: Joiner) -> None:
        community = self.communities[joiner.spec.chat]

        def ban() -> None:
            community.fake.set_member(
                community.protected, joiner.user, by_user_id=community.admin, status="kicked"
            )

        await self._act("ban in Telegram", joiner, ban)

    async def operator_ban(self, joiner: Joiner, admin_key: str) -> None:
        response = await self.net.app.post(
            "/api/internal/ban", json={"telegram_user_id": joiner.user},
            headers={"x-admin-key": admin_key},
        )
        if response.status_code != 200:
            self.failures.append(f"operator ban of {joiner.user}: {response.status_code}")

    async def decide(self, joiner: Joiner, verdict: str) -> None:
        """Press Approve (permit) or Deny & Ban on the card, from /held when it has none."""
        community = self.communities[joiner.spec.chat]
        await self._act(verdict, joiner, _press_held, community, joiner.user, verdict)

    def ask_again(self, joiner: Joiner) -> bool:
        """A banned account asks again. True when Telegram itself refuses the request."""
        community = self.communities[joiner.spec.chat]
        try:
            community.fake.request_to_join(community.protected, joiner.user)
        except AssertionError as exc:
            return "control" in str(exc) and " 400 " in str(exc)
        return False


def _card_chat(community: a.Community, data: str) -> int | None:
    for chat in (community.alerts, community.admin):
        if data in a.buttons(community.fake, chat):
            return chat
    return None


def _page_ends(community: a.Community) -> int:
    ends = ("held. Decide these", "everyone who is held", "Nobody is held")
    return sum(
        any(end in m.text for end in ends) for m in community.fake.messages(community.admin)
    )


def _press_held(community: a.Community, user: int, verdict: str) -> None:
    fake = community.fake
    data = f"{'permit' if verdict == 'approve' else 'deny'}_{community.protected}_{user}"
    deadline = time.monotonic() + PATIENCE
    chat = _card_chat(community, data)
    while chat is None:
        if time.monotonic() > deadline:
            raise AssertionError(f"no card and no /held entry for {user}")
        before = _page_ends(community)
        fake.send(community.admin, "/held")
        fake.wait_for("the end of the /held page", lambda n=before: _page_ends(community) > n)
        chat = _card_chat(community, data)
        if chat is None:
            time.sleep(2)  # older held people come first; they are being decided
    fake.press(community.admin, data, chat_id=chat)
    wanted = "member" if verdict == "approve" else "kicked"
    fake.wait_for(
        f"{user} to be {wanted}",
        lambda: fake.member(community.protected, user)["status"] == wanted,
    )
