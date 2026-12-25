"""Ten people at once, then a restart while three requests are open.

It runs in a chat and database of its own, so the accounts of the ladder are new to the bot.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from playwright.sync_api import sync_playwright

from scripts.sandbox import people
from scripts.sandbox.attempt import Run, judge, request_link

BURST = 10
PENDING = 3
ENGINES = ("desktop-chromium", "desktop-firefox", "desktop-safari", "android-chromium")


def _crowd(run: Run, count: int, start: int) -> list[people.Person]:
    """Accounts that already exist, under new browsers and addresses."""
    labels = sorted(run.accounts.state["accounts"])
    labels = [label for label in labels if label != "admin"][start:start + count]
    return [
        run.person(label, "Guest", profile=ENGINES[i % len(ENGINES)])
        for i, label in enumerate(labels)
    ]


def _verify_in_thread(run: Run, person: people.Person, link: str) -> str:
    with sync_playwright() as playwright:
        browsers = people.Browsers(playwright)
        try:
            people.open_browser(browsers, person, link)
            return people.verify(run.community, person, link)
        finally:
            browsers.close()


def burst(run: Run) -> None:
    crowd = _crowd(run, BURST, 0)
    if len(crowd) < BURST:
        run.results.note(f"the burst has only {len(crowd)} accounts")
    if not crowd:
        return
    asked = [(person, people.ask_to_join(run.community, person)) for person in crowd]
    linked = [(p, people.link_from_bot(run.community, p)) for p, said in asked
              if said == "request sent"]
    if not run.app.state.get("public_host") and not any(link for _, link in linked):
        linked[0] = (linked[0][0], people.switch_host(run.community, run.app, linked[0][0]))
    for person, said in asked:
        if said != "request sent":
            run.results.step(f"burst {person.label}", "request sent", said)
    for person, link in linked:
        if not link:
            run.results.step(f"burst {person.label}", "verify link", "no link from the bot")
    ready = [(person, link) for person, link in linked if link]
    with ThreadPoolExecutor(max_workers=max(len(ready), 1)) as pool:
        list(pool.map(lambda pair: _verify_in_thread(run, *pair), ready))
    run.community.settle(quiet=8)
    for person, _ in ready:
        judge(run, person, f"burst {person.label}", expect="ADMIT")


def restart_while_pending(run: Run) -> None:
    """Two requests answered before the restart, one made while the app is down."""
    crowd = _crowd(run, PENDING, BURST)
    if not crowd:
        run.results.note("no accounts left for the restart test")
        return
    before, during = crowd[:-1], crowd[-1]
    linked = [(p, request_link(run, p, f"restart {p.label}")) for p in before]
    run.app.stop()
    said = people.ask_to_join(run.community, during)
    run.app.start()
    if said == "request sent":
        linked.append((during, people.link_from_bot(run.community, during)))
    else:
        run.results.step("restart: request while the app is down", "request sent", said)
    for person, link in linked:
        when = "made while down" if person is during else "open across the restart"
        name = f"restart {person.label} ({when})"
        if not link:
            run.results.step(name, "verify link", "no link from the bot")
            continue
        people.open_browser(run.browsers, person, link)
        people.verify(run.community, person, link)
        judge(run, person, name, expect="ADMIT")
