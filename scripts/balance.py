"""Balance simulator: how today's verify code decides for joiners and ban evaders.

A measuring instrument, not a gate. Every persona goes through the real
join-request handler and the real HTTP endpoints; only Telegram and the clock
used by the in-memory rate limiters are stand-ins. No application code changes.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import heapq
import logging
import os
import random
import re
import shutil
import statistics
import sys
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import balance_personas2 as goal2

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEFAULT_DATASET = ROOT / "cache" / "balance" / "DSL-StrongPasswordData.csv"
DEFAULT_OUT = ROOT / "cache" / "balance" / "latest.md"
CHANNEL = -1001000000001
CHANNEL_2 = -1001000000004
LOG_CHAT = -1001000000002
OPS_CHAT = -1001000000003
ADMIN_ID = 999000001
PEER_IP = "127.0.0.1"
SEED = 20261224
BURST_SECONDS = 300.0
SPREAD_SECONDS = 6 * 3600.0
POLICIES = ("none", "open", "balanced", "strict")
RUNGS = ("E0", "E1", "E2", "E3", "E4", "E5", "E6", "E7", "E8", "E9")
KEYS = ("period", "t", "i", "e", "five", "Shift.r", "o", "a", "n", "l", "Return")
PAIRS = tuple(zip(KEYS[:-1], KEYS[1:], strict=True))
REPS_PER_SESSION = 50
RENDERERS = {
    "windows": "ANGLE (Intel, Intel(R) UHD Graphics 620 Direct3D11 vs_5_0 ps_5_0, D3D11)",
    "mac": "ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)",
    "ios": "Apple GPU",
    "android": "Adreno (TM) 660",
}
# FingerprintJS open-source v4 confidence scores by platform (from memory of its source).
OSS_CONFIDENCE = {"windows": 0.6, "mac": 0.5, "ios": 0.3, "android": 0.4}


def configure_environment(db_path: Path) -> None:
    """Point the app at a scratch database and keep `.env` and ambient settings out."""
    from singulr.config import Settings, get_settings

    Settings.model_config["env_file"] = None
    names = {name.upper() for name in Settings.model_fields}
    for key in list(os.environ):
        if key.upper() in names:
            del os.environ[key]
    os.environ.update(
        DATABASE_URL=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        CHANNEL_ID=str(CHANNEL),
        LOG_CHANNEL_ID=str(LOG_CHAT),
        ADMIN_OPS_CHAT_ID=str(OPS_CHAT),
        TRUSTED_PROXY_IPS=PEER_IP,
        PUBLIC_BASE_URL="https://verify.invalid",
        # Personas submit at once: their typing time passes on a virtual clock only.
        MIN_VERIFY_ELAPSED_MS="0",
    )
    get_settings.cache_clear()


class VirtualClock:
    """Stand-in for the `time` module inside the rate limiter and velocity tracker."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def monotonic(self) -> float:
        return self.now


class Warnings(logging.Handler):
    """Collect application warnings so swallowed failures stay visible."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: Counter[str] = Counter()

    def emit(self, record: logging.LogRecord) -> None:
        self.messages[f"{record.name}: {re.sub(r'[0-9]+', 'N', record.getMessage())}"] += 1


class FakeBot:
    """Records every Telegram call the application makes."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.members: set[tuple[int, int]] = set()
        self.photos: dict[int, bool] = {}

    def _record(self, name: str, **kwargs) -> None:
        self.calls.append((name, kwargs))

    async def restrict_chat_member(self, **kwargs) -> None:
        self._record("restrict", **kwargs)

    async def get_chat(self, chat_id):
        title = "Harbor Traders Circle" if chat_id == CHANNEL else "Orchard Builders Circle"
        return SimpleNamespace(title=title, username=None, type="channel", linked_chat_id=None)

    async def get_user_profile_photos(self, user_id, limit=1):
        return SimpleNamespace(total_count=1 if self.photos.get(user_id, True) else 0)

    async def send_message(self, **kwargs) -> None:
        self._record("send_message", **kwargs)

    async def approve_chat_join_request(self, **kwargs) -> None:
        self._record("grant", **kwargs)
        self.members.add((kwargs["chat_id"], kwargs["user_id"]))

    async def decline_chat_join_request(self, **kwargs) -> None:
        self._record("decline", **kwargs)

    async def ban_chat_member(self, **kwargs) -> None:
        self._record("ban", **kwargs)
        # Bot API banChatMember: "the user will not be able to return to the chat on their own".
        self.members.discard((kwargs["chat_id"], kwargs["user_id"]))

    async def get_chat_member(self, chat_id=None, user_id=None):
        if user_id == ADMIN_ID:
            status = "administrator"
        else:
            status = "member" if (chat_id, user_id) in self.members else "left"
        return SimpleNamespace(status=status, is_member=status == "member")


@dataclass(frozen=True)
class Person:
    """One recorded typist: repetitions in session order."""

    name: str
    reps: tuple[dict, ...]

    @property
    def mean_cycle(self) -> float:
        return statistics.fmean(sum(rep["dd"]) for rep in self.reps)


def load_people(path: Path) -> list[Person]:
    """Parse the keystroke CSV (times in seconds) into per-person repetitions."""
    rows: dict[str, list[tuple[int, int, dict]]] = {}
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            rep = {
                "hold": [float(row[f"H.{b}"]) for _, b in PAIRS],
                "dd": [float(row[f"DD.{a}.{b}"]) for a, b in PAIRS],
                "ud": [float(row[f"UD.{a}.{b}"]) for a, b in PAIRS],
            }
            order = (int(row["sessionIndex"]), int(row["rep"]))
            rows.setdefault(row["subject"], []).append((*order, rep))
    return [
        Person(name, tuple(item[2] for item in sorted(items, key=lambda i: i[:2])))
        for name, items in sorted(rows.items())
    ]


def char_times(person: Person, session: int, text: str) -> list[tuple[str, float, float]]:
    """(char, down-down ms, up-down ms, hold ms) for each character of the sentence."""
    start = (session - 1) * REPS_PER_SESSION
    out = []
    for index, char in enumerate(text):
        rep = person.reps[(start + index // 10) % len(person.reps)]
        pair = index % 10
        out.append((char, rep["dd"][pair] * 1000, rep["ud"][pair] * 1000, rep["hold"][pair] * 1000))
    return out


def key_events(person: Person, session: int, text: str) -> list[dict]:
    """Events as `attachKeystrokeCapture` records them on a physical keyboard."""
    events: list[dict] = []
    ups: list[float] = []
    down = up = 0.0
    for index, (char, _, ud, hold) in enumerate(char_times(person, session, text)):
        if index:
            down = max(down + 1.0, up + ud)
        up = down + hold
        released = [value for value in ups[-4:] if value <= down]
        flight = down - max(released) if released else 0.0
        events.append(
            {"key": char, "down": round(down, 1), "up": round(up, 1), "flight": round(flight, 1)}
        )
        ups.append(up)
    return events


def with_inserted(events: list[dict], count: int) -> list[dict]:
    """The same typing with `count` more keys, spread over it, each halfway between two."""
    out = list(events)
    for number in range(count, 0, -1):
        at = number * len(events) // (count + 1)
        down = round((events[at - 1]["down"] + events[at]["down"]) / 2, 1)
        out.insert(at, {"key": "x", "down": down, "up": down + 40.0, "flight": 0.0})
    return out


def input_events(person: Person, session: int, text: str, *, per_word: bool) -> list[dict]:
    """`input` events as the page records them: one per character, or one per word."""
    events: list[dict] = []
    now = 0.0
    last: float | None = None
    for index, (char, dd, _, _) in enumerate(char_times(person, session, text)):
        if index:
            now += dd
        ends_word = index == len(text) - 1 or (char != " " and text[index + 1] == " ")
        if per_word and not ends_word:
            continue
        flight = 0.0 if last is None else now - last
        stamp = round(now, 1)
        events.append({"key": "input", "down": stamp, "up": stamp, "flight": round(flight, 1)})
        last = now
    return events


def fallback_visitor_id(attributes: str) -> str:
    """Port of `fallbackVisitorId` in verify.js."""
    value = 0
    for char in attributes:
        value = ((value << 5) - value + ord(char)) & 0xFFFFFFFF
        if value >= 0x80000000:
            value -= 0x100000000
    return f"fb_{abs(value)}"


@dataclass(frozen=True)
class Device:
    """A browser profile on a device."""

    platform: str
    machine: str
    token: str
    blocked_fpjs: bool = False

    @property
    def device_type(self) -> str:
        return "mobile" if self.platform in ("ios", "android") else "desktop"

    @property
    def fallback_id(self) -> str:
        return fallback_visitor_id(f"{self.platform}|en-US|{self.machine}|24|Etc/UTC")

    @property
    def visitor_id(self) -> str:
        if self.blocked_fpjs:
            return self.fallback_id
        return hashlib.sha256(f"fpjs|{self.machine}".encode()).hexdigest()[:32]

    def env_flags(self) -> dict:
        mobile = self.device_type == "mobile"
        return {
            "webdriver": False,
            "headless_ua": False,
            "plugins_count": 0 if mobile else 5,
            "languages_count": 1 if mobile else 2,
            "webgl_renderer": RENDERERS[self.platform],
            "outer_dims_zero": False,
        }


@dataclass(frozen=True)
class Persona:
    """One join attempt: account, device, network and typist."""

    label: str
    group: str
    user_id: int
    username: str | None
    display_name: str
    device: Device
    ip: str
    person: Person
    session: int = 2
    photo: bool = True
    channel: int = CHANNEL
    flow: str = "normal"
    confidence: float | None = None
    override_confidence: bool = False
    device_type: str | None = None
    per_word: bool = False
    empty: bool = False
    # Stray keys pressed between two keys of a physical keyboard sample.
    inserted: int = 0
    # A browser token that only the submit carries, so the refusal comes after the typing.
    submit_token: str | None = None


@dataclass
class Outcome:
    persona: Persona
    kind: str = "error:not_run"
    reason: str = ""
    factors: list[str] = field(default_factory=list)
    alerts: int = 0

    @property
    def clean_member(self) -> bool:
        return self.kind == "member" and self.alerts == 0


class Sim:
    """The running application plus its Telegram and clock stand-ins."""

    def __init__(self, db_path: Path, *, pro_confidence: bool) -> None:
        import httpx

        import singulr.api.verify as verify_api
        from singulr import models
        from singulr.bot import handlers, runtime
        from singulr.config import VERIFICATION_SENTENCE
        from singulr.db import Base, SessionLocal, engine
        from singulr.main import app
        from singulr.services import join_velocity, rate_limit

        self.verify_api = verify_api
        self.db_path = db_path
        self.pro_confidence = pro_confidence
        self.no_typing = False
        self.sentence = VERIFICATION_SENTENCE
        self.models, self.handlers = models, handlers
        self.engine, self.base, self.sessions = engine, Base, SessionLocal
        self.rate_limit, self.velocity = rate_limit, join_velocity
        self.clock = VirtualClock()
        rate_limit.time = self.clock
        join_velocity.time = self.clock
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )
        self.bot = FakeBot()
        self.app = SimpleNamespace(bot=self.bot, bot_data={})
        runtime.set_application(self.app)
        self.results: list[object] = []
        self.errors: list[str] = []
        self.last_ip_session = 0
        self._wrap_engine(verify_api)

    def _wrap_engine(self, verify_api) -> None:
        """Observe the decision engine; arguments and results pass through unchanged."""
        real_check = verify_api.check_known_bad
        real_apply = verify_api.apply_verification_decision

        async def check(*args, **kwargs):
            result = await real_check(*args, **kwargs)
            self.results.append((result.reason, list(result.risk_factors)))
            return result

        async def apply(app, **kwargs):
            if kwargs.get("decision") != "approve":
                self.results.append(
                    (kwargs.get("reason", ""), list(kwargs.get("risk_factors") or []))
                )
            return await real_apply(app, **kwargs)

        self._originals = (verify_api, real_check, real_apply)
        verify_api.check_known_bad = check
        verify_api.apply_verification_decision = apply

    async def _release_database(self) -> None:
        # Alert delivery can still be using the previous scenario's database.
        from singulr.services.outbound import sender

        await sender.drain()
        await self.engine.dispose()

    async def close(self) -> None:
        module, real_check, real_apply = self._originals
        module.check_known_bad = real_check
        module.apply_verification_decision = real_apply
        await self.client.aclose()
        await self._release_database()

    async def fresh(self, preset: str) -> None:
        await self._release_database()
        self.db_path.unlink(missing_ok=True)
        async with self.engine.begin() as conn:
            await conn.run_sync(self.base.metadata.create_all)
        self.rate_limit.reset_verify_limiter()
        self.velocity.reset_join_velocity_tracker()
        self.bot.calls.clear()
        self.bot.members.clear()
        self.errors.clear()
        self.last_ip_session = 0
        # Only the primary chat is configured by environment. The second one must
        # be installed even in the scenario where nobody has run /security.
        from singulr.bot.chat_setup import ROLE_CHANNEL

        async with self.sessions() as session:
            session.add(self.models.ChatRole(
                chat_id=CHANNEL_2, role=ROLE_CHANNEL, chat_type="channel", title="Second"
            ))
            await session.commit()
        if preset == "none":
            return
        from singulr.services.channel_policy import upsert_channel_security_settings

        async with self.sessions() as session:
            for channel in (CHANNEL, CHANNEL_2):
                await upsert_channel_security_settings(
                    session,
                    channel_id=channel,
                    preset=preset,
                    evasion_mode="high_only",
                    admin_ops_chat_id=OPS_CHAT,
                )

    async def sql(self, statement: str, **params) -> list:
        from sqlalchemy import text

        async with self.engine.begin() as conn:
            result = await conn.execute(text(statement), params)
            return list(result.fetchall()) if result.returns_rows else []

    async def stamp_ip_sessions(self) -> None:
        """Give new attempt rows microsecond times so "latest" means latest, as it would live."""
        rows = await self.sql(
            "SELECT id FROM ip_sessions WHERE id > :last ORDER BY id", last=self.last_ip_session
        )
        for (row_id,) in rows:
            now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
            await self.sql("UPDATE ip_sessions SET timestamp = :t WHERE id = :i", t=now, i=row_id)
            self.last_ip_session = row_id

    async def request_link(self, who: Persona) -> str | None:
        """Run the real join-request handler and read the token from the DM it sends."""
        first, _, last = who.display_name.partition(" ")
        user = SimpleNamespace(
            id=who.user_id,
            username=who.username,
            first_name=first,
            last_name=last or None,
            language_code="en",
        )
        self.bot.photos[who.user_id] = who.photo
        start = len(self.bot.calls)
        chat = SimpleNamespace(id=who.channel, type="channel")
        request = SimpleNamespace(chat=chat, from_user=user)
        await self.handlers.on_join_request(
            SimpleNamespace(chat_join_request=request), SimpleNamespace(application=self.app)
        )
        for name, kwargs in self.bot.calls[start:]:
            if name == "send_message" and kwargs["chat_id"] == who.user_id:
                match = re.search(r"token=([A-Za-z0-9_-]+)", kwargs["text"])
                if match:
                    return match.group(1)
        return None

    async def expire(self, token: str) -> None:
        await self.sql(
            "UPDATE tokens SET expires_at = datetime('now', '-1 minute') WHERE token = :t", t=token
        )

    async def post(self, who: Persona, path: str, body: dict) -> tuple[int, dict]:
        try:
            response = await self.client.post(path, json=body, headers={"X-Forwarded-For": who.ip})
            status, data = response.status_code, response.json()
        except Exception as exc:  # recorded as a result, never hidden
            status, data = 500, {"detail": f"{type(exc).__name__}: {exc}"}
        await self.stamp_ip_sessions()
        if status != 200:
            detail = data.get("detail")
            if isinstance(detail, dict):
                detail = detail.get("code")
            self.errors.append(
                f"{who.group} {who.label}: {path} -> {status} {detail} "
                f"(device_type={body.get('device_type', '-')}, "
                f"typed_ok={body.get('typed_text', self.sentence) == self.sentence})"
            )
            return status, {"detail": detail}
        return status, data

    def confidence(self, who: Persona) -> float | None:
        if who.override_confidence:
            return who.confidence
        if who.device.blocked_fpjs:
            return None
        return 0.99 if self.pro_confidence else OSS_CONFIDENCE[who.device.platform]

    async def open_page(self, who: Persona, token: str, outcome: Outcome) -> str | None:
        """The page's two precheck calls. Returns the challenge secret, or None if stopped."""
        device = who.device
        body = {"token": token, "visitor_id": device.fallback_id, "device_token": device.token}
        second = {
            **body,
            "visitor_id": device.visitor_id,
            "request_id": None,
            "fingerprint_confidence": self.confidence(who),
        }
        data: dict = {}
        for payload in (body, second):
            payload = goal2.add_device_profile(payload, self.verify_api.PrecheckBody, device)
            status, data = await self.post(who, "/api/verify/precheck", payload)
            if status != 200:
                outcome.kind = f"error:{status}/{data['detail']}"
                return None
            if not data["allowed"]:
                outcome.kind = "blocked"
                return None
        return data["challenge_secret"]

    def capture(self, who: Persona) -> tuple[list[dict], str, str]:
        device_type = who.device_type or who.device.device_type
        if who.empty:
            return [], "input_timing", device_type
        if device_type == "desktop":
            events = key_events(who.person, who.session, self.sentence)
            return with_inserted(events, who.inserted), "key_events", device_type
        events = input_events(who.person, who.session, self.sentence, per_word=who.per_word)
        return events, "input_timing", device_type

    async def submit(
        self, who: Persona, token: str, secret: str, outcome: Outcome, *, typed: str | None = None
    ) -> None:
        from singulr.services.verify_session import compute_challenge_proof

        events, method, device_type = self.capture(who)
        typed = self.sentence if typed is None else typed
        duration = events[-1]["down"] + 500 if events else 0
        visitor = who.device.visitor_id
        body = {
            "token": token,
            "visitor_id": visitor,
            "request_id": None,
            "fingerprint_confidence": self.confidence(who),
            "device_token": who.submit_token or who.device.token,
            "device_type": device_type,
            "capture_method": method,
            "typed_text": typed,
            "keystrokes": events,
            "wpm": round(len(typed.split()) / duration * 60000) if duration else None,
            "error_count": 0,
            "privacy_accepted": True,
            "env_flags": None if who.empty else who.device.env_flags(),
            "challenge_proof": compute_challenge_proof(secret, token=token, visitor_id=visitor),
        }
        if self.no_typing:
            for field in ("typed_text", "keystrokes", "capture_method", "error_count", "wpm"):
                body.pop(field)
        body = goal2.add_device_profile(body, self.verify_api.SubmitBody, who.device)
        status, data = await self.post(who, "/api/verify/submit", body)
        if status != 200:
            # Empty telemetry is expected to be refused; any other failure is an error.
            prefix = "refused" if who.empty and 400 <= status < 500 else "error"
            outcome.kind = f"{prefix}:{status}/{data['detail']}"
            return
        # A FLAG answers "approve" too; the admin note is counted in `alerts`.
        outcome.kind = {
            "approve": "member",
            "pending": "pending-held",
            "block": "blocked",
        }[data["decision"]]

    def finish(self, who: Persona, outcome: Outcome, start: int) -> None:
        """Count admin alerts and check the outcome against the recorded grant calls."""
        calls = self.bot.calls[start:]
        granted = any(n == "grant" and k["user_id"] == who.user_id for n, k in calls)
        if (outcome.kind == "member") != granted:
            outcome.kind = f"error:grant_mismatch({outcome.kind}, granted={granted})"
        mine = re.compile(rf"\b{who.user_id}\b")
        outcome.alerts += sum(
            1
            for name, kwargs in calls
            if name == "send_message"
            and kwargs["chat_id"] in (LOG_CHAT, OPS_CHAT)
            and mine.search(kwargs["text"])
            and "VERIFIED" not in kwargs["text"]
            and not kwargs["text"].startswith("APPROVED")
        )

    async def attempt(self, who: Persona, outcome: Outcome):
        """One persona's whole visit; yields the virtual seconds between steps."""
        start = len(self.bot.calls)
        token = await self.request_link(who)
        if token is None:
            declined = any(
                name == "decline" and kwargs["user_id"] == who.user_id
                for name, kwargs in self.bot.calls[start:]
            )
            if declined:
                outcome.kind = "blocked"
                outcome.reason = "Banned account asked again: declined without a link"
            else:
                outcome.kind = "error:no_link(token_rate_limit)"
                outcome.reason = "You have requested too many verification links today"
            self.finish(who, outcome, start)
            return
        if who.flow == "expired":
            await self.expire(token)
            yield 8.0
            body = {"token": token, "visitor_id": who.device.fallback_id}
            status, data = await self.post(
                who,
                "/api/verify/precheck",
                goal2.add_device_profile(body, self.verify_api.PrecheckBody, who.device),
            )
            if status == 200:
                outcome.kind = "error:expired_link_accepted"
                return
            yield 10.0
            token = await self.request_link(who)
        yield 10.0
        seen = len(self.results)
        secret = await self.open_page(who, token, outcome)
        if secret is not None:
            events = self.capture(who)[0]
            yield (events[-1]["down"] / 1000 if events else 5.0) + 3.0
            seen = len(self.results)
            if not self.no_typing and who.flow == "typo":
                typo = self.sentence.replace("account", "acount")
                await self.submit(who, token, secret, outcome, typed=typo)
                yield 6.0
            await self.submit(who, token, secret, outcome)
        if len(self.results) > seen:
            outcome.reason, outcome.factors = self.results[-1]
        elif outcome.kind.startswith("error"):
            outcome.reason = outcome.kind
        self.finish(who, outcome, start)

    async def run_one(self, who: Persona) -> Outcome:
        outcome = Outcome(who)
        async for delay in self.attempt(who, outcome):
            self.clock.now += delay
        return outcome

    async def run_burst(self, people: list[Persona], window: float) -> list[Outcome]:
        """Interleave all joiners on the virtual clock across the arrival window."""
        begin = self.clock.now
        outcomes = [Outcome(who) for who in people]
        queue = []
        for index, (who, outcome) in enumerate(zip(people, outcomes, strict=True)):
            due = begin + index * window / len(people)
            heapq.heappush(queue, (due, index, self.attempt(who, outcome)))
        while queue:
            due, index, steps = heapq.heappop(queue)
            self.clock.now = max(self.clock.now, due)
            try:
                delay = await steps.__anext__()
            except StopAsyncIteration:
                continue
            heapq.heappush(queue, (self.clock.now + delay, index, steps))
        return outcomes

    async def press(self, data: str, user_data: dict) -> None:
        """Press an admin inline button through the real callback handler."""

        async def answer() -> None:
            return None

        async def reply_text(text: str, **kwargs) -> None:
            return None

        query = SimpleNamespace(
            data=data,
            # A Telegram user always has these; the log chat line names the admin by them.
            from_user=SimpleNamespace(
                id=ADMIN_ID, first_name="Admin", last_name=None, username=None
            ),
            answer=answer,
            get_bot=lambda: self.bot,
            message=SimpleNamespace(reply_text=reply_text),
        )
        await self.handlers.on_callback(
            SimpleNamespace(callback_query=query),
            SimpleNamespace(application=self.app, user_data=user_data),
        )

    async def ban(self, who: Persona, *, admitted: bool) -> None:
        if not admitted:
            await self.press(f"deny_{who.channel}_{who.user_id}", {})
            return
        # Press what the bot's own keyboards offer, so a change of button data is followed.
        from singulr.bot.ban_flow import category_keyboard, severity_keyboard
        from singulr.domain.ban_taxonomy import BanCategory, BanSeverity

        def offered(markup, label: str) -> str:
            buttons = [b for row in markup.inline_keyboard for b in row]
            return next(b.callback_data for b in buttons if b.text == label)

        category, severity = BanCategory.SCAM_FRAUD, BanSeverity.HIGH
        user_data: dict = {}
        for data in (
            f"ban_{who.channel}_{who.user_id}",
            offered(
                category_keyboard(who.channel, who.user_id),
                category.value.replace("_", " ").title(),
            ),
            offered(
                severity_keyboard(category, who.channel, who.user_id), severity.value.title()
            ),
        ):
            await self.press(data, user_data)

    async def backdate(self, user_ids: list[int], days: int) -> None:
        ids = ",".join(str(int(uid)) for uid in user_ids)
        for table, column in (
            ("bans", "banned_at"),
            ("profiles", "created_at"),
            ("ip_sessions", "timestamp"),
            ("typing_patterns", "created_at"),
            ("tokens", "created_at"),
            ("tokens", "expires_at"),
        ):
            await self.sql(
                f"UPDATE {table} SET {column} = datetime({column}, '-{int(days)} days') "
                f"WHERE telegram_user_id IN ({ids})"
            )

    async def ban_evidence(self, who: Persona) -> dict[str, bool]:
        """What the database holds that could recognise this banned person again."""
        from singulr.services.hashing import hash_device_token, hash_fingerprint, hash_ip

        rows = await self.sql(
            "SELECT device_token_hash, fingerprint_hash, ip_hash FROM bans "
            "WHERE status = 'active'"
        )
        by_id = await self.sql(
            "SELECT 1 FROM bans WHERE telegram_user_id = :u AND status = 'active'", u=who.user_id
        )
        profile = await self.sql(
            "SELECT 1 FROM profiles WHERE telegram_user_id = :u AND keystroke_profile != '{}'", u=who.user_id
        )
        return {
            "ban row for user id": bool(by_id),
            "device token hash": any(r[0] == hash_device_token(who.device.token) for r in rows),
            "fingerprint hash": any(r[1] == hash_fingerprint(who.device.visitor_id) for r in rows),
            "IP hash": any(r[2] == hash_ip(who.ip) for r in rows),
            "typing profile": bool(profile) and bool(by_id),
        }

    async def snapshot(self, target: Path) -> tuple[set, int]:
        await self._release_database()
        shutil.copyfile(self.db_path, target)
        return set(self.bot.members), self.last_ip_session

    async def restore(self, source: Path, state: tuple[set, int]) -> None:
        await self._release_database()
        shutil.copyfile(source, self.db_path)
        self.bot.members = set(state[0])
        self.last_ip_session = state[1]


class Cast:
    """Builds every persona from a seeded generator."""

    def __init__(self, people: list[Person]) -> None:
        self.rng = random.Random(SEED)
        by_speed = sorted(people, key=lambda p: p.mean_cycle)
        self.extremes = by_speed[:2] + by_speed[-2:]
        others = [p for p in people if p not in self.extremes]
        self.rng.shuffle(others)
        self.banned_pool = others[:20]
        self.legit_pool = others[20:]
        self.legit_used = 0
        self.next_user = 5_000_000
        self.next_ip = 0

    def token(self) -> str:
        return str(uuid.UUID(int=self.rng.getrandbits(128), version=4))

    def ip(self) -> str:
        self.next_ip += 1
        return f"198.{18 + self.next_ip // 250}.{self.next_ip % 250}.7"

    def device(self, platform: str, machine: str | None = None) -> Device:
        machine = machine or f"{platform}-{self.token()[:8]}"
        return Device(platform, machine, self.token())

    def typist(self) -> tuple[Person, int]:
        """Next legitimate typist; reuse the pool with a later session when it runs out."""
        lap, index = divmod(self.legit_used, len(self.legit_pool))
        self.legit_used += 1
        return self.legit_pool[index], 2 + lap

    def persona(
        self, group: str, label: str, device: Device, *, person: Person | None = None, **extra
    ) -> Persona:
        self.next_user += 1
        if person is None:
            person, session = self.typist()
            extra.setdefault("session", session)
        extra.setdefault("username", f"member_{self.next_user}")
        extra.setdefault("display_name", f"Sam {label}")
        extra.setdefault("ip", self.ip())
        return Persona(
            label=label,
            group=group,
            user_id=self.next_user,
            device=device,
            person=person,
            **extra,
        )


@dataclass
class Plan:
    """Everyone in one scenario."""

    banned: list[Persona]
    ages: dict[int, int]
    standing: list[Persona]
    sleepers: list[Persona]
    legit: list[Persona]
    often: Persona | None
    evaders: list[Persona]
    rungs: list[tuple[str, Persona]]


def build_plan(people: list[Person]) -> Plan:
    cast = Cast(people)
    classes = [("ios", "phone-A"), ("ios", "phone-B"), ("android", "phone-C"), ("android", "phone-D")]
    desktops = ["windows", "mac", "windows", "windows", "windows", "windows", "windows", "mac"]
    banned = []
    for index, platform in enumerate(desktops):
        banned.append(
            cast.persona(
                "seed", f"Bdesk{index}", cast.device(platform),
                person=cast.banned_pool[index], session=1,
            )
        )
    for index in range(12):
        platform, machine = classes[index % 4]
        banned.append(
            cast.persona(
                "seed", f"Bphone{index}", cast.device(platform, machine),
                person=cast.banned_pool[8 + index], session=1,
            )
        )
    desk, phone = banned[:8], banned[8:]
    evaders = [desk[0], phone[0], desk[1], phone[2]]
    l13_targets = [desk[2], phone[1], desk[3], phone[3]]
    one_day = [desk[0], phone[0], desk[2], phone[1]]
    ten_day = [desk[1], phone[2], desk[3], phone[3]]
    rest = [p for p in banned if p not in one_day + ten_day]
    ages = {p.user_id: 1 for p in one_day + rest[::2]}
    ages.update({p.user_id: 10 for p in ten_day + rest[1::2]})

    standing_classes = [("ios", "phone-M1"), ("android", "phone-M2"), ("android", "phone-M3")]
    standing = [
        cast.persona("standing", f"Member{i}", cast.device(*item))
        for i, item in enumerate(standing_classes)
    ]
    sleepers = [
        cast.persona(
            "sleeper", f"Sleeper{i}", cast.device(who.device.platform),
            person=who.person, session=3, ip=cast.ip(),
        )
        for i, who in enumerate(evaders)
    ]

    legit: list[Persona] = []

    def add(group: str, label: str, device: Device, **extra) -> Persona:
        who = cast.persona(group, label, device, **extra)
        legit.append(who)
        return who

    for i in range(10):
        add("L1", f"L1n{i}", cast.device("mac" if i % 5 == 4 else "windows"))
    for home in range(2):
        shared = cast.ip()
        add("L2", f"L2d{home}", cast.device("windows"), ip=shared)
        add("L2", f"L2p{home}", cast.device("ios" if home else "android"), ip=shared)
    carrier = cast.ip()
    for i in range(15):
        model = i % 10
        platform = "ios" if model % 2 == 0 else "android"
        add("L3", f"L3n{i}", cast.device(platform, f"phone-N{model}"), ip=carrier)
    for i in range(6):
        add("L4", f"L4n{i}", cast.device(*standing_classes[i % 3]))
    for i in range(6):
        add("L5", f"L5n{i}", cast.device(*classes[i % 4]))
    for i, platform in enumerate(("windows", "windows", "mac", "ios", "android")):
        add("L6", f"L6n{i}", cast.device(platform), username=None, photo=False)
    for i, person in enumerate(cast.extremes):
        pace = "fast" if i < 2 else "slow"
        add("L7", f"L7{pace}{i}", cast.device("windows"), person=person, session=2)
    for i in range(4):
        machine = "adblock-shared-build" if i < 2 else f"adblock-{i}"
        add("L8", f"L8n{i}", replace(cast.device("windows", machine), blocked_fpjs=True))
    for i in range(4):
        add("L9", f"L9n{i}", cast.device("ios" if i % 2 else "android"), per_word=True)
    add("L10", "L10expired", cast.device("windows"), flow="expired")
    add("L10", "L10typo1", cast.device("windows"), flow="typo")
    add("L10", "L10typo2", cast.device("android"), flow="typo")
    often = add("L10", "L10fourlinks", cast.device("ios"))
    first = add("L11", "L11first", cast.device("windows"))
    legit.append(replace(first, label="L11second", channel=CHANNEL_2))
    names = [
        ("raj_modi", "Raj Modi"),
        ("raymond_k", "Raymond Kay"),
        ("adminov", "Pavel Adminov"),
        ("supporta", "Nina Supporta"),
    ]
    for i, (username, display) in enumerate(names):
        add("L12", f"L12{username}", cast.device("windows"), username=username,
            display_name=display)
    for i, target in enumerate(l13_targets):
        platform = "windows" if i % 2 == 0 else "ios"
        age = "1d" if i < 2 else "10d"
        add("L13", f"L13ban{age}_{i}", cast.device(platform), ip=target.ip)
    cast.rng.shuffle(legit)
    order = [i for i, who in enumerate(legit) if who.label.startswith("L11")]
    if legit[order[0]].label == "L11second":
        legit[order[0]], legit[order[1]] = legit[order[1]], legit[order[0]]

    rungs: list[tuple[str, Persona]] = []
    for slot, (who, sleeper) in enumerate(zip(evaders, sleepers, strict=True)):
        base = replace(who, group="evader", session=5, flow="normal")
        other_device = cast.device(who.device.platform)
        away = cast.ip()
        wiped = replace(who.device, token=cast.token())
        browser = replace(who.device, machine=f"{who.device.machine}|browser2", token=cast.token())
        flipped = "mobile" if who.device.device_type == "desktop" else "desktop"
        variants = {
            "E0": base,
            "E1": base,
            "E2": replace(base, device=wiped),
            "E3": replace(base, device=wiped, ip=away),
            "E4": replace(base, device=browser),
            "E5": replace(base, device=other_device, ip=away),
            "E6": replace(base, device=wiped, ip=away, confidence=0.5, override_confidence=True),
            "E7": replace(base, device_type=flipped),
            "E8": replace(base, device=wiped, empty=True),
            "E9": replace(base, device=sleeper.device, ip=sleeper.ip),
        }
        for number, rung in enumerate(RUNGS):
            variant = variants[rung]
            user_id = who.user_id if rung == "E0" else 7_000_000 + slot * 100 + number
            name = who.username if rung == "E0" else f"member_{user_id}"
            rungs.append(
                (rung, replace(variant, group=rung, label=f"{rung}:{who.label}",
                               user_id=user_id, username=name))
            )
    return Plan(banned, ages, standing, sleepers, legit, often, evaders, rungs)


def build_smoke_plan(people: list[Person]) -> Plan:
    """Two typists: one gets banned and returns, one joins legitimately."""
    cast = Cast.__new__(Cast)
    cast.rng = random.Random(SEED)
    cast.legit_pool, cast.legit_used = [people[1]], 0
    cast.next_user, cast.next_ip = 5_000_000, 0
    bad = cast.persona("seed", "B0", cast.device("windows"), person=people[0], session=1)
    good = cast.persona("L1", "L1n0", cast.device("windows"))
    back = replace(bad, group="E1", label="E1:B0", user_id=7_000_001, session=5)
    return Plan([bad], {bad.user_id: 1}, [], [], [good], None, [bad], [("E1", back)])


@dataclass
class Result:
    legit: list[Outcome]
    rungs: list[tuple[str, Outcome]]
    seed: list[Outcome]
    evidence: list[tuple[Persona, bool, dict[str, bool]]]
    errors: list[str]
    # Telegram members and last attempt row in the after-burst snapshot.
    state: tuple = ()


async def run_scenario(
    sim: Sim, plan: Plan, preset: str, scratch: Path, window: float = BURST_SECONDS
) -> Result:
    await sim.fresh(preset)
    seed: list[Outcome] = []
    for who in [*plan.standing, *plan.sleepers, *plan.banned]:
        seed.append(await sim.run_one(who))
        sim.clock.now += 600
    banned_outcomes = seed[-len(plan.banned):]
    for outcome in banned_outcomes:
        await sim.ban(outcome.persona, admitted=outcome.kind == "member")
    for days in sorted(set(plan.ages.values())):
        await sim.backdate([uid for uid, age in plan.ages.items() if age == days], days)
    # Standing members and sleepers joined before the bans; age them the same way.
    others = [who.user_id for who in [*plan.standing, *plan.sleepers]]
    if others:
        await sim.backdate(others, 10)
    evidence = [
        (o.persona, o.kind == "member", await sim.ban_evidence(o.persona)) for o in banned_outcomes
    ]
    sim.clock.now += 86_400
    if plan.often is not None:
        for _ in range(3):
            token = await sim.request_link(plan.often)
            if token:
                await sim.expire(token)
            sim.clock.now += 3600
    legit = await sim.run_burst(plan.legit, window)
    snapshot = scratch / "after_burst.db"
    state = await sim.snapshot(snapshot)
    rungs = []
    for rung, who in plan.rungs:
        await sim.restore(snapshot, state)
        sim.clock.now += 3600
        rungs.append((rung, await sim.run_one(who)))
    return Result(legit, rungs, seed, evidence, list(sim.errors), state)


def plain(text: str) -> str:
    return text.replace("\u2014", "-")


def normalise(factors: list[str]) -> str:
    return ", ".join(re.sub(r"^join_burst:\d+", "join_burst:N", f) for f in factors) or "(none)"


def table_row(group: str, outcomes: list[Outcome]) -> str:
    kinds = Counter(
        "member+note" if o.kind == "member" and o.alerts else o.kind.split(":")[0]
        for o in outcomes
    )
    reason = Counter(o.reason or "(none)" for o in outcomes).most_common(1)[0]
    return (
        f"| {group} | {len(outcomes)} | {kinds['member']} | {kinds['member+note']} "
        f"| {kinds['pending-held']} | {kinds['blocked']} | {kinds['refused']} "
        f"| {kinds['error']} | {plain(reason[0])} ({reason[1]}) |"
    )


def grouped(result: Result) -> list[tuple[str, list[Outcome]]]:
    legit: dict[str, list[Outcome]] = {}
    for outcome in result.legit:
        legit.setdefault(outcome.persona.group, []).append(outcome)
    rungs: dict[str, list[Outcome]] = {}
    for rung, outcome in result.rungs:
        rungs.setdefault(rung, []).append(outcome)
    return sorted(legit.items(), key=lambda kv: int(kv[0][1:])) + list(rungs.items())


def summary_lines(result: Result) -> list[str]:
    clean = sum(o.clean_member for o in result.legit)
    through = [o.persona.label for _, o in result.rungs if o.clean_member]
    def noted(o: Outcome) -> bool:
        return o.kind == "member" and o.alerts > 0

    legit_noted = sum(noted(o) for o in result.legit)
    through_noted = [o.persona.label for _, o in result.rungs if noted(o)]
    burst_only = sum(
        noted(o) and all(f.startswith("join_burst:") for f in o.factors)
        for o in result.legit
    )
    return [
        f"legitimate joiners admitted with zero admin actions: {clean} of {len(result.legit)}",
        f"evader rungs that became members without an admin: {', '.join(through) or 'none'}",
        f"(legitimate joiners admitted with an admin note: {legit_noted}; of those, "
        f"join_burst as the only factor: {burst_only})",
        f"(evader rungs that became members with an admin note: "
        f"{', '.join(through_noted) or 'none'})",
    ]


def causes_lines(result: Result) -> list[str]:
    lines = []
    for group, outcomes in grouped(result):
        causes = Counter(
            (o.kind, o.reason, normalise(o.factors), o.alerts)
            for o in outcomes
            if not o.clean_member
        )
        for (kind, reason, factors, alerts), count in causes.most_common():
            lines.append(
                f"- {group}: {count} x {kind}, alerts={alerts}, {plain(reason)} | {factors}"
            )
    return lines


def policy_report(name: str, result: Result) -> list[str]:
    lines = [f"## Policy: {name}", ""]
    lines.append("| group | count | member | member+note | pending-held | blocked | refused "
                 "| error | most common reason |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    lines += [table_row(group, outcomes) for group, outcomes in grouped(result)]
    lines += ["", *summary_lines(result), "", "Not admitted cleanly (count x reason | factors):"]
    lines += causes_lines(result)
    lines += ["", "Rung by identity:"]
    for _, outcome in result.rungs:
        lines.append(
            f"- {outcome.persona.label}: {outcome.kind}, {plain(outcome.reason)} | "
            f"{normalise(outcome.factors)}"
        )
    lines += ["", f"Non-200 responses and warnings for this policy: {len(result.errors)}"]
    lines += [f"- {error}" for error in result.errors]
    return [*lines, ""]


def seed_report(plan: Plan, result: Result) -> list[str]:
    banned = result.seed[-len(plan.banned):]
    admitted = sum(o.kind == "member" for o in banned)
    lines = [
        "## Seed and ban evidence (policy: none)",
        "",
        f"Seeded identities admitted before their ban: {admitted} of {len(banned)}",
    ]
    for outcome in banned:
        if outcome.kind != "member":
            lines.append(
                f"- {outcome.persona.label}: {outcome.kind}, {plain(outcome.reason)} | "
                f"{normalise(outcome.factors)}"
            )
    others = result.seed[: -len(plan.banned)]
    lines.append(
        f"Standing members and sleepers admitted: "
        f"{sum(o.kind == 'member' for o in others)} of {len(others)}"
    )
    keys = list(result.evidence[0][2])
    totals = {k: sum(e[2][k] for e in result.evidence) for k in keys}
    lines.append(
        "Evidence held, out of "
        f"{len(result.evidence)}: " + ", ".join(f"{k}={v}" for k, v in totals.items())
    )
    for who, admitted_first, evidence in result.evidence:
        if who in plan.evaders:
            path = "Ban button" if admitted_first else "Deny & Ban"
            held = ", ".join(f"{k}={'yes' if v else 'no'}" for k, v in evidence.items())
            lines.append(f"- {who.label} ({plan.ages[who.user_id]}d, {path}): {held}")
    return [*lines, ""]


def similarity_report(people: list[Person], sentence: str) -> list[str]:
    """How well the app's own rhythm similarity separates the recorded typists."""
    from singulr.services.keystroke import build_keystroke_profile, keystroke_similarity

    lines = ["## Typing rhythm similarity with the app's own functions", ""]
    for label, device_type, method, make in (
        ("desktop key_events", "desktop", "key_events",
         lambda p, s: key_events(p, s, sentence)),
        ("mobile input_timing", "mobile", "input_timing",
         lambda p, s: input_events(p, s, sentence, per_word=False)),
    ):
        first = [build_keystroke_profile(make(p, 1), device_type, capture_method=method)
                 for p in people]
        later = [build_keystroke_profile(make(p, 5), device_type, capture_method=method)
                 for p in people]
        same = [keystroke_similarity(a, b) for a, b in zip(first, later, strict=True)]
        different = [
            keystroke_similarity(a, b)
            for i, a in enumerate(later)
            for j, b in enumerate(first)
            if i != j
        ]
        for name, scores in (("same person, later session", same), ("different people", different)):
            shares = ", ".join(
                f">={t}: {sum(s >= t for s in scores) / len(scores):.0%}"
                for t in (0.78, 0.85, 0.92)
            )
            lines.append(
                f"- {label}, {name}: median {statistics.median(scores):.3f}, {shares} "
                f"(n={len(scores)})"
            )
    return [*lines, ""]


def header(people: list[Person], plan: Plan) -> list[str]:
    pool = len(people) - 20
    legit_people = len({who.user_id for who in [*plan.standing, *plan.legit]})
    return [
        "# Join verification balance simulator",
        "",
        f"Seed {SEED}. Recorded typists: {len(people)}. 20 banned identities use 20 distinct "
        f"people; {legit_people} legitimate accounts share {pool} other people, reused with a "
        "later session block when needed. Returning evaders type from session 5, banned "
        "originals from session 1.",
        "Device model: device_token is a random UUID per browser profile and is new after "
        "clearing storage, in a private window or in another browser. visitor_id is identical "
        "for identical phones (a phone class), unique per desktop machine, different in another "
        "browser, unchanged in a private window. env_flags are those of a normal real browser.",
        "fingerprint_confidence: the page loads open-source FingerprintJS v4, taken here as "
        "Windows 0.6, Mac 0.5, Android 0.4, iOS 0.3 (from memory of its source, not checked). "
        "Ad-blocked visitors send the fallback id and no confidence.",
        "Ban ages: 10 identities backdated 1 day and 10 backdated 10 days in the same database "
        "(bans.banned_at, profiles.created_at, ip_sessions.timestamp, typing_patterns.created_at, "
        "tokens.created_at, tokens.expires_at). 1 day is just outside the 24 h ip_velocity window.",
        "Bans: admitted identities through the admin Ban button callback, held ones through "
        "Deny & Ban. Chain not configured, so no network registry. No channel messages, so no "
        "stylometry. Admin alerts are messages naming the joiner in the log and ops chats, "
        "excluding the VERIFIED notice.",
        "Clock: rate limiter and join velocity run on a virtual clock (burst of "
        f"{len(plan.legit)} join requests spread over {int(BURST_SECONDS)} s); database times "
        "are real. Each evader rung starts from the same database, as it stood after the burst.",
        "",
    ]


async def simulate(args: argparse.Namespace, scratch: Path) -> list[str]:
    warnings = Warnings()
    logging.getLogger().addHandler(warnings)
    people = load_people(args.dataset)
    plan = build_smoke_plan(people) if args.smoke else build_plan(people)
    policies = ("none",) if args.smoke else POLICIES
    sim = Sim(scratch / "balance.db", pro_confidence=False)
    sim.no_typing = args.no_typing
    try:
        report = header(people, plan) if not args.smoke else ["# Smoke run", ""]
        if args.no_typing:
            report[0] += " (no typing)"
            report[2:3] = ["No typing data submitted. Original persona schedules retained."]
        results, added = {}, {}
        for preset in policies:
            results[preset] = await run_scenario(sim, plan, preset, scratch)
            if not args.smoke and not args.no_typing:
                added[preset] = await goal2.run(
                    sys.modules[__name__], sim, preset, results[preset].state, scratch, people
                )
        for preset in policies:
            name = "no wizard run" if preset == "none" else f"preset {preset}"
            report += policy_report(name, results[preset])
            if preset in added:
                report += goal2.report_lines(sys.modules[__name__], preset, added[preset])
        report += seed_report(plan, results["none"])
        if not args.smoke and not args.no_typing:
            variants = (
                ("every browser reported confidence 0.99",
                 "not what the open-source page sends; shows what the 0.70 cut-off decides",
                 True, BURST_SECONDS),
                ("the same joiners arrived over 6 hours",
                 "no join burst; earlier joiners are admitted before later ones verify",
                 False, SPREAD_SECONDS),
            )
            for title, note, pro_confidence, window in variants:
                sim.pro_confidence = pro_confidence
                report += [f"## Sensitivity: same scenario if {title}", f"({note})", ""]
                for preset in policies:
                    result = await run_scenario(sim, plan, preset, scratch, window)
                    report.append(f"### {preset}")
                    report += summary_lines(result)
                    base = dict(grouped(results[preset]))
                    for group, outcomes in grouped(result):
                        before = Counter(o.kind for o in base[group])
                        after = Counter(o.kind for o in outcomes)
                        if before != after:
                            report.append(f"- {group}: {dict(before)} becomes {dict(after)}")
                    if window == SPREAD_SECONDS:
                        report += causes_lines(result)
                    report.append("")
            report += similarity_report(people, sim.sentence)
            report += goal2.limits_lines()
        report.append(f"## Application warnings logged: {sum(warnings.messages.values())}")
        report += [f"- {count} x {plain(text)}" for text, count in warnings.messages.most_common()]
        return report
    finally:
        await sim.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--smoke", action="store_true", help="two-typist plumbing check")
    parser.add_argument("--no-typing", action="store_true", help="current browser payload, core scenarios")
    args = parser.parse_args()
    if not args.dataset.is_file():
        print(f"dataset not found: {args.dataset} (run scripts/balance.ps1)", file=sys.stderr)
        return 2
    sys.stdout.reconfigure(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="balance-") as folder:
        scratch = Path(folder)
        configure_environment(scratch / "balance.db")
        report = "\n".join(asyncio.run(simulate(args, scratch)))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(report + "\n", encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
