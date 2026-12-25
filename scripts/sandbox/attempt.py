"""One attempt to get in, judged against the rules."""

from __future__ import annotations

from scripts.sandbox import people
from scripts.sandbox.app import App
from scripts.sandbox.community import Community
from scripts.sandbox.expected import expected_for, rules_for


class Run:
    """What the scenarios share."""

    def __init__(self, community: Community, app: App, accounts, browsers) -> None:
        self.community, self.app, self.accounts, self.browsers = community, app, accounts, browsers
        self.results = community.results

    def person(self, label: str, first_name: str, **kwargs) -> people.Person:
        account = self.accounts.get(label, first_name)
        return people.Person(label, account, people.persona_for(label, first_name), **kwargs)


def request_link(run: Run, person: people.Person, name: str) -> str | None:
    """Join request up to the bot's message; a missing link is a failed step."""
    said = people.ask_to_join(run.community, person)
    if said != "request sent":
        run.results.step(name, "request sent", said)
        return None
    link = people.link_from_bot(run.community, person)
    if not link and not run.app.state.get("public_host"):
        link = people.switch_host(run.community, run.app, person)
    if not link:
        run.results.step(name, "verify link", "no link from the bot")
    return link


def judge(run: Run, person: people.Person, name: str, *, replayed: bool = False,
          expect: str | None = None) -> str:
    """Work out what should have happened from what the browser sent, and record both."""
    community, user = run.community, person.account.user_id
    rules = rules_for(community.ledger, user, person.seen, replayed=replayed)
    expected = expect or expected_for(rules)
    actual = community.wait_outcome(user, expected)
    told = people.last_told(community, person)
    detail = (
        f"rules {rules or 'none'}; page {person.visit.shown if person.visit else 'not opened'}; "
        f"joiner last told: {told[:160]!r}; admin: {community.cards_text(user)[:300]!r}"
    )
    run.results.step(
        name, expected, actual, detail=detail, to_bot=person.to_bot,
        to_decision=person.to_decision,
    )
    if actual.startswith("ADMIT"):
        community.ledger.members[user] = person.seen
    elif actual == "DENY":
        community.ledger.ban(user, person.seen)
    return actual


def come_in(run: Run, person: people.Person, name: str, *, address: str | None = None,
            block_script: bool = False, expect: str | None = None) -> str:
    """The whole journey of one person with a new browser context."""
    run.community.check_time()
    link = request_link(run, person, name)
    if not link:
        return "NONE"
    people.open_browser(run.browsers, person, link, address)
    people.verify(run.community, person, link, block_script=block_script)
    return judge(run, person, name, expect=expect)
