"""Many joiners at once, through the app's public API and the fake Telegram's controls."""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field

import httpx

import actions as a
from stress_scenario import Spec

LINK_TIMEOUT = 240.0
TRIES = 12


@dataclass
class Joiner:
    spec: Spec
    user: int = 0
    chat_id: int = 0
    device: a.Device = field(default_factory=a.Device)
    link: str = ""
    checked: dict = field(default_factory=dict)
    prechecked: float = 0.0
    asked: float = 0.0
    link_ms: float | None = None
    decided_ms: float | None = None
    answers: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


@dataclass
class Stats:
    precheck_ms: list[float] = field(default_factory=list)
    submit_ms: list[float] = field(default_factory=list)
    finished: list[float] = field(default_factory=list)  # when each app request answered
    limited: int = 0
    server_errors: list[str] = field(default_factory=list)
    broken_connections: int = 0
    active: int = 0
    peak_active: int = 0


class Net:
    """One connection pool to the app and one to the fake, shared by every joiner."""

    def __init__(self, fake_url: str, app_url: str, invites: list[str], chats: list[int]) -> None:
        self.app_url = app_url
        self.invites = invites
        self.chats = chats
        self.stats = Stats()
        self.min_wait = 3.05  # the app's default minimum, plus a margin
        # Idle connections are dropped before the servers (uvicorn: 5 s) close them.
        self.fake = httpx.AsyncClient(
            base_url=f"{fake_url}/_control", trust_env=False, timeout=180,
            limits=httpx.Limits(
                max_connections=60, max_keepalive_connections=60, keepalive_expiry=2
            ),
        )
        self.app = httpx.AsyncClient(
            base_url=app_url, trust_env=False, timeout=180,
            limits=httpx.Limits(
                max_connections=450, max_keepalive_connections=100, keepalive_expiry=2
            ),
        )

    async def close(self) -> None:
        await self.fake.aclose()
        await self.app.aclose()

    async def control(self, verb: str, path: str, **kwargs):
        response = await self.fake.request(verb, path, **kwargs)
        response.raise_for_status()
        return response.json()

    async def create_user(self, first_name: str) -> int:
        number = random.randrange(1 << 40)
        body = {"first_name": first_name, "username": f"u{number:x}", "language_code": "en",
                "has_photo": True}
        return (await self.control("POST", "/users", json=body))["id"]

    async def ask(self, joiner: Joiner, first_name: str = "Alex") -> None:
        if not joiner.user:
            joiner.user = await self.create_user(first_name)
        joiner.chat_id = self.chats[joiner.spec.chat]
        joiner.asked = time.monotonic()
        body = {"user_id": joiner.user, "invite_link": self.invites[joiner.spec.chat]}
        if not (await self.control("POST", "/invite_links", json=body))["delivered"]:
            joiner.problems.append("join request not delivered to the bot")

    async def wait_link(self, joiner: Joiner) -> bool:
        pause = 0.1
        while time.monotonic() - joiner.asked < LINK_TIMEOUT:
            for message in await self.control("GET", f"/chats/{joiner.user}/messages"):
                for entity in message["api"].get("entities", []):
                    if entity["type"] == "text_link" and "/verify?token=" in entity["url"]:
                        joiner.link = entity["url"]
                        joiner.link_ms = (time.monotonic() - joiner.asked) * 1000
                        return True
            await asyncio.sleep(pause)
            pause = min(pause * 1.5, 1.0)
        joiner.problems.append("no verification link")
        return False

    async def post(self, joiner: Joiner, path: str, body: dict, times: list[float]):
        """One app request with polite retries after 429, 5xx or a closed door."""
        headers = {"x-forwarded-for": joiner.device.address}
        for attempt in range(TRIES):
            started = time.monotonic()
            try:
                response = await self.app.post(path, json=body, headers=headers)
            except httpx.TransportError:
                self.stats.broken_connections += 1
                await asyncio.sleep(min(1 + attempt, 5))
                continue
            now = time.monotonic()
            self.stats.finished.append(now)
            if response.status_code == 429:
                self.stats.limited += 1
                await asyncio.sleep(5 * (attempt + 1))
            elif response.status_code >= 500:
                self.stats.server_errors.append(f"{path} {response.status_code} {joiner.spec.kind}")
                await asyncio.sleep(1 + attempt)
            else:
                times.append((now - started) * 1000)
                return response
        joiner.problems.append(f"gave up on {path}")
        return None

    async def precheck(self, joiner: Joiner) -> bool:
        """The fallback id, then the real one, as the page does. False when it ends here."""
        device = joiner.device
        fallback = f"fb_{random.randrange(1 << 28):07x}"
        for visitor_id in (fallback, device.visitor_id):
            body = {"token": a.token_of(joiner.link), "visitor_id": visitor_id,
                    "device_token": device.device_token, "fingerprint_confidence": 0.6}
            response = await self.post(
                joiner, "/api/verify/precheck", body, self.stats.precheck_ms
            )
            if response is None:
                return False
            joiner.prechecked = joiner.prechecked or time.monotonic()
            if response.status_code != 200:
                joiner.answers.append(f"precheck:{response.status_code}")
                return False
            joiner.checked = response.json()
            if not joiner.checked["allowed"]:
                joiner.answers.append("block")
                self.decided(joiner)
                return False
        return True

    def payload(self, joiner: Joiner, **changes) -> dict:
        return a.submit_payload(joiner.link, joiner.device, joiner.checked, **changes)

    async def submit(self, joiner: Joiner, body: dict) -> None:
        response = await self.post(joiner, "/api/verify/submit", body, self.stats.submit_ms)
        if response is None:
            return
        if response.status_code == 200:
            joiner.answers.append(response.json()["decision"])
            self.decided(joiner)
        else:
            joiner.answers.append(f"submit:{response.status_code}")

    def decided(self, joiner: Joiner) -> None:
        joiner.decided_ms = (time.monotonic() - joiner.asked) * 1000

    async def finish(self, joiner: Joiner, *, paced: bool, **changes) -> None:
        """Submit what a prechecked joiner typed; `paced` waits out the server's minimum."""
        if paced:
            wait = joiner.prechecked + self.min_wait - time.monotonic()
            await asyncio.sleep(max(0.0, wait))
        body = self.payload(joiner, **changes)
        if joiner.spec.kind.startswith("duplicate"):
            await asyncio.gather(self.submit(joiner, body), self.submit(joiner, body))
        else:
            await self.submit(joiner, body)

    async def verify(self, joiner: Joiner, *, paced: bool, **changes) -> None:
        self.stats.active += 1
        self.stats.peak_active = max(self.stats.peak_active, self.stats.active)
        try:
            if await self.precheck(joiner):
                await self.finish(joiner, paced=paced, **changes)
        finally:
            self.stats.active -= 1
