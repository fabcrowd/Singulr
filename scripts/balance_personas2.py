"""Goal 2 personas for the balance simulator, and the device values the page will report.

`balance.py` passes itself in as `kit`, so this module never imports it back. Every
group starts from the database as it stood after the original burst, plus the group's
own bans, so no group changes another or the original table.
"""

from __future__ import annotations

import hashlib
import json
import random
import shutil
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CAPTURES = json.loads(
    (ROOT / "tests" / "fixtures" / "device_captures.json").read_text(encoding="utf-8")
)
PROFILE_KEYS = (
    "screen_w", "screen_h", "pixel_ratio", "color_depth", "time_zone", "platform", "touch_points",
)
# Other machines are variations of the captured one.
SCREENS = (
    (2560, 1440), (1920, 1080), (1366, 768), (1536, 864),
    (1440, 900), (1680, 1050), (3440, 1440), (1280, 1024),
)
RATIOS = (1, 1.25, 1.5)
ZONES = (
    CAPTURES["chromium"]["tz"], "America/Chicago", "America/Los_Angeles", "Europe/London",
    "Europe/Berlin", "Asia/Kolkata", "Asia/Singapore", "Australia/Sydney",
)
# Not captured: no phone was available.
PHONES = {
    "ios": ("iPhone", ((390, 844, 3), (393, 852, 3), (430, 932, 3), (375, 667, 2))),
    "android": ("Linux armv81", ((412, 915, 2.625), (360, 800, 3), (384, 854, 2.8125))),
}
# Banned in the first browser, back in the second.
BROWSER_PAIRS = (
    ("chromium", "firefox"), ("chromium", "webkit"),
    ("firefox", "chromium"), ("webkit", "chromium"),
)


def _pick(seed: str, name: str, options: tuple):
    digest = hashlib.sha256(f"{seed}|{name}".encode()).hexdigest()
    return options[int(digest[:8], 16) % len(options)]


def machine_profile(platform: str, machine: str) -> dict:
    """The seven values of a machine. A `|browser2` suffix is the same machine."""
    seed = machine.split("|")[0]
    captured = CAPTURES["chromium"]
    if platform in PHONES:
        name, screens = PHONES[platform]
        width, height, ratio = _pick(seed, "screen", screens)
        zone, touch = captured["tz"], 5
    else:
        name = captured["platform"] if platform == "windows" else "MacIntel"
        width, height = _pick(seed, "screen", SCREENS)
        ratio = _pick(seed, "ratio", RATIOS)
        zone, touch = _pick(seed, "zone", ZONES), captured["touch"]
    values = (width, height, ratio, captured["color_depth"], zone, name, touch)
    return dict(zip(PROFILE_KEYS, values, strict=True))


def device_profile(device) -> dict:
    """What a device's page reports, for both the old and the new device classes."""
    own = getattr(device, "profile", None)
    return own if own is not None else machine_profile(device.platform, device.machine)


def add_device_profile(body: dict, model, device) -> dict:
    """The body with `device_profile`, only when the API model has that field."""
    if "device_profile" not in model.model_fields:
        return body
    return {**body, "device_profile": device_profile(device)}


@dataclass(frozen=True)
class BrowserDevice:
    """One captured browser engine on one desktop machine."""

    platform: str
    machine: str
    token: str
    browser: str
    fallback_id: str
    like: str | None = None
    screen: tuple[int, int] | None = None
    blocked_fpjs: bool = False
    hidden: bool = False

    device_type = "desktop"

    @property
    def visitor_id(self) -> str:
        if self.blocked_fpjs:
            return self.fallback_id
        return hashlib.sha256(f"fpjs|{self.browser}|{self.machine}".encode()).hexdigest()[:32]

    @property
    def profile(self) -> dict:
        if self.hidden:
            return dict.fromkeys(PROFILE_KEYS)
        values = machine_profile(self.platform, self.like or self.machine)
        if self.screen:
            values["screen_w"], values["screen_h"] = self.screen
        return values

    def env_flags(self) -> dict:
        captured = CAPTURES[self.browser]
        return {
            "webdriver": False,
            "headless_ua": False,
            "plugins_count": 5,
            "languages_count": len(captured["languages"]),
            "webgl_renderer": captured["renderer"],
            "outer_dims_zero": False,
        }


def rescaled(person, factor: float):
    """The same sample typed `factor` times slower: every time in it is multiplied."""
    reps = tuple({k: [v * factor for v in values] for k, values in rep.items()}
                 for rep in person.reps)
    return replace(person, reps=reps)


def jittered(person, rng: random.Random, spread: float = 0.02):
    """The same sample with each release-to-press gap changed by up to `spread`."""
    reps = tuple(
        {**rep, "ud": [v * rng.uniform(1 - spread, 1 + spread) for v in rep["ud"]]}
        for rep in person.reps
    )
    return replace(person, reps=reps)


class Crew:
    """Builds the added personas from their own seeded generator and number ranges."""

    def __init__(self, kit, people: list) -> None:
        self.kit = kit
        self.cast = kit.Cast(people)
        # A different seed, or the device tokens would repeat the original ones.
        self.cast.rng = random.Random(kit.SEED + 2)
        self.cast.next_user, self.cast.next_ip = 8_000_000, 5000

    def browser(self, machine: str, browser: str, **extra) -> BrowserDevice:
        captured = CAPTURES[browser]
        like = extra.get("like") or machine
        values = machine_profile("windows", like)
        attributes = "|".join(
            str(v) for v in (
                captured["ua"], captured["language"], values["screen_w"], values["screen_h"],
                values["color_depth"], values["time_zone"],
            )
        )
        return BrowserDevice(
            "windows", machine, self.cast.token(), browser,
            self.kit.fallback_visitor_id(attributes), **extra,
        )

    def phone(self, platform: str, model: str):
        return self.cast.device(platform, model)

    def banned(self, group: str, index: int, device, **extra):
        person = self.cast.banned_pool[index % len(self.cast.banned_pool)]
        return self.cast.persona(
            group, f"{group}ban{index}", device, person=person, session=4, **extra
        )

    def legit(self, group: str, index: int, device, **extra):
        person = self.cast.legit_pool[index % len(self.cast.legit_pool)]
        session = 7 + index // len(self.cast.legit_pool) % 2
        return self.cast.persona(
            group, f"{group}n{index}", device, person=person, session=session, **extra
        )

    def back(self, who, group: str, **changes):
        """The banned person again: a new account, typing from a later session."""
        self.cast.next_user += 1
        number = self.cast.next_user
        changes.setdefault("session", 6)
        return replace(
            who, group=group, label=f"{group}:{who.label}", user_id=number,
            username=f"member_{number}", display_name="Sam Back", **changes,
        )


class Stage:
    """Runs groups from a common starting database and collects their outcomes."""

    def __init__(self, kit, sim, start: Path, state: tuple, scratch: Path) -> None:
        self.kit, self.sim = kit, sim
        self.start, self.state = start, state
        self.scratch = scratch
        self.groups: dict[str, list] = {}
        self.notes: list[str] = []
        self.errors: list[str] = []
        self.ipv6_rows = [0, 0]

    async def seed(self, bans: list[tuple], *, members: list = (), fresh: str | None = None):
        """Admit and ban the group's banned people; return the snapshot to start from."""
        sim = self.sim
        if fresh is None:
            await sim.restore(self.start, self.state)
        else:
            await sim.fresh(fresh)
        outcomes = []
        for who in [*members, *[who for who, _ in bans]]:
            outcomes.append(await sim.run_one(who))
            sim.clock.now += 600
        self.notes += [
            f"seed {o.persona.label}: {o.kind}, {o.reason}"
            for o in outcomes
            if o.kind != "member"
        ]
        banned = outcomes[len(members):]
        for outcome in banned:
            await sim.ban(outcome.persona, admitted=outcome.kind == "member")
        for days in sorted({days for _, days in bans}):
            await sim.backdate([who.user_id for who, age in bans if age == days], days)
        if members:
            await sim.backdate([who.user_id for who in members], 10)
        for who, _ in bans:
            if ":" in who.ip:
                self.ipv6_rows[0] += (await sim.ban_evidence(who))["IP hash"]
                self.ipv6_rows[1] += 1
        path = self.scratch / "goal2_group.db"
        return path, await sim.snapshot(path)

    async def reset(self, base: tuple) -> None:
        await self.sim.restore(*base)

    async def run(self, group: str, who) -> object:
        self.sim.clock.now += 3600
        outcome = await self.sim.run_one(who)
        self.groups.setdefault(group, []).append(outcome)
        return outcome

    async def each(self, group: str, base: tuple, joiners: list) -> None:
        """Every joiner from the same starting point."""
        for who in joiners:
            await self.reset(base)
            await self.run(group, who)


AGES = (1, 1, 10, 10)


async def _ipv6_same_64(crew: Crew, stage: Stage) -> None:
    bans, returns = [], []
    for i, (kind, age) in enumerate((("desk", 1), ("phone", 1), ("desk", 10), ("phone", 10))):
        if kind == "desk":
            device = crew.browser(f"v6-desk{i}", "chromium")
        else:
            device = crew.phone("ios" if age == 1 else "android", f"phone-V6{i}")
        who = crew.banned("E2v6", i, device, ip=f"2001:db8:{i + 1:x}:1::a")
        bans.append((who, age))
        returns.append(
            crew.back(who, "E2v6", device=replace(device, token=crew.cast.token()),
                      ip=f"2001:db8:{i + 1:x}:1::b")
        )
    await stage.each("E2v6", await stage.seed(bans), returns)


async def _blocked_script(crew: Crew, stage: Stage) -> None:
    bans, kept, cleared = [], [], []
    for i, age in enumerate(AGES):
        device = crew.browser(f"e12-{i}", BROWSER_PAIRS[i][0])
        who = crew.banned("E12", i, device)
        bans.append((who, age))
        blocked = replace(device, blocked_fpjs=True)
        kept.append(crew.back(who, "E12", device=blocked))
        cleared.append(
            crew.back(who, "E12-cleared", device=replace(blocked, token=crew.cast.token()))
        )
    base = await stage.seed(bans)
    await stage.each("E12", base, kept)
    await stage.each("E12-cleared", base, cleared)


async def _other_browser(crew: Crew, stage: Stage) -> None:
    for age in (1, 10, 25):
        group = f"E4b-{age}d"
        bans, returns = [], []
        for i, (first, second) in enumerate(BROWSER_PAIRS):
            machine = f"e4b-{age}-{i}"
            who = crew.banned(group, i, crew.browser(machine, first))
            bans.append((who, age))
            returns.append(crew.back(who, group, device=crew.browser(machine, second)))
        await stage.each(group, await stage.seed(bans), returns)


async def _replayed_sample(crew: Crew, stage: Stage) -> None:
    source = crew.banned("E13", 0, crew.browser("e13-source", "chromium"))
    base = await stage.seed([(source, 1)])
    rng = random.Random(crew.kit.SEED + 3)
    variants = (
        ("E13-copy", lambda person: person),
        ("E13-x1.25", lambda person: rescaled(person, 1.25)),
        ("E13-noise", lambda person: jittered(person, rng)),
    )
    for group, change in variants:
        await stage.reset(base)
        for account in range(1, 6):
            person = source.person if account == 1 else change(source.person)
            device = crew.browser(f"{group}-{account}", "chromium")
            who = crew.back(source, group, device=device, ip=crew.cast.ip(), person=person)
            await stage.run(group, replace(who, label=f"{group} account {account}"))
    for keys in (1, 2, 3):
        await _replay_accounts(crew, stage, source, base, f"E13-ins{keys}", [{}] + [
            {"inserted": keys} for _ in range(4)
        ])
    # The first account is refused for its browser token; the second shares only the sample.
    await _replay_accounts(crew, stage, source, base, "E13-denied-first", [
        {"submit_token": source.device.token}, {},
    ])


async def _replay_accounts(
    crew: Crew, stage: Stage, source, base, group: str, changes: list[dict]
) -> None:
    """New accounts on new devices and networks send the source's sample, each with its change."""
    await stage.reset(base)
    for account, change in enumerate(changes, start=1):
        device = crew.browser(f"{group}-{account}", "chromium")
        who = crew.back(source, group, device=device, ip=crew.cast.ip(), **change)
        await stage.run(group, replace(who, label=f"{group} account {account}"))


async def _retries_then_new_account(crew: Crew, stage: Stage) -> None:
    for i, age in enumerate(AGES):
        device = crew.browser(f"e14-{i}", "chromium")
        who = crew.banned("E14", i, device)
        base = await stage.seed([(who, age)])
        await stage.reset(base)
        second = replace(device, token=crew.cast.token())
        first = crew.back(who, "E14-first", device=second)
        await stage.run("E14-first", first)
        third = second
        for number in (2, 3):
            third = replace(device, token=crew.cast.token())
            retry = replace(first, device=third, group="E14-retry",
                            label=f"E14-retry browser{number}:{who.label}")
            await stage.run("E14-retry", retry)
        await stage.run("E14-new", crew.back(who, "E14-new", device=third, ip=crew.cast.ip()))


async def _office_and_sibling(crew: Crew, stage: Stage, group: str, offset: int) -> None:
    """L16: an identical computer. L19: the very same computer. Same address in both."""
    bans, joiners = [], []
    for i, age in enumerate(AGES):
        machine = f"{group}-{i}"
        who = crew.banned(group, i, crew.browser(machine, "chromium"))
        bans.append((who, age))
        browser = ("firefox", "webkit")[i % 2]
        if group == "L16":
            device = crew.browser(f"{machine}-twin", browser, like=machine)
        else:
            device = crew.browser(machine, browser)
        joiners.append(crew.legit(group, offset + i, device, ip=who.ip))
    await stage.each(group, await stage.seed(bans), joiners)


async def _same_phone(crew: Crew, stage: Stage, group: str, offset: int) -> None:
    """L17: behind the same IPv4 carrier address. L20: in the same IPv6 /64."""
    bans, joiners = [], []
    for i, age in enumerate(AGES):
        platform, model = ("ios", "android")[i % 2], f"phone-{group}-{i}"
        if group == "L20":
            banned_ip, ip = (f"2001:db8:20:{i + 1:x}::{end}" for end in ("a", "b"))
        else:
            banned_ip = ip = crew.cast.ip()
        who = crew.banned(group, i, crew.phone(platform, model), ip=banned_ip)
        bans.append((who, age))
        joiners.append(crew.legit(group, offset + i, crew.phone(platform, model), ip=ip))
    await stage.each(group, await stage.seed(bans), joiners)


async def _privacy_browsers(crew: Crew, stage: Stage) -> None:
    who = crew.banned("L18", 0, crew.browser("l18-banned", "chromium"))
    base = await stage.seed([(who, 1)])
    await stage.reset(base)
    # One sends the fallback id (script blocked), one a unique visitor id.
    for i, blocked in enumerate((True, False)):
        device = crew.browser(f"l18-{i}", "firefox", hidden=True, blocked_fpjs=blocked)
        await stage.run("L18", crew.legit("L18", 8 + i, device, ip=who.ip))


async def _second_community(crew: Crew, stage: Stage) -> None:
    for i in range(4):
        await stage.reset((stage.start, stage.state))
        device = crew.browser(f"l21-{i}", ("chromium", "firefox")[i % 2])
        first = crew.legit("L21", 12 + i, device)
        joined = await stage.sim.run_one(first)
        if joined.kind != "member":
            stage.notes.append(f"seed {first.label}: {joined.kind}, {joined.reason}")
        crew.cast.next_user += 1
        second = replace(
            first, user_id=crew.cast.next_user, username=f"member_{crew.cast.next_user}",
            label=f"L21second{i}", channel=crew.kit.CHANNEL_2, session=first.session + 1,
        )
        await stage.run("L21", second)


async def _housemates(crew: Crew, stage: Stage) -> None:
    bans, joiners = [], []
    for i, age in enumerate(AGES):
        who = crew.banned("L22", i, crew.browser(f"l22-{i}", "chromium"))
        bans.append((who, age))
        theirs = who.device.profile["screen_w"]
        screen = next(s for s in SCREENS if s[0] != theirs)
        device = crew.browser(f"l22-{i}-other", "chromium", screen=screen)
        joiners.append(crew.legit("L22", 16 + i, device, ip=who.ip))
    await stage.each("L22", await stage.seed(bans), joiners)


async def _small_community(crew: Crew, stage: Stage, preset: str) -> None:
    members = [
        crew.legit("L23member", i, crew.browser(f"l23-member{i}", "chromium")) for i in range(8)
    ]
    bans, joiners = [], []
    for i, age in enumerate(AGES):
        who = crew.banned("L23", i, crew.browser(f"l23-{i}", "chromium"))
        bans.append((who, age))
        device = crew.browser(f"l23-{i}-other", "chromium")
        joiners.append(crew.legit("L23", 20 + i, device, ip=who.ip))
    await stage.each("L23", await stage.seed(bans, members=members, fresh=preset), joiners)


async def _shared_phone_with_members(crew: Crew, stage: Stage) -> None:
    """L17m and E2m: L17 where three admitted members have that phone model too."""
    members, bans, strangers, returns = [], [], [], []
    for i, age in enumerate(AGES):
        platform, model = ("ios", "android")[i % 2], f"phone-L17m-{i}"
        members += [
            crew.legit("L17mmember", 3 * i + n, crew.phone(platform, model)) for n in range(3)
        ]
        ip = crew.cast.ip()
        device = crew.phone(platform, model)
        who = crew.banned("L17m", i, device, ip=ip)
        bans.append((who, age))
        strangers.append(crew.legit("L17m", 24 + i, crew.phone(platform, model), ip=ip))
        returns.append(crew.back(who, "E2m", device=replace(device, token=crew.cast.token())))
    base = await stage.seed(bans, members=members)
    await stage.each("L17m", base, strangers)
    await stage.each("E2m", base, returns)


async def run(kit, sim, preset: str, state: tuple, scratch: Path, people: list) -> Stage:
    """Run every added group at one preset. `state` belongs to the after-burst snapshot."""
    start = scratch / "goal2_start.db"
    shutil.copyfile(scratch / "after_burst.db", start)
    crew = Crew(kit, people)
    stage = Stage(kit, sim, start, state, scratch)
    steps = (
        lambda: _ipv6_same_64(crew, stage),
        lambda: _blocked_script(crew, stage),
        lambda: _other_browser(crew, stage),
        lambda: _replayed_sample(crew, stage),
        lambda: _retries_then_new_account(crew, stage),
        lambda: _office_and_sibling(crew, stage, "L16", 0),
        lambda: _same_phone(crew, stage, "L17", 4),
        lambda: _privacy_browsers(crew, stage),
        lambda: _office_and_sibling(crew, stage, "L19", 10),
        lambda: _same_phone(crew, stage, "L20", 14),
        lambda: _second_community(crew, stage),
        lambda: _housemates(crew, stage),
        lambda: _small_community(crew, stage, preset),
        lambda: _shared_phone_with_members(crew, stage),
    )
    # The original scenario's errors are already in its own result.
    sim.errors.clear()
    for step in steps:
        await step()
        stage.errors += sim.errors
        sim.errors.clear()
    return stage


def rule(outcome, preset: str) -> str:
    """Which rule of tests/e2e/EXPECTATIONS.md produced this outcome."""
    reason = outcome.reason
    if outcome.kind.startswith(("error", "refused")):
        return outcome.kind
    if reason == "Clean":
        if "exact_fingerprint_match" in outcome.factors:
            return "R4b (admit)"
        if "ip_hash_match" in outcome.factors:
            return "none (R5 address only, below a note)"
        return "none"
    if reason == "Device fingerprint matches a ban":
        if preset == "strict":
            return "R4a/R4b"
        if outcome.kind == "member":
            return "R4a" if preset == "open" else "R4b"
        return "R4a"
    names = {
        "Known banned user ID": "R1",
        "Banned account asked again: declined without a link": "R1 (no link)",
        "Known banned browser device token": "R2",
        "Known banned device fingerprint and IP address": "R3",
        "Fingerprint and IP address match a ban; members here have the same device fingerprint":
            "R3b",
        "Fallback fingerprint and IP address match a ban": "R3 (fallback id: hold)",
        "Device already linked to another approved account": "R6",
        "IP address matches a recent ban": "R5 (ban <=7d)",
        "Combined ban-evasion evidence requires review": "score>=70",
    }
    if reason.startswith("Elevated risk"):
        return "score>=40"
    return names.get(reason, reason)


def report_lines(kit, preset: str, stage: Stage) -> list[str]:
    lines = [
        f"### Added for goal 2 ({preset})",
        "",
        "| group | count | member | member+note | pending-held | blocked | refused | error "
        "| most common reason | deciding rule |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for group, outcomes in stage.groups.items():
        rules = Counter(rule(o, preset) for o in outcomes)
        cell = ", ".join(f"{name} x{count}" for name, count in rules.most_common())
        lines.append(f"{kit.table_row(group, outcomes)} {cell} |")
    lines += ["", "Each attempt:"]
    for outcomes in stage.groups.values():
        for o in outcomes:
            note = "+note" if o.kind == "member" and o.alerts else ""
            lines.append(
                f"- {o.persona.label}: {o.kind}{note}, {rule(o, preset)} | "
                f"{kit.normalise(o.factors)}"
            )
    lines.append(
        f"IPv6 addresses through the app: {stage.ipv6_rows[0]} of {stage.ipv6_rows[1]} bans made "
        "over IPv6 hold the hash of that full address."
    )
    lines += [f"- {kit.plain(note)}" for note in stage.notes]
    lines.append(f"Non-200 responses in the added groups: {len(stage.errors)}")
    lines += [f"- {error}" for error in stage.errors]
    return [*lines, ""]


def limits_lines() -> list[str]:
    return [
        "## Limits",
        "",
        "- Browser values come from one Windows desktop (tests/fixtures/device_captures.json). "
        "Other computers are made-up variations of it: screen, pixel ratio and time zone. "
        "`MacIntel` is not captured.",
        "- No phone was captured. A phone model is one identical fingerprint and one identical "
        "device profile with made-up values.",
        "- Plugin counts are not captured (5 assumed). WebKit on Windows stands in for Safari.",
        "- A privacy browser is modelled as sending seven nulls; no real one was measured.",
        "- E13 replays a banned person's later, not yet submitted sample. Account 1 sends it "
        "as is; accounts 2 to 5 send the variant. E13-ins sends it with 1 to 3 more key "
        "events; E13-denied-first has its first account refused for its browser token.",
        "- E14: the retries of a denied account are declined at the join request, so the page "
        "never opens and the second and third browser's tokens never reach the server.",
        "",
    ]
