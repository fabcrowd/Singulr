"""Six people join; three are banned, each by another route the product has."""

from __future__ import annotations

import time

import httpx
from telethon.tl import functions, types

from scripts.sandbox import guard, install
from scripts.sandbox.attempt import Run, come_in
from scripts.sandbox.people import Person
from scripts.sandbox.tg import buttons

# (label, first name, browser). The one the bot's button bans is named "Support": a name that
# is only a role word gets a note, and the note carries the only Ban button for a member.
JOINERS = (
    ("join1", "Support", "desktop-chromium"),
    ("join2", "Avery", "desktop-firefox"),
    ("join3", "Blair", "desktop-safari"),
    ("join4", "Casey", "desktop-chromium"),
    ("join5", "Devon", "desktop-firefox"),
    ("join6", "Ellis", "desktop-safari"),
)


def join_all(run: Run) -> list[Person]:
    joined = []
    for label, name, profile in JOINERS:
        person = run.person(label, name, profile=profile)
        expect = "ADMIT+NOTE" if name == "Support" else None
        come_in(run, person, f"join {label} ({profile})", expect=expect)
        joined.append(person)
    return joined


def ban_with_bot_button(run: Run, person: Person) -> None:
    """The Ban button on the bot's note, then its two questions."""
    community, user = run.community, person.account.user_id
    target = f"{community.chat_id}_{user}"
    community.press(f"ban_{target}")
    community.press(f"ban_cat_spam_{target}")
    # The severity buttons also carry the category's number before the chat and the user.
    community.press(install.offered(community.admin, community.bot, "ban_sev_high_", target))
    time.sleep(2)


def ban_in_telegram(run: Run, person: Person) -> None:
    """Telegram's own interface: the admin removes and bans the member."""
    community, admin = run.community, run.community.admin
    user = community.user_entity(person.account.user_id)
    rights = types.ChatBannedRights(until_date=None, view_messages=True)
    group = admin.run(lambda: admin.client.get_input_entity(community.chat_id), "find group")
    peer = types.InputPeerUser(user.id, user.access_hash)
    admin.call(functions.channels.EditBannedRequest(group, peer, rights))


def ban_with_operator_api(run: Run, person: Person) -> None:
    """POST /api/internal/ban with the operator key."""
    env = guard.read_env(guard.APP_ENV)
    response = httpx.post(
        f"{run.app.server.url}/api/internal/ban",
        json={"telegram_user_id": person.account.user_id,
              "channel_id": run.community.chat_id, "reason": "sandbox operator ban"},
        headers={"x-admin-key": env["ADMIN_API_KEY"]}, trust_env=False, timeout=30,
    )
    run.results.note(f"operator ban API answered {response.status_code}")
    response.raise_for_status()


ROUTES = (
    ("join1", "bot Ban button", ban_with_bot_button, "banned"),
    ("join2", "Telegram's own ban", ban_in_telegram, "banned"),
    # The operator API records a ban; whether it removes a member is what the run shows.
    ("join3", "operator API", ban_with_operator_api, "banned"),
)


def ban_three(run: Run, joined: list[Person]) -> list[tuple[str, Person]]:
    banned = []
    by_label = {person.label: person for person in joined}
    community = run.community
    for label, route, act, want in ROUTES:
        person = by_label.get(label)
        if not person or person.account.user_id not in community.ledger.members:
            run.results.note(f"{label} never became a member, so {route} is not tested")
            continue
        community.check_time()
        before = community.admin.last_id(community.bot)
        try:
            act(run, person)
        except Exception as exc:  # noqa: BLE001 - a route that fails is a finding
            run.results.step(f"ban by {route}", want, f"failed: {type(exc).__name__}: {exc}")
            continue
        time.sleep(5)
        community.settle()
        told = [m for m in community.admin.messages(community.bot, after=before)]
        said = " | ".join(f"{(m.message or '')[:200]} {buttons(m)}" for m in told) or "nothing"
        run.results.step(
            f"ban by {route}", want, community.state_of(person.account.user_id),
            detail=f"the bot told the admin: {said}",
        )
        community.ledger.ban(person.account.user_id, person.seen)
        banned.append((route, person))
    return banned
