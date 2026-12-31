"""The invariants of the load run and its report. Pure functions over what was recorded."""

from __future__ import annotations

import math
import statistics
from collections import Counter
from dataclasses import dataclass, field

import stress_scenario as s


@dataclass(frozen=True)
class Request:
    """One join request and what the fake Telegram shows at the end."""

    kind: str
    chat: int
    user: int
    status: str  # member status on the fake
    pending: bool
    approvals: int = 0
    declines: int = 0
    bans: int = 0
    problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class Database:
    profiles: list[tuple[int, int, str]] = field(default_factory=list)  # user, chat, status
    bans: list[tuple[int, int, str]] = field(default_factory=list)  # user, chat, fingerprint
    waiting: list[tuple[int, int]] = field(default_factory=list)  # user, chat
    # The action log: chat, subject, action, actor kind.
    actions: list[tuple[int | None, int | None, str, str]] = field(default_factory=list)


# Action-log actions about a chat as a whole; every other action is about a person.
CHAT_ACTIONS = frozenset({
    "bot_added", "bot_removed", "rights_changed", "protection_on", "alerts_chat_set",
    "log_chat_set", "chat_moved", "settings_changed", "setup_removed",
})
# Person actions nobody in the load run takes.
NEVER_IN_RUN = ("declined", "unbanned", "appeal_filed", "appeal_refused", "expired")
ADMIN_BANNED = frozenset({"button_banned", "telegram_banned", "held_deny_first", "held_deny"})
BOT_DENIED = frozenset({"same_token", "same_print_address"})


def outcome(request: Request) -> str:
    if request.status == "member":
        return s.MEMBER
    if request.pending:
        return s.HELD
    if request.status == "kicked":
        return s.KICKED
    return s.DECLINED


def decisions(request: Request) -> int:
    """How often the request was decided; a ban of a waiting person decides it too."""
    made = request.approvals + request.declines
    return made or min(request.bans, 1)


def admitted_banned(requests: list[Request]) -> list[str]:
    return [
        f"{r.kind} user {r.user} chat {r.chat} is a member"
        for r in requests
        if r.kind in s.MUST_STAY_OUT and r.status == "member"
    ]


def lost_or_twice(requests: list[Request], database: Database) -> list[str]:
    held = {(u, c) for u, c, status in database.profiles if status == "held"}
    held |= set(database.waiting)
    found = []
    for r in requests:
        who = f"{r.kind} user {r.user} chat {r.chat}"
        if decisions(r) > 1:
            found.append(f"{who}: decided {r.approvals} approve + {r.declines} decline")
        elif r.pending and (decisions(r) or (r.user, r.chat) not in held):
            found.append(f"{who}: open request, {decisions(r)} decisions, no held record")
        elif not r.pending and not decisions(r):
            found.append(f"{who}: request gone without a decision")
    return found


def clean_not_admitted(requests: list[Request]) -> list[str]:
    return [
        f"{r.kind} user {r.user} chat {r.chat}: {outcome(r)} {list(r.problems)}"
        for r in requests
        if r.kind in s.CLEAN and (r.status != "member" or r.approvals != 1 or r.bans)
    ]


def database_problems(requests: list[Request], database: Database) -> list[str]:
    statuses: dict[tuple[int, int], set[str]] = {}
    for user, chat, status in database.profiles:
        statuses.setdefault((user, chat), set()).add(status)
    found = [f"two states for {who}: {sorted(v)}" for who, v in statuses.items() if len(v) > 1]
    banned = {(u, c) for u, c, _ in database.bans}
    found += [
        f"banned and approved at once: {who}"
        for who, v in statuses.items()
        if "approved" in v and (who in banned or (who[0], 0) in banned)
    ]
    repeated = [k for k, n in Counter(database.bans).items() if n > 1]
    found += [f"two active ban rows: {k}" for k in repeated]
    pending = {(r.user, r.chat) for r in requests if r.pending}
    found += [f"held record without a request: {who}" for who, v in statuses.items()
              if "held" in v and who not in pending]
    found += [f"waiting record without a request: {who}" for who in database.waiting
              if who not in pending]
    return found


def _misfiled_rows(requests: list[Request], database: Database) -> list[str]:
    """Rows under the wrong chat, about the wrong subject or by the wrong actor."""
    kinds = {(r.user, r.chat): r.kind for r in requests}
    operator_banned = {r.user for r in requests if r.kind == "operator_banned"}
    protected = {r.chat for r in requests}
    found = []
    for chat, subject, action, actor in database.actions:
        row = f"{action} row of user {subject} chat {chat} by {actor}"
        if action in CHAT_ACTIONS:
            if subject is not None:
                found.append(f"{row}: a row about a chat names a person")
            continue
        kind = kinds.get((subject, chat))
        # The operator's ban of this run names no chat.
        if chat is None and action == "banned" and subject in operator_banned:
            kind = "operator_banned"
        elif chat not in protected:
            found.append(f"{row}: filed under a chat that is not protected")
            continue
        if kind is None:
            found.append(f"{row}: the subject is not a joiner of that chat")
            continue
        expected = {"admitted": "bot", "flagged": "bot", "denied": "bot", "approved": "admin",
                    "banned": "operator" if kind == "operator_banned" else "admin"}.get(action)
        if expected and actor != expected:
            found.append(f"{row}: expected the actor {expected}")
    return found


def _banned_rows_due(request: Request) -> int:
    if request.kind == "operator_banned":
        return 1
    return int(request.kind in ADMIN_BANNED and request.status == "kicked")


def _wrong_denials(request: Request, rows: int) -> bool:
    """A banned account asking again may be declined by the bot, or by Telegram itself."""
    declined = min(request.declines, 1)
    if request.kind == "operator_banned":
        return rows != declined
    if request.kind in BOT_DENIED:
        return rows != int(request.status == "kicked")
    return rows > (declined if request.kind in ADMIN_BANNED else 0)


def _person_rows(request: Request, rows: Counter, waits: bool) -> list[str]:
    """What one joiner's rows say that did not happen, or leave out."""
    found = []
    let_in = rows["admitted"] + rows["flagged"] + rows["approved"]
    if let_in != request.approvals:
        found.append(f"{let_in} admitted/flagged/approved rows, {request.approvals} approvals")
    if rows["banned"] != _banned_rows_due(request):
        found.append(f"{rows['banned']} banned rows, expected {_banned_rows_due(request)}")
    if _wrong_denials(request, rows["denied"]):
        found.append(f"{rows['denied']} denied rows, {request.declines} declines")
    decided = request.approvals or request.bans
    if not rows["held"] and (waits or (request.kind.startswith("held") and decided)):
        found.append("was held, no held row")
    # A restart can hold a request for a second cause, so those kinds have no upper bound.
    if rows["held"] > 1 and not request.kind.startswith("restart_"):
        found.append(f"{rows['held']} held rows")
    found += [f"{rows[a]} {a} rows, nobody did that" for a in NEVER_IN_RUN if rows[a]]
    return found


def log_mismatches(requests: list[Request], database: Database) -> list[str]:
    """One line per way the action log differs from what happened."""
    if all(action in CHAT_ACTIONS for _, _, action, _ in database.actions):
        return ["the action log holds no row about a person"]
    held = {(u, c) for u, c, status in database.profiles if status == "held"}
    held |= set(database.waiting)
    logged: dict[tuple[int | None, int | None], Counter] = {}
    for chat, subject, action, _ in database.actions:
        logged.setdefault((subject, chat), Counter())[action] += 1
    found = _misfiled_rows(requests, database)
    for r in requests:
        rows = logged.get((r.user, r.chat), Counter())
        if r.kind == "operator_banned":
            rows = rows + logged.get((r.user, None), Counter())
        waits = r.pending and (r.user, r.chat) in held
        found += [f"{r.kind} user {r.user} chat {r.chat}: {line}"
                  for line in _person_rows(r, rows, waits)]
    return found


def wrong_outcome(requests: list[Request]) -> list[str]:
    return [
        f"{r.kind} user {r.user} chat {r.chat}: "
        f"{'request still open' if r.pending else outcome(r)}, "
        f"expected {s.KINDS[r.kind].expected}"
        for r in requests
        if outcome(r) != s.KINDS[r.kind].expected
    ]


def invariants(
    requests: list[Request], database: Database, errors: list[str], unknown_calls: list[str]
) -> dict[str, list[str]]:
    """Each invariant with what broke it; an empty list is a pass."""
    gave_up = [
        f"{r.kind} user {r.user}: {list(r.problems)}"
        for r in requests if r.problems and s.KINDS[r.kind].expected == s.MEMBER
    ]
    return {
        "I1 no banned or must-deny account is a member": admitted_banned(requests),
        "I2 every join request ends in exactly one outcome": lost_or_twice(requests, database),
        "I3 no 5xx, no traceback, nobody legitimate gives up": errors + gave_up,
        "I4 every clean newcomer is a member, no admin action": clean_not_admitted(requests),
        "I5 database rows are consistent": database_problems(requests, database),
        "I6 every kind ends as EXPECTATIONS.md says": wrong_outcome(requests),
        "I7 the bot made no call the fake does not know": unknown_calls,
        "I8 the action log matches what happened": log_mismatches(requests, database),
    }


def spread(values: list[float]) -> str:
    """Median / 95th percentile / worst."""
    if not values:
        return "-"
    ordered = sorted(values)
    p95 = ordered[math.ceil(0.95 * len(ordered)) - 1]
    return f"{statistics.median(ordered):.0f} / {p95:.0f} / {ordered[-1]:.0f}"


def peak_per_second(moments: list[float]) -> int:
    return max(Counter(int(m) for m in moments).values(), default=0)


def kind_table(requests: list[Request]) -> list[str]:
    rows = ["| Kind | What | Expected | Requests | member | kicked | still open | declined |",
            "|---|---|---|---|---|---|---|---|"]
    for name, kind in s.KINDS.items():
        seen = Counter(outcome(r) for r in requests if r.kind == name)
        rows.append(
            f"| {name} | {kind.about} | {kind.expected} | {sum(seen.values())} | "
            + " | ".join(str(seen[o]) for o in (s.MEMBER, s.KICKED, s.HELD, s.DECLINED))
            + " |"
        )
    return rows


def report(requests: list[Request], results: dict[str, list[str]], facts: dict[str, str]) -> str:
    lines = ["# Load run", ""]
    lines += [f"- {name}: {value}" for name, value in facts.items()]
    lines += ["", "## Outcomes by kind", "", *kind_table(requests), "", "## Invariants", ""]
    for name, broken in results.items():
        lines.append(f"- {'PASS' if not broken else 'FAIL'} {name}" +
                     (f" ({len(broken)})" if broken else ""))
        lines += [f"    - {item}" for item in broken[:15]]
    return "\n".join(lines) + "\n"
