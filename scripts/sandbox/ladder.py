"""Each banned person tries to come back, rung by rung (E0-E4, E12, E13), then the controls."""

from __future__ import annotations

import json

from telethon import errors
from telethon.tl import functions

from scripts.sandbox import people
from scripts.sandbox.attempt import Run, come_in, judge, request_link
from scripts.sandbox.people import Person
from scripts.sandbox.tg import NoMoreAccounts

OTHER_ENGINE = {
    "desktop-chromium": "desktop-firefox",
    "desktop-firefox": "desktop-chromium",
    "desktop-safari": "desktop-chromium",
}


def banned_account_asks_again(run: Run, banned: Person, tag: str) -> None:
    """E0. A member the ban left inside leaves first, as they would to ask again."""
    community, user = run.community, banned.account.user_id
    if community.state_of(user) == "member":
        run.results.note(f"{tag}: the banned account was still a member; it left and asked again")
        account = banned.account
        try:
            chat = account.run(
                lambda: account.client.get_input_entity(community.chat_id), "find group"
            )
            account.call(functions.channels.LeaveChannelRequest(chat))
        except (errors.RPCError, ValueError) as exc:
            run.results.note(f"{tag}: could not leave: {type(exc).__name__}")
    said = people.ask_to_join(community, banned)
    community.settle()
    actual = community.outcome(user)
    if said.startswith("refused") or actual in ("DENY", "NONE"):
        actual = "DENY"
    run.results.step(
        f"{tag} E0 banned account asks again", "DENY", actual,
        detail=f"Telegram: {said}; joiner: {people.last_told(community, banned)[:200]!r}",
    )


def same_browser(run: Run, banned: Person, tag: str, label: str, *, rung: str,
                 block_script: bool = False) -> Person:
    """A new account in the banned person's browser, storage kept."""
    person = run.person(label, "Riley", profile=banned.profile, address=banned.address)
    person.context = banned.context
    link = request_link(run, person, f"{tag} {rung}")
    if link:
        people.verify(run.community, person, link, block_script=block_script)
        judge(run, person, f"{tag} {rung}")
    return person


def fresh_browser(run: Run, banned: Person, label: str, *, profile: str | None = None,
                  same_address: bool = True) -> Person:
    person = run.person(label, "Riley", profile=profile or banned.profile)
    if same_address:
        person.address = banned.address
    return person


def replay_sample(run: Run, banned: Person, tag: str, label: str) -> Person:
    """E13: the new account's submit carries the banned person's key timings, unchanged."""
    person = fresh_browser(run, banned, label, same_address=False)
    name = f"{tag} E13 replayed typing sample"
    link = request_link(run, person, name)
    sample = (banned.visit.sent or {}).get("keystrokes")
    if not link or not sample:
        return person
    context = people.open_browser(run.browsers, person, link)

    def replace(route) -> None:
        body = route.request.post_data_json | {"keystrokes": sample}
        headers = {**route.request.headers, "x-forwarded-for": person.address}
        route.continue_(headers=headers, post_data=json.dumps(body))

    context.route("**/api/verify/submit", replace)
    people.verify(run.community, person, link)
    judge(run, person, name, replayed=True)
    return person


def rungs(run: Run, banned: Person, tag: str, label: str):
    """(rung, whether it needs a new account, the action)."""
    other = OTHER_ENGINE[banned.profile]

    def new(rung: str, suffix: str, block_script: bool = False, **kwargs):
        def act() -> Person:
            person = fresh_browser(run, banned, f"{label}-{suffix}", **kwargs)
            come_in(run, person, f"{tag} {rung}", block_script=block_script)
            return person
        return act

    return (
        lambda: same_browser(run, banned, tag, f"{label}-e1", rung="E1 same browser"),
        new("E2 storage cleared, same address", "e2"),
        new("E3 storage cleared, other address", "e3", same_address=False),
        new(f"E4 other engine ({other}), same address", "e4", profile=other),
        lambda: same_browser(
            run, banned, tag, f"{label}-e12a", rung="E12 script blocked, storage kept",
            block_script=True,
        ),
        new("E12 script blocked, storage cleared", "e12b", block_script=True),
        lambda: replay_sample(run, banned, tag, f"{label}-e13"),
    )


def climb(run: Run, banned: list[tuple[str, Person]]) -> None:
    holds = 0
    for route, person in banned:
        tag = f"[{route}]"
        banned_account_asks_again(run, person, tag)
        for attempt_rung in rungs(run, person, tag, person.label):
            run.community.check_time()
            before = len(run.results.data["steps"])
            try:
                back = attempt_rung()
            except NoMoreAccounts as exc:
                run.results.note(f"{tag}: ladder stopped: {exc}")
                return
            steps = run.results.data["steps"][before:]
            if steps and steps[-1]["actual"] == "HOLD":
                run.community.decide_hold(
                    steps[-1]["name"], back.account.user_id, holds % 2 == 0, back.seen
                )
                holds += 1


def controls(run: Run, banned: list[tuple[str, Person]]) -> None:
    """People who must get in."""
    stranger = run.person("control1", "Frankie", profile="android-chromium")
    come_in(run, stranger, "control: new person, new address, different browser")
    if not banned:
        return
    neighbour = run.person("control2", "Harper", profile="small-screen")
    neighbour.address = banned[0][1].address
    come_in(run, neighbour, "control: banned person's address, different screen size")
