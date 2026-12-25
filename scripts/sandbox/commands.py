"""setup, run and teardown."""

from __future__ import annotations

from contextlib import contextmanager
from functools import partial

from playwright.sync_api import sync_playwright

from scripts.sandbox import app as apps
from scripts.sandbox import attempt, bans, burst, guard, install, ladder, people
from scripts.sandbox.community import Community, OutOfTime
from scripts.sandbox.results import Results
from scripts.sandbox.state import load_state, save_state
from scripts.sandbox.tg import Accounts, Loop, NoMoreAccounts


@contextmanager
def _session(results: Results):
    state = load_state()
    accounts = Accounts(Loop(), state, results, partial(save_state, state))
    try:
        yield state, accounts
    finally:
        accounts.close()
        save_state(state)


def setup() -> int:
    """Idempotent: admin account, sandbox bot, app, protected group."""
    results = Results.load()
    with _session(results) as (state, accounts):
        admin = accounts.get("admin", "Morgan")
        env = guard.read_env(guard.APP_ENV)
        state.setdefault("port", apps.harness.free_port())
        if not env.get("BOT_TOKEN"):
            username, token = install.create_bot(admin, results)
            state["bot_username"] = username
            apps.write_env(token, state["port"], apps.HOSTS[0])
            save_state(state)
        with apps.running(state, partial(save_state, state)):
            if not state.get("invite"):
                install.ensure_group(admin, state, results, "Harbor Readers")
                save_state(state)
    guard.say(f"setup done: bot @{state['bot_username']}, port {state['port']}")
    return 0


def _fresh_chat(state: dict, app: apps.App, admin, results: Results, title: str) -> None:
    """An empty database and a new group, so that every account is new to the bot."""
    app.stop()
    apps.DATABASE.unlink(missing_ok=True)
    app.start()
    install.ensure_group(admin, state, results, title)
    app.save()


def _phase(run, *scenarios) -> None:
    for scenario in scenarios:
        try:
            scenario(run)
        except (OutOfTime, NoMoreAccounts) as exc:
            run.results.note(f"stopped early: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 - the report must still be written
            run.results.note(f"{scenario.__name__} failed: {type(exc).__name__}: {exc}")


def _ladder_and_controls(run) -> None:
    banned = bans.ban_three(run, bans.join_all(run))
    ladder.controls(run, banned)
    ladder.climb(run, banned)


def run() -> int:
    if not guard.read_env(guard.APP_ENV).get("BOT_TOKEN"):
        guard.say("run setup first")
        return 1
    # Straight after setup the report keeps setup's install messages; a rerun starts clean.
    fresh = load_state().get("group_used") is False
    results = Results.load() if fresh else Results()
    with _session(results) as (state, accounts), sync_playwright() as playwright:
        admin = accounts.get("admin", "Morgan")
        browsers = people.Browsers(playwright)
        save = partial(save_state, state)
        with apps.running(state, save) as app:
            if state.get("group_used") is not False:
                _fresh_chat(state, app, admin, results, "Harbor Readers")
            state["group_used"] = True
            community = Community(admin, state, results)
            deadline = community.deadline
            context = attempt.Run(community, app, accounts, browsers)
            _phase(context, _ladder_and_controls)
            try:
                _fresh_chat(state, app, admin, results, "Harbor Burst")
                state["group_used"] = True
                second = Community(admin, state, results)
                second.deadline = deadline
                context = attempt.Run(second, app, accounts, browsers)
                _phase(context, burst.burst, burst.restart_while_pending)
            finally:
                browsers.close()
        results.note(f"test accounts in use: {len(state['accounts'])}")
    return 0


def teardown() -> int:
    state = load_state()
    stopped = apps.stop_leftover(state)
    state.pop("app_pid", None)
    save_state(state)
    guard.say("stopped the leftover app" if stopped else "no app of this driver is running")
    return 0
