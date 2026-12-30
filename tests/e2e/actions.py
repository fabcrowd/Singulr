"""What admins and joiners do, and the outcome table from EXPECTATIONS.md.

Everything goes through the fake Telegram, a real browser, or the app's public HTTP API.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import random
import re
import time
import uuid
from dataclasses import dataclass, field

import httpx

import harness
import report
from fake_telegram.client import BotMessage, FakeTelegramClient

PROFILES = harness.PROFILES
DESKTOP = PROFILES["desktop-chromium"]
LINK_IN_TEXT = re.compile(r"https://t\.me/\+\S+")
END_STATES = ", ".join(
    f"#{state}:not(.hidden)" for state in ("success", "pending", "blocked", "expired", "error")
)
SHOWN = "document.querySelector('.state:not(.hidden)').id"
OK_ENV = {
    "webdriver": False,
    "headless_ua": False,
    "plugins_count": 5,
    "languages_count": 2,
    "webgl_renderer": "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)",
    "outer_dims_zero": False,
}


def observe(row: str, text: str) -> None:
    """Keep something a person should read, although no row fails on it."""
    folder = report.CACHE / "observations"
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"{row}.txt", "a", encoding="utf-8") as handle:
        handle.write(f"[{row}] {text}\n")


# -- Telegram side ----------------------------------------------------------


@dataclass
class Community:
    fake: FakeTelegramClient
    chat_type: str
    title: str
    admin: int
    protected: int
    alerts: int = 0
    log: int = 0
    app_url: str = ""
    invite: str = ""  # the invite link the bot made for the admin


def wizard_steps(preset: str) -> tuple[str, ...]:
    """The buttons of /security; Strict has no automation question."""
    automation = () if preset == "strict" else ("sec_auto_pending",)
    return (
        f"sec_preset_{preset}", "sec_net_read_write", "sec_soc_done", *automation,
        "sec_confirm_yes",
    )


def offered(fake: FakeTelegramClient, chat_id: int, prefix: str) -> str:
    """The callback data the bot's newest keyboard offers that starts with the prefix."""
    def find():
        return next(
            (d for d in reversed(buttons(fake, chat_id)) if d.startswith(prefix)), None
        )

    return fake.wait_for(
        f"a button {prefix}... in chat {chat_id}; offered: {buttons(fake, chat_id)[-12:]}", find
    )


def invite_link(fake: FakeTelegramClient, admin: int, after: int = 0) -> str:
    """The newest invite link the bot sent the admin after `after` messages."""
    def find():
        for message in reversed(fake.messages(admin)[after:]):
            found = LINK_IN_TEXT.search(message.text)
            if found:
                return found.group()
        return None

    return fake.wait_for(
        f"an invite link; last: {[m.text[:200] for m in fake.messages(admin)[-3:]]}", find
    )


def rights_for(chat_type: str) -> tuple[str, ...]:
    rights = ("can_invite_users", "can_restrict_members", "can_delete_messages")
    return rights + (("can_post_messages",) if chat_type == "channel" else ())


def buttons(fake: FakeTelegramClient, chat_id: int) -> list[str]:
    return [data for m in fake.messages(chat_id) for data in m.buttons]


def press(
    fake: FakeTelegramClient, user_id: int, data: str, *, chat_id: int | None = None
) -> None:
    """Wait for the button to be on screen, then press it."""
    chat = chat_id or user_id
    fake.wait_for(f"button {data} in chat {chat}", lambda: data in buttons(fake, chat))
    fake.press(user_id, data, chat_id=chat)


def wait_new(
    fake: FakeTelegramClient, chat_id: int, before: int, contains: str = ""
) -> BotMessage:
    """The first bot message after the `before` first ones that contains the text."""
    return fake.wait_for(
        f"a new message containing {contains!r} in chat {chat_id}; "
        f"last: {[m.text[:200] for m in fake.messages(chat_id)[-3:]]}",
        lambda: next((m for m in fake.messages(chat_id)[before:] if contains in m.text), None),
    )


def press_and_wait(
    fake: FakeTelegramClient, user_id: int, data: str, contains: str, *,
    chat_id: int | None = None, forged: bool = False,
) -> BotMessage:
    chat = chat_id or user_id
    before = len(fake.messages(chat))
    if forged:
        fake.press(user_id, data, chat_id=chat, forged=True)
    else:
        press(fake, user_id, data, chat_id=chat)
    return wait_new(fake, chat, before, contains)


INVITE_RIGHT = (
    "Invite Users via Link (some apps call it Add Users, a channel calls it Add Subscribers)"
)


def install(
    fake: FakeTelegramClient,
    chat_type: str = "supergroup",
    title: str = "Harbor Readers",
    *,
    preset: str | None = "balanced",
    admin_name: str = "Morgan",
    short: str = "Harbor",
    alerts_chat: bool = True,
) -> Community:
    """An admin installs through the bot's buttons; `preset=None` leaves the wizard unanswered.

    With `alerts_chat=False` nothing is attached, `alerts` is the admin's private chat and
    the policy stays at the default.
    """
    admin = fake.create_user(admin_name, username=f"{admin_name.lower()}_boss", language_code="en")
    fake.send(admin, "/start")
    fake.wait_for(f"the bot's answer to /start to {admin}", lambda: fake.messages(admin))

    protected = fake.create_chat(chat_type, title, owner_id=admin)
    fake.set_bot(protected, by_user_id=admin, rights=rights_for(chat_type))
    # One tap protects the chat and hands over the invite link; the rest is optional.
    shared = press_and_wait(fake, admin, f"chatsetup_channel_{protected}", "is now protected")
    found = LINK_IN_TEXT.search(shared.text)
    assert found, f"no invite link in the answer to Protect this chat: {shared.text!r}"
    link = found.group()

    alerts = admin
    if alerts_chat:
        alerts = fake.create_chat("supergroup", f"{short} Staff", owner_id=admin)
        fake.set_bot(alerts, by_user_id=admin)
        press_and_wait(fake, admin, f"chatsetup_ops_{alerts}", "now go to")
    else:
        preset = None

    log = fake.create_chat("channel", f"{short} Audit", owner_id=admin)
    fake.set_bot(log, by_user_id=admin, rights=("can_post_messages",))
    press_and_wait(fake, admin, f"chatsetup_log_{log}", "is now the log chat")

    if preset is not None:
        fake.send(admin, "/security")
        for data in wizard_steps(preset):
            press(fake, admin, data)
        fake.wait_for_message(admin, "Security settings saved")
    return Community(fake, chat_type, title, admin, protected, alerts, log, invite=link)


def new_user(fake: FakeTelegramClient, first_name: str = "Alex", **kwargs) -> int:
    kwargs.setdefault("username", f"u{uuid.uuid4().hex[:10]}")
    kwargs.setdefault("language_code", "en")
    kwargs.setdefault("has_photo", True)
    return fake.create_user(first_name, **kwargs)


def user_for(fake: FakeTelegramClient, persona: harness.Persona) -> int:
    return fake.create_user(
        persona.first_name, username=persona.username,
        language_code=persona.language_code, has_photo=persona.has_photo,
    )


def request_join(community: Community, user: int, *, age_seconds: int = 0) -> bool:
    """Ask to join, through the bot's invite link when the install produced one."""
    if community.invite:
        return community.fake.join_by_link(community.invite, user, age_seconds=age_seconds)
    return community.fake.request_to_join(community.protected, user, age_seconds=age_seconds)


def ask_to_join(community: Community, user: int) -> str:
    """Request to join and return the verification link the bot sends."""
    fake = community.fake
    before = len(fake.messages(user))
    assert request_join(community, user), "the bot was not told about the request"
    invite = wait_new(fake, user, before, "Finish joining")
    assert len(invite.links) == 1, f"the invite has {len(invite.links)} links: {invite.text!r}"
    return invite.links[0]


# -- outcomes ----------------------------------------------------------------


def dms(fake: FakeTelegramClient, user: int) -> list[str]:
    return [m.text for m in fake.messages(user)]


def alerts_about(community: Community, user: int) -> list[BotMessage]:
    return [
        m for m in community.fake.messages(community.alerts)
        if str(user) in m.text or any(b.endswith(f"_{user}") for b in m.buttons)
    ]


def kinds(message: BotMessage) -> set[str]:
    return {data.split("_")[0] for data in message.buttons}


def describe(community: Community, user: int) -> str:
    fake = community.fake
    member = fake.member(community.protected, user)
    return (
        f"Telegram state: status={member['status']} is_member={member.get('is_member')} "
        f"pending={user in fake.pending_requests(community.protected)}; "
        f"user DMs={[t[:120] for t in dms(fake, user)]}; "
        f"alerts={[(m.text[:400], m.buttons) for m in alerts_about(community, user)]}"
    )


def settle(fake: FakeTelegramClient, quiet: float = 0.7, limit: float = 20) -> None:
    """Wait until the bot's background sender has been silent for a moment.

    Admin alerts are sent after the action that caused them, so "nothing was sent" and
    "exactly one was sent" can only be judged once the sends have stopped.
    """
    def sends() -> int:
        return sum(c["method"] in ("sendMessage", "editMessageText") for c in fake.calls())

    deadline = time.monotonic() + limit
    seen, since = sends(), time.monotonic()
    while time.monotonic() - since < quiet and time.monotonic() < deadline:
        time.sleep(0.1)
        now = sends()
        if now != seen:
            seen, since = now, time.monotonic()


def being_let_in(message: str) -> bool:
    """The joiner is told they are being let in, without a claim that they already are."""
    return message == "verified"


def told_approved(message: str) -> bool:
    """The DM a joiner gets when an admin approves them."""
    return being_let_in(message)


def told_not_let_in(message: str) -> bool:
    """The DM after an approval failed: not in yet, and the admins have it."""
    said = message.lower()
    return "could not let you in yet" in said and "admins have been told" in said


def outcome_problems(
    community: Community, user: int, expected: str, *, since: int = 0,
) -> list[str]:
    """What differs from the row `expected` of the Outcomes table.

    `since` skips the alerts chat's first messages, for an account seen there before.
    """
    fake = community.fake
    settle(fake)
    member = fake.member(community.protected, user)
    pending = user in fake.pending_requests(community.protected)
    earlier = community.fake.messages(community.alerts)[:since]
    skip = {m.message_id for m in earlier}
    cards = [m for m in alerts_about(community, user) if m.message_id not in skip]
    last = (dms(fake, user) or [""])[-1]
    problems = []

    def need(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    if expected in ("ADMIT", "ADMIT+NOTE"):
        need(member["status"] == "member", f"not a member (status {member['status']})")
        need(not pending, "join request still open")
        # Sent before the approval, so it says they are being let in, never that they are in.
        need(being_let_in(last), f"user was last told {last!r}")
        if expected == "ADMIT":
            need(not cards, f"admins got {len(cards)} message(s) about an ordinary admission")
        else:
            need(len(cards) == 1, f"expected one note, got {len(cards)}")
            need(any({"ban", "details"} <= kinds(m) for m in cards), "note lacks Ban and Details")
            need(not any({"permit", "deny"} & kinds(m) for m in cards), "note asks for a decision")
    elif expected == "HOLD":
        present = member["status"] == "member" or bool(member.get("is_member"))
        need(not present, f"is in the chat (status {member['status']})")
        need(member["status"] != "kicked", "banned instead of held")
        need(pending, "join request not open any more")
        need("under review" in last.lower(), f"user was last told {last!r}")
        need(len(cards) == 1, f"expected one card, got {len(cards)}")
        need(
            any({"permit", "deny", "details"} <= kinds(m) for m in cards),
            "card lacks Approve, Deny & Ban and Details",
        )
    elif expected == "DENY":
        need(member["status"] == "kicked", f"not banned (status {member['status']})")
        need(not pending, "join request still open")
        need(last == "denied", f"user was last told {last!r}")
        need(len(cards) == 1, f"expected one record, got {len(cards)}")
        need(any("details" in kinds(m) for m in cards), "record lacks Details")
    else:
        raise ValueError(expected)
    return problems


def assert_outcome(
    community: Community, user: int, expected: str, why: str, *, since: int = 0,
) -> None:
    # A joiner's request does not wait for the admin alerts, so give them a moment.
    deadline = time.monotonic() + 8
    while True:
        problems = outcome_problems(community, user, expected, since=since)
        if not problems or time.monotonic() > deadline:
            break
        time.sleep(0.2)
    assert not problems, (
        f"{why}: expected {expected}; " + "; ".join(problems) + f". {describe(community, user)}"
    )


def ban_from_note(community: Community, user: int) -> None:
    """The admin presses the bot's own Ban button and walks its two questions."""
    fake, admin, alerts = community.fake, community.admin, community.alerts
    press_and_wait(
        fake, admin, f"ban_{community.protected}_{user}", "choose category", chat_id=alerts
    )
    press_and_wait(
        fake, admin, offered(fake, alerts, "ban_cat_spam_"), "choose severity", chat_id=alerts
    )
    press_and_wait(
        fake, admin, offered(fake, alerts, "ban_sev_high_"), "permanently banned",
        chat_id=alerts,
    )
    assert fake.member(community.protected, user)["status"] == "kicked", "the Ban did not ban"


# -- browser -----------------------------------------------------------------


@dataclass
class Visit:
    shown: str
    text: str
    sent: dict = field(default_factory=dict)
    prechecks: list[dict] = field(default_factory=list)


class Web:
    def __init__(self, browsers, playwright) -> None:
        self.browsers = browsers
        self.playwright = playwright
        self.contexts: list = []

    def context(
        self, link: str, profile: harness.Profile, persona: harness.Persona | None = None, **kwargs
    ):
        context = harness.new_context(
            self.browsers(profile.engine), self.playwright, profile,
            persona or harness.Persona(), link.split("/verify")[0].rstrip("/"), **kwargs,
        )
        self.contexts.append(context)
        return context

    def close(self) -> None:
        for context in self.contexts:
            context.close()


def open_link(page, link: str) -> str:
    """Load the page and return the state it settles in."""
    page.goto(link)
    page.wait_for_selector(
        "#form:not(.hidden), #blocked:not(.hidden), #expired:not(.hidden), #error:not(.hidden)",
        timeout=30_000,
    )
    return page.evaluate(SHOWN)


def fill_form(page, profile, persona, *, by_word: bool = False) -> None:
    page.check("#privacy")
    assert page.locator("#typed").count() == 0
    page.wait_for_selector("#submit:not([disabled])")


def open_and_verify(page, link: str) -> str:
    """Open the link, consent, press Verify and return the state the page ends in."""
    shown = open_link(page, link)
    if shown != "form":
        return shown
    page.check("#privacy")
    page.click("#submit")
    page.wait_for_selector(END_STATES, timeout=30_000)
    return page.evaluate(SHOWN)


def block_fingerprint_script(page) -> None:
    """A page route wins over the context's, so this tab gets no fingerprint library."""
    page.route(
        harness.FINGERPRINT_URL_PREFIX + "**", lambda route: route.abort("blockedbyclient")
    )


def verify_in(
    context, link: str, profile: harness.Profile, persona: harness.Persona | None = None,
    *, by_word: bool = False, block_script: bool = False,
) -> Visit:
    """Open the link in a new tab, accept the terms and press Verify.

    `block_script` aborts the fingerprint library in this tab only.
    """
    persona = persona or harness.Persona()
    page = context.new_page()
    if block_script:
        block_fingerprint_script(page)
    errors: list[str] = []
    submits: list[dict] = []
    prechecks: list[dict] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "request",
        lambda r: submits.append(r.post_data_json) if r.url.endswith("/api/verify/submit")
        else prechecks.append(r.post_data_json) if r.url.endswith("/api/verify/precheck")
        else None,
    )
    try:
        shown = open_link(page, link)
        if shown == "form":
            fill_form(page, profile, persona, by_word=by_word)
            page.click("#submit")
            page.wait_for_selector(END_STATES, timeout=30_000)
            shown = page.evaluate(SHOWN)
        assert not errors, errors
        return Visit(shown, page.inner_text(f"#{shown}"), (submits or [{}])[-1], prechecks)
    finally:
        page.close()


# -- the API, as a script or a modified page would use it ----------------------


def key_events(text: str, *, seed: int = 1, wpm: int = 80) -> list[dict]:
    """What static/verify.js records from a hardware keyboard.

    Times count from the first key press. `flight` is the time since the last key release
    before this press (0 when no key was released yet), so it is never negative, also when
    the next key goes down before the previous one is up.
    """
    rng = random.Random(seed)
    median = 12_000 / wpm / math.exp(0.08)
    events, down = [], 0.0
    for index, char in enumerate(text):
        if index:
            down += rng.lognormvariate(math.log(median), 0.4)
        released = next((e["up"] for e in reversed(events) if e["up"] <= down), None)
        events.append({"key": char, "down": down, "up": down + 70,
                       "flight": 0 if released is None else down - released})
    return events


def input_events(text: str, *, seed: int = 1, wpm: int = 80) -> list[dict]:
    """What static/verify.js records from `input` events (soft keyboards).

    `up` equals `down`, and `flight` is the time since the previous input event.
    """
    downs = [e["down"] for e in key_events(text, seed=seed, wpm=wpm)]
    return [
        {"key": "input", "down": down, "up": down, "flight": down - previous}
        for previous, down in zip([0.0, *downs], downs, strict=False)
    ]


@dataclass(frozen=True)
class Device:
    """What a browser would report. Each new one is a different computer."""

    visitor_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    device_token: str | None = field(default_factory=lambda: str(uuid.uuid4()))
    address: str = field(default_factory=harness.new_address)


@dataclass(frozen=True)
class Answer:
    status: int
    decision: str
    detail: object = None
    body: str = ""


def post(app_url: str, path: str, payload, *, address: str | None = None, **kwargs):
    headers = {"x-forwarded-for": address} if address else {}
    return httpx.post(
        f"{app_url}{path}", json=payload, headers=headers | kwargs.pop("headers", {}),
        trust_env=False, timeout=30, **kwargs,
    )


def _answer(response: httpx.Response, decision: str = "") -> Answer:
    try:
        body = response.json()
    except ValueError:
        body = {}
    return Answer(response.status_code, decision or body.get("decision", ""), body.get("detail"),
                  response.text[:300])


def token_of(link: str) -> str:
    return link.split("token=")[1]


def precheck(link: str, device: Device, *, visitor_id: str | None = None,
             confidence: float | None = 0.6) -> httpx.Response:
    return post(
        link.split("/verify")[0], "/api/verify/precheck",
        {"token": token_of(link), "visitor_id": visitor_id or device.visitor_id,
         "device_token": device.device_token, "fingerprint_confidence": confidence},
        address=device.address,
    )


def proof(secret: str, link: str, visitor_id: str) -> str:
    return hmac.new(
        secret.encode(), f"{token_of(link)}:{visitor_id}".encode(), hashlib.sha256
    ).hexdigest()


def submit_payload(link: str, device: Device, checked: dict, **changes) -> dict:
    record = input_events if changes.get("capture_method") == "input_timing" else key_events
    payload = {
        "token": token_of(link),
        "visitor_id": device.visitor_id,
        "device_token": device.device_token,
        "fingerprint_confidence": 0.6,
        "device_type": "desktop",
        "capture_method": "key_events",
        "typed_text": checked.get("sentence", ""),
        "keystrokes": record(checked.get("sentence", ""), seed=random.randrange(1 << 30)),
        "wpm": 80,
        "error_count": 0,
        "privacy_accepted": True,
        "env_flags": dict(OK_ENV),
    } | changes
    payload.setdefault(
        "challenge_proof",
        proof(checked.get("challenge_secret", ""), link, payload["visitor_id"]),
    )
    return payload


# The app's default MIN_VERIFY_ELAPSED_MS (R9c), measured by the server from the first precheck.
MIN_VERIFY_SECONDS = 3.0


def wait_out_minimum(prechecked: float) -> None:
    """Sleep until a submit is past R9c's minimum; `prechecked` is when the first answer came."""
    time.sleep(max(0.0, prechecked + MIN_VERIFY_SECONDS + 0.05 - time.monotonic()))


def api_verify(
    link: str, device: Device | None = None, *, between=None, pace: bool = True, **changes
) -> Answer:
    """The requests the page makes: a precheck with the fallback id, one with the real id, submit.

    `between` runs after the prechecks, while the person would be typing. The submit then waits
    as long as a person needs; `pace=False` sends it at once (only rows that test R9c).
    """
    device = device or Device()
    fallback = device.visitor_id  # an ad-blocked page has only the fallback id
    if not fallback.startswith("fb_"):
        fallback = f"fb_{int(hashlib.sha256(fallback.encode()).hexdigest()[:7], 16)}"
    confidence = changes.get("fingerprint_confidence", 0.6)
    checked: dict = {}
    prechecked = None
    for visitor_id in (fallback, device.visitor_id):
        response = precheck(link, device, visitor_id=visitor_id, confidence=confidence)
        prechecked = prechecked or time.monotonic()
        if response.status_code != 200:
            return _answer(response)
        checked = response.json()
        if not checked["allowed"]:
            return _answer(response, "block")
    if between:
        between()
    if pace:
        wait_out_minimum(prechecked)
    return _answer(
        post(link.split("/verify")[0], "/api/verify/submit",
             submit_payload(link, device, checked, **changes), address=device.address)
    )


def join_by_api(community: Community, device: Device | None = None, *, user: int | None = None,
                first_name: str = "Alex", **changes) -> tuple[int, Answer]:
    user = user or new_user(community.fake, first_name)
    return user, api_verify(ask_to_join(community, user), device, **changes)


# A display name that is only a role word is admitted with a note, and the note has the one
# Ban button an admin can reach for somebody who is already in.
NOTED_NAME = "Support"


def banned_by_api(community: Community, device: Device | None = None) -> tuple[int, Device]:
    """An account joins from this device and the admin bans it with the bot's buttons."""
    device = device or Device()
    user, answer = join_by_api(community, device, first_name=NOTED_NAME)
    assert answer.decision == "approve", answer
    assert_outcome(community, user, "ADMIT+NOTE", "setup: the account that will be banned")
    ban_from_note(community, user)
    return user, device


@dataclass
class Banned:
    user: int
    context: object
    visit: Visit
    address: str


def banned_in_browser(
    community: Community, web: Web, profile: harness.Profile = DESKTOP,
    *, address: str | None = None,
) -> Banned:
    """The same, on a real browser engine; its context keeps the storage for later rungs."""
    # A typing seed of its own: two accounts with one seed send one sample (R9d).
    persona = harness.Persona(first_name=NOTED_NAME, username="support_person", typing_seed=101)
    user = user_for(community.fake, persona)
    link = ask_to_join(community, user)
    address = address or harness.new_address()
    context = web.context(link, profile, persona, address=address)
    visit = verify_in(context, link, profile, persona)
    assert visit.shown == "success", describe(community, user)
    assert_outcome(community, user, "ADMIT+NOTE", "setup: the account that will be banned")
    ban_from_note(community, user)
    return Banned(user, context, visit, address)
