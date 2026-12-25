"""What tests/e2e/EXPECTATIONS.md says should happen at the default (balanced) level.

The expectation is worked out from what the browser really sent: which fingerprint, device
token and device values this return shares with a ban, and whether a member shares them.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Weakest first: when several rules apply, the last one in this list wins.
SEVERITY = ("ADMIT", "ADMIT+NOTE", "HOLD", "DENY")

# The balanced column of the Rules table.
BALANCED = {
    "R1": "DENY",
    "R2": "DENY",
    "R3": "DENY",
    "R3b": "HOLD",
    "R4a": "HOLD",
    "R4b": "ADMIT+NOTE",
    "R5": "ADMIT+NOTE",
    "R5b": "HOLD",
    "R6": "HOLD",
    "R9d": "HOLD",
}


@dataclass(frozen=True)
class Seen:
    """What one browser sent for one account."""

    visitor_id: str | None = None
    device_token: str | None = None
    profile: str | None = None  # the device values, as one string
    address: str = ""


@dataclass
class Ledger:
    """What the community knows: its bans and the accounts it admitted."""

    bans: list[Seen] = field(default_factory=list)
    banned_accounts: set[int] = field(default_factory=set)
    members: dict[int, Seen] = field(default_factory=dict)

    def ban(self, user_id: int, seen: Seen) -> None:
        self.banned_accounts.add(user_id)
        self.members.pop(user_id, None)
        self.bans.append(seen)


def rules_for(ledger: Ledger, user_id: int, seen: Seen, *, replayed: bool = False) -> list[str]:
    """The rules of EXPECTATIONS.md that this return meets."""
    found = ["R1"] if user_id in ledger.banned_accounts else []
    if seen.device_token and any(b.device_token == seen.device_token for b in ledger.bans):
        found.append("R2")
    others = [m for uid, m in ledger.members.items() if uid != user_id]
    if seen.device_token and any(m.device_token == seen.device_token for m in others):
        found.append("R6")
    fingerprint = bool(seen.visitor_id) and any(
        b.visitor_id == seen.visitor_id for b in ledger.bans
    )
    if fingerprint:
        shared = any(m.visitor_id == seen.visitor_id for m in others)
        weak = seen.visitor_id.startswith("fb_")
        same_ban_ip = any(
            b.visitor_id == seen.visitor_id and b.address == seen.address for b in ledger.bans
        )
        if same_ban_ip:
            found.append("R3b" if shared or weak else "R3")
        else:
            found.append("R4b" if shared or weak else "R4a")
    from_ban_ip = [b for b in ledger.bans if seen.address and b.address == seen.address]
    if from_ban_ip:
        found.append("R5")
        if seen.profile and any(b.profile == seen.profile for b in from_ban_ip):
            found.append("R5b")
    if replayed:
        found.append("R9d")
    return found


def expected_for(rules: list[str]) -> str:
    return max((BALANCED[rule] for rule in rules), key=SEVERITY.index, default="ADMIT")
