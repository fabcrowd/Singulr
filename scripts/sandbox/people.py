"""One person: a test account plus a browser of their own with its storage and address."""

from __future__ import annotations

import json
import secrets
import time
import zlib
from dataclasses import dataclass, field
from types import SimpleNamespace

from telethon import errors
from telethon.tl import functions

from scripts.sandbox import guard, install
from scripts.sandbox.app import HOSTS, App, harness
from scripts.sandbox.community import Community
from scripts.sandbox.expected import Seen
from scripts.sandbox.tg import Account, buttons, links

import actions  # noqa: E402  tests/e2e; app.py put it on the path

PROFILES = dict(harness.PROFILES)
PROFILES["small-screen"] = harness.Profile(
    "small-screen", "chromium", "Small Desktop", False, PROFILES["desktop-chromium"].webgl_renderer
)


def new_address() -> str:
    return f"10.{secrets.randbelow(250)}.{secrets.randbelow(250)}.{secrets.randbelow(250) + 1}"


def persona_for(label: str, first_name: str) -> harness.Persona:
    """A typing sample of their own: two people with one seed would send one sample (R9d)."""
    return harness.Persona(first_name=first_name, typing_seed=zlib.crc32(label.encode()), wpm=110)


class Browsers:
    """The engines of one thread; Playwright's sync objects must stay in their thread."""

    def __init__(self, playwright) -> None:
        small = dict(playwright.devices["Desktop Chrome"], viewport={"width": 1024, "height": 640})
        self.playwright = SimpleNamespace(
            devices={**playwright.devices, "Small Desktop": small},
            chromium=playwright.chromium, firefox=playwright.firefox, webkit=playwright.webkit,
        )
        self.engines: dict = {}

    def context(self, app_url: str, profile_name: str, persona, address: str):
        profile = PROFILES[profile_name]
        if profile.engine not in self.engines:
            self.engines[profile.engine] = getattr(self.playwright, profile.engine).launch()
        return harness.new_context(
            self.engines[profile.engine], self.playwright, profile, persona, app_url,
            address=address,
        )

    def close(self) -> None:
        for browser in self.engines.values():
            browser.close()


@dataclass
class Person:
    label: str
    account: Account
    persona: object
    profile: str = "desktop-chromium"
    address: str = field(default_factory=new_address)
    context: object = None
    requested: float = 0.0
    after: int = 0  # the last bot message before the join request
    to_bot: float | None = None
    to_decision: float | None = None
    visit: object = None

    @property
    def seen(self) -> Seen:
        """What this browser sent, from the submit, or from the precheck when there was none."""
        if not self.visit:
            return Seen(address=self.address)
        sent = self.visit.sent or {}
        last = (self.visit.prechecks or [{}])[-1] or {}
        device = sent.get("device_profile") or last.get("device_profile")
        return Seen(
            visitor_id=sent.get("visitor_id") or last.get("visitor_id"),
            device_token=sent.get("device_token") or last.get("device_token"),
            profile=json.dumps(device, sort_keys=True) if device else None,
            address=self.address,
        )


def ask_to_join(community: Community, person: Person) -> str:
    """Request to join through the invite link; returns what Telegram answered."""
    person.after = person.account.last_id(community.bot)
    person.requested = time.monotonic()
    try:
        person.account.call(
            functions.messages.ImportChatInviteRequest(install.invite_hash(community.invite))
        )
    except errors.InviteRequestSentError:
        return "request sent"
    except errors.RPCError as exc:
        return f"refused by Telegram: {type(exc).__name__}"
    return "joined without a request"


def link_from_bot(community: Community, person: Person, *, after: int | None = None,
                  timeout: float = 90) -> str | None:
    """The verify link in the bot's private message; None when no message carries one."""
    def verify_link(message):
        return next((url for url in links(message) if "/verify?token=" in url), None)

    message = person.account.wait_message(
        community.bot, lambda m: verify_link(m) or "Finish joining" in (m.message or ""),
        after=person.after if after is None else after, timeout=timeout,
    )
    if not message:
        return None
    person.to_bot = round(time.monotonic() - person.requested, 1)
    community.results.message("joiner", message.message, buttons(message))
    return verify_link(message)


def switch_host(community: Community, app: App, person: Person) -> str | None:
    """Telegram dropped or refused the 127.0.0.1 link: use a public name for the same host."""
    text = app.server.log.read_text("utf-8", errors="replace")
    errors_seen = [line for line in text.splitlines() if "BadRequest" in line or "url" in line]
    community.results.note(
        f"no verify link reached the joiner with PUBLIC_BASE_URL on {HOSTS[0]}. App log: "
        f"{errors_seen[-3:]}"
    )
    env = guard.APP_ENV.read_text("utf-8")
    guard.APP_ENV.write_text(env.replace(f"//{HOSTS[0]}:", f"//{HOSTS[1]}:"), encoding="utf-8")
    app.restart()
    app.state["public_host"] = HOSTS[1]
    app.save()
    after = person.account.last_id(community.bot)
    person.account.send(community.bot, "/verify")
    link = link_from_bot(community, person, after=after)
    community.results.note(f"with {HOSTS[1]} the link {'arrived' if link else 'did not arrive'}")
    return link


def open_browser(browsers: Browsers, person: Person, link: str, address: str | None = None):
    person.address = address or person.address
    person.context = browsers.context(
        link.split("/verify")[0], person.profile, person.persona, person.address
    )
    return person.context


def verify(community: Community, person: Person, link: str, *, block_script: bool = False) -> str:
    """Open the link, type the sentence, press Continue; returns the page state."""
    started = time.monotonic()
    try:
        person.visit = actions.verify_in(
            person.context, link, PROFILES[person.profile], person.persona,
            block_script=block_script,
        )
    except Exception as exc:  # noqa: BLE001 - one broken page is a failed step, not the end
        community.results.note(f"{person.label}: the page failed: {type(exc).__name__}: {exc}")
        return "failed"
    person.to_decision = round(time.monotonic() - started + 0.0, 1)
    return person.visit.shown


def last_told(community: Community, person: Person) -> str:
    """The bot's last private message to this joiner; records all of them."""
    found = person.account.messages(community.bot, after=person.after)
    for message in found[1:]:
        community.results.message("joiner", message.message, buttons(message))
    return guard.mask(found[-1].message or "") if found else ""
