"""Test accounts over MTProto (Telethon), on the test data center only.

Telethon runs on its own event loop in a thread, because the browser helpers are synchronous.
"""

from __future__ import annotations

import asyncio
import secrets
import threading
import time

from telethon import TelegramClient, errors
from telethon.tl import functions, types

from scripts.sandbox import guard
from scripts.sandbox.results import Results

FLOOD_LIMIT_SECONDS = 600  # a longer wait is not worth sitting out
FLOODS = (errors.FloodWaitError, errors.FloodTestPhoneWaitError)


class NoMoreAccounts(RuntimeError):
    """Telegram will not create or log in another account for now."""


class _TestClient(TelegramClient):
    async def _switch_dc(self, new_dc):
        raise guard.Refused(f"Telegram asked for data center {new_dc}; the sandbox stays on 2")


class Loop:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def run(self, coro, timeout: float = 900):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)


class Account:
    """One signed-in test account."""

    def __init__(self, label: str, client: TelegramClient, loop: Loop, results: Results) -> None:
        self.label = label
        self.client = client
        self.loop = loop
        self.results = results
        self.user_id = 0
        self._peers: dict[str, object] = {}

    def run(self, make_coro, what: str):
        """Run a request; sit out flood waits, record them, never retry in a tight loop."""
        for _ in range(4):
            try:
                return self.loop.run(make_coro())
            except FLOODS as exc:
                self.results.flood(exc.seconds, f"{self.label}: {what}")
                if exc.seconds > FLOOD_LIMIT_SECONDS:
                    raise
                time.sleep(max(exc.seconds, 1) + 1)
        raise RuntimeError(f"{what} kept hitting flood waits")

    def call(self, request):
        return self.run(lambda: self.client(request), type(request).__name__)

    def peer(self, username: str):
        if username not in self._peers:
            self._peers[username] = self.run(
                lambda: self.client.get_input_entity(username), "resolve username"
            )
        return self._peers[username]

    def send(self, username: str, text: str) -> None:
        peer = self.peer(username)
        self.run(lambda: self.client.send_message(peer, text), "send message")

    def messages(self, username: str, *, after: int = 0, limit: int = 100) -> list:
        """What that user or bot sent this account, oldest first."""
        peer = self.peer(username)
        found = self.run(
            lambda: self.client.get_messages(peer, limit=limit, min_id=after), "read messages"
        )
        return [m for m in reversed(found) if not m.out]

    def last_id(self, username: str) -> int:
        return max((m.id for m in self.messages(username, limit=5)), default=0)

    def wait_message(self, username: str, match, *, after: int = 0, timeout: float = 60):
        """The first message after `after` that `match` accepts; None when none comes."""
        deadline = time.monotonic() + timeout
        while True:
            found = next((m for m in self.messages(username, after=after) if match(m)), None)
            if found or time.monotonic() > deadline:
                return found
            time.sleep(1.5)

    def close(self) -> None:
        self.loop.run(self._disconnect())

    async def _disconnect(self) -> None:
        await self.client.disconnect()


def buttons(message) -> list[str]:
    rows = getattr(message.reply_markup, "rows", None) or []
    return [b.data.decode() for row in rows for b in row.buttons if getattr(b, "data", None)]


def links(message) -> list[str]:
    """Every link a person could tap in this message."""
    found = [e.url for e in message.entities or [] if isinstance(e, types.MessageEntityTextUrl)]
    text = message.message or ""
    return found + [word for word in text.split() if word.startswith("http")]


class Accounts:
    """The pool of test accounts; each number is logged in once and its session kept."""

    def __init__(self, loop: Loop, state: dict, results: Results, save, limit: int = 30) -> None:
        self.loop, self.state, self.results, self.save = loop, state, results, save
        self.limit = limit
        self.open: dict[str, Account] = {}
        keys = guard.read_env(guard.KEY_FILE)
        self._key = (int(keys["TG_API_ID"]), keys["TG_API_HASH"])
        self._lock = threading.RLock()

    def get(self, label: str, first_name: str) -> Account:
        with self._lock:
            if label not in self.open:
                self.open[label] = self._open(label, first_name)
            return self.open[label]

    def _client(self, label: str) -> TelegramClient:
        guard.SESSIONS.mkdir(parents=True, exist_ok=True)

        async def make():
            client = _TestClient(
                str(guard.SESSIONS / label), *self._key,
                flood_sleep_threshold=0, receive_updates=False,
            )
            client.session.set_dc(guard.TEST_DC_ID, guard.TEST_DC_IP, guard.TEST_DC_PORT)
            guard.check_session(client.session)
            await client.connect()
            guard.check_session(client.session)
            return client

        return self.loop.run(make())

    def _open(self, label: str, first_name: str) -> Account:
        client = self._client(label)
        account = Account(label, client, self.loop, self.results)
        known = self.state["accounts"].get(label)
        # A session already signed in is never signed in again (each number has a daily cap).
        me = account.run(lambda: account.client.get_me(), "get me")
        if me:
            phone = f"{me.phone}"
        else:
            if len(self.state["accounts"]) >= self.limit and not known:
                raise NoMoreAccounts(f"the limit of {self.limit} test accounts is reached")
            phone = self._sign_in(account, first_name)
            me = account.run(lambda: account.client.get_me(), "get me")
        if not known or known["user_id"] != me.id:
            self.state["accounts"][label] = {"phone": phone, "user_id": me.id}
            self.save()
        account.user_id = me.id
        return account

    def _sign_in(self, account: Account, first_name: str) -> str:
        """A new account on a random test number. A number someone else holds is left alone."""
        for _ in range(5):
            number = f"99966{guard.TEST_DC_ID}{secrets.randbelow(10_000):04d}"
            phone = guard.check_phone(number)
            guard.check_session(account.client.session)
            try:
                if self._sign_up(account, phone, first_name):
                    return phone
                account.call(functions.auth.LogOutRequest())
                self.results.note(f"{account.label}: a number already in use was logged out")
                account.client = self._client(account.label)
            except (*FLOODS, errors.PhoneNumberFloodError) as exc:
                raise NoMoreAccounts(f"Telegram limits sign-ins: {type(exc).__name__}") from exc
            except (errors.PhoneNumberInvalidError, errors.PhoneNumberBannedError,
                    errors.SessionPasswordNeededError) as exc:
                self.results.note(f"{account.label}: number refused ({type(exc).__name__})")
        raise NoMoreAccounts("five test numbers in a row could not be used")

    def _sign_up(self, account: Account, phone: str, first_name: str) -> bool:
        """True when this created the account; False when the number already had one.

        Telethon's own sign_up() raises since Telegram stopped third-party sign-up on
        production, so the raw auth.signUp request is sent, to the test data center only.
        """
        sent = account.run(
            lambda: account.client.send_code_request(phone), "send code request"
        )
        answer = account.call(
            functions.auth.SignInRequest(phone, sent.phone_code_hash, guard.TEST_CODE)
        )
        if not isinstance(answer, types.auth.AuthorizationSignUpRequired):
            return False
        account.call(
            functions.auth.SignUpRequest(phone, sent.phone_code_hash, first_name, "Sandbox")
        )
        return True

    def close(self) -> None:
        for account in self.open.values():
            account.close()
        self.open.clear()
