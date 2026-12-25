"""Who takes part in the load run and what EXPECTATIONS.md says must happen to each.

Pure data: no app, no network. Waves run one after another; everybody in a wave joins
at the same time.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

CHATS = 3

# Where a join request must end on the Telegram side.
MEMBER = "member"
KICKED = "kicked"
HELD = "held"  # not a member, request still open, a held record
DECLINED = "declined"


@dataclass(frozen=True)
class Kind:
    wave: str
    per_chat: int
    expected: str
    about: str


KINDS = {
    # Wave "first": the people who will be banned, while clean newcomers join.
    "clean_first": Kind("first", 30, MEMBER, "clean newcomer"),
    "button_banned": Kind("first", 4, KICKED, "joins, then the admin presses Ban"),
    "telegram_banned": Kind("first", 3, KICKED, "joins, then banned in Telegram itself"),
    "held_approve_first": Kind("first", 3, MEMBER, "held (webdriver), admin approves"),
    "held_deny_first": Kind("first", 2, KICKED, "held (webdriver), admin denies and bans"),
    "duplicate_first": Kind("first", 2, MEMBER, "submits one link twice at once"),
    # Wave "restart": requests in every stage while the app is stopped and started.
    "restart_linked": Kind("restart", 10, MEMBER, "has the link before the restart"),
    "restart_inflight": Kind("restart", 10, MEMBER, "submit on its way at the restart"),
    "restart_queued": Kind("restart", 10, MEMBER, "asks just before the app stops"),
    "restart_down": Kind("restart", 5, MEMBER, "asks while the app is down"),
    # Wave "main": the large simultaneous wave.
    "clean": Kind("main", 80, MEMBER, "clean newcomer"),
    "same_token": Kind("main", 7, KICKED, "E1 new account, banned browser token"),
    "same_print_address": Kind("main", 7, KICKED, "E2 new account, banned fingerprint and IP"),
    "new_device": Kind("main", 7, MEMBER, "E5 banned person, new device and IP"),
    "held_approve": Kind("main", 5, MEMBER, "held (webdriver), admin approves"),
    "held_deny": Kind("main", 5, KICKED, "held (webdriver), admin denies and bans"),
    "duplicate": Kind("main", 4, MEMBER, "submits one link twice at once"),
    "operator_banned": Kind("main", 2, DECLINED, "operator ban, then asks to join"),
    # Wave "last": people who stay held, after the admin has decided the others.
    "clean_last": Kind("last", 10, MEMBER, "clean newcomer"),
    "held_wait": Kind("last", 5, HELD, "held (webdriver), nobody decides"),
    "same_print": Kind("last", 7, HELD, "E3 new account, banned fingerprint, new IP"),
    "banned_elsewhere": Kind("last", 4, HELD, "button-banned in another chat, same device"),
}

# Kinds that must never end as a member (I1).
MUST_STAY_OUT = frozenset(
    k for k, v in KINDS.items() if v.expected in (KICKED, DECLINED)
)
# Clean newcomers, who must all get in without any admin action (I4).
CLEAN = frozenset(k for k in KINDS if k.startswith(("clean", "restart_")))
# Kinds that use what a banned account left behind, and the banned kinds they copy.
EVADERS = ("same_token", "same_print_address", "new_device", "same_print")
BANNED_SOURCES = ("button_banned", "telegram_banned")


@dataclass(frozen=True)
class Spec:
    kind: str
    chat: int
    number: int
    source: tuple[str, int] | None = None  # (kind, number) of the banned account copied
    source_chat: int | None = None

    @property
    def expected(self) -> str:
        return KINDS[self.kind].expected

    @property
    def wave(self) -> str:
        return KINDS[self.kind].wave


def counts(scale: float) -> dict[str, int]:
    """People of each kind per chat; every kind keeps at least one."""
    scaled = {name: max(1, round(kind.per_chat * scale)) for name, kind in KINDS.items()}
    banned = sum(scaled[k] for k in BANNED_SOURCES)
    for name in EVADERS:
        scaled[name] = banned  # one per banned account
    scaled["banned_elsewhere"] = scaled["button_banned"]
    return scaled


def _source(kind: str, chat: int, number: int, scaled: dict[str, int]) -> dict:
    if kind in EVADERS:
        buttons = scaled["button_banned"]
        source = (
            ("button_banned", number)
            if number < buttons
            else ("telegram_banned", number - buttons)
        )
        return {"source": source, "source_chat": chat}
    if kind == "banned_elsewhere":
        return {"source": ("button_banned", number), "source_chat": (chat - 1) % CHATS}
    return {}


def build(scale: float = 1.0) -> list[Spec]:
    scaled = counts(scale)
    return [
        Spec(kind, chat, number, **_source(kind, chat, number, scaled))
        for chat in range(CHATS)
        for kind in KINDS
        for number in range(scaled[kind])
    ]


def wave_sizes(specs: list[Spec]) -> dict[str, int]:
    return dict(Counter(s.wave for s in specs))
