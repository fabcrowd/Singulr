"""Load run: the real app on Postgres, the fake Telegram, hundreds of joiners at once.

Run through scripts/stress.ps1, which starts Postgres and sets STRESS_DATABASE_URL.
Exits 1 when an invariant breaks. Writes cache/stress/report.md.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests" / "e2e")]

import actions as a  # noqa: E402
import harness  # noqa: E402
import stress_checks as checks  # noqa: E402
import stress_observe as observe  # noqa: E402
import stress_scenario as s  # noqa: E402
from stress_admin import Admins, PatientClient  # noqa: E402
from stress_client import Joiner, Net  # noqa: E402

TITLES = ("Harbor Readers", "Orchard Club", "Summit Guild")
ADMINS = ("Morgan", "Riley", "Casey")
WEBDRIVER = a.OK_ENV | {"webdriver": True}


class App:
    """The real app as a child process, restartable on one port."""

    def __init__(self, work: Path, fake_url: str) -> None:
        self.work = work
        self.fake_url = fake_url
        self.port = harness.free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = None
        self.runs = 0
        self.peak_mb = 0.0

    def start(self, fake, **extra: str) -> None:
        self.runs += 1
        env = harness.app_env(self.work, port=self.port, fake_url=self.fake_url)
        env |= {"TRUSTED_PROXY_IPS": "127.0.0.1", "LOG_JSON": "true"} | extra
        polls = fake.polls()
        self.server = harness.Server(
            ["uvicorn", "singulr.main:app", "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=self.work, env=env, log=self.work / f"app{self.runs}.log", port=self.port,
        )
        self.server.wait_until("app health", lambda: observe.bot_running(self.url))
        self.server.wait_until("the bot's first getUpdates", lambda: fake.polls() > polls)

    def stop(self) -> None:
        if self.server is not None:
            self.peak_mb = max(self.peak_mb, observe.peak_memory_mb(self.server.process.pid))
            self.server.stop()
            self.server = None


class Run:
    def __init__(self, net: Net, admins: Admins, app: App, scale: float) -> None:
        self.net = net
        self.admins = admins
        self.app = app
        self.joiners = {
            (x.kind, x.chat, x.number): Joiner(x) for x in s.build(scale)
        }
        self.refused_again = [0, 0]  # refused, asked

    def of(self, *kinds: str) -> list[Joiner]:
        return [j for j in self.joiners.values() if j.spec.kind in kinds]

    def wave(self, name: str) -> list[Joiner]:
        return [j for j in self.joiners.values() if j.spec.wave == name]

    def prepare_device(self, joiner: Joiner) -> None:
        """Give an evader what it copies from the banned account."""
        spec = joiner.spec
        if spec.source is None:
            return
        banned = self.joiners[(spec.source[0], spec.source_chat, spec.source[1])].device
        fresh = a.Device()
        copies = {
            "same_token": replace(fresh, device_token=banned.device_token),
            "same_print_address": replace(
                fresh, visitor_id=banned.visitor_id, address=banned.address
            ),
            "same_print": replace(fresh, visitor_id=banned.visitor_id),
            "banned_elsewhere": banned,
        }
        joiner.device = copies.get(spec.kind, fresh)

    async def link_up(self, joiners: list[Joiner]) -> list[Joiner]:
        """Everyone asks at once and waits for the bot's link."""
        for joiner in joiners:
            self.prepare_device(joiner)
        await asyncio.gather(*(self.net.ask(j, self.name_of(j)) for j in joiners))
        linked = await asyncio.gather(*(self.net.wait_link(j) for j in joiners))
        return [j for j, ok in zip(joiners, linked, strict=True) if ok]

    def name_of(self, joiner: Joiner) -> str:
        return a.NOTED_NAME if joiner.spec.kind == "button_banned" else "Alex"

    async def one(self, joiner: Joiner, *, paced: bool) -> None:
        """Verify, then whatever the admin does about this person."""
        kind = joiner.spec.kind
        changes = {"env_flags": WEBDRIVER} if kind.startswith("held") else {}
        await self.net.verify(joiner, paced=paced, **changes)
        if kind == "button_banned":
            await self.admins.ban_button(joiner)
        elif kind == "telegram_banned":
            await self.admins.ban_in_telegram(joiner)
        elif kind.startswith("held_approve"):
            await self.admins.decide(joiner, "approve")
        elif kind.startswith("held_deny"):
            await self.admins.decide(joiner, "deny")

    async def together(self, joiners: list[Joiner], *, paced: bool) -> None:
        linked = await self.link_up(joiners)
        await asyncio.gather(*(self.one(j, paced=paced) for j in linked))

    async def operator_banned(self) -> None:
        async def one(joiner: Joiner) -> None:
            joiner.user = await self.net.create_user("Alex")
            await self.admins.operator_ban(joiner, harness.ADMIN_KEY)
            await self.net.ask(joiner)
            for _ in range(900):
                if joiner.user not in await self.pending(joiner.chat_id):
                    self.net.decided(joiner)
                    return
                await asyncio.sleep(0.2)

        await asyncio.gather(*(one(j) for j in self.of("operator_banned")))

    async def pending(self, chat_id: int) -> list[int]:
        return await self.net.control("GET", f"/chats/{chat_id}/join_requests")

    async def ask_again(self) -> None:
        banned = self.of("button_banned", "telegram_banned", "held_deny_first", "held_deny")
        for joiner in banned:
            refused = await asyncio.to_thread(self.admins.ask_again, joiner)
            self.refused_again[0] += refused
            self.refused_again[1] += 1

    async def restart(self, fake) -> str:
        """Stop and start the app with requests in every stage of their way."""
        linked = await self.link_up(self.of("restart_linked"))
        inflight = await self.link_up(self.of("restart_inflight"))
        await asyncio.gather(*(self.net.precheck(j) for j in linked + inflight))
        await asyncio.sleep(self.net.min_wait)
        submits = [asyncio.create_task(self.net.finish(j, paced=False)) for j in inflight]
        queued = self.of("restart_queued")
        await asyncio.gather(*(self.net.ask(j) for j in queued))
        unsent = sum(not task.done() for task in submits)
        stored = await asyncio.gather(
            *(self.net.control("GET", f"/chats/{j.user}/messages") for j in queued)
        )
        unanswered = sum(not messages for messages in stored)
        await asyncio.to_thread(self.app.stop)
        down = self.of("restart_down")
        await asyncio.gather(*(self.net.ask(j) for j in down))
        started = time.monotonic()
        await asyncio.to_thread(self.app.start, fake, MIN_VERIFY_ELAPSED_MS="0")
        back = time.monotonic() - started
        later = await asyncio.gather(*(self.net.wait_link(j) for j in queued + down))
        await asyncio.gather(*submits)
        await asyncio.gather(
            *(self.net.finish(j, paced=False) for j in linked),
            *(self.net.verify(j, paced=False)
              for j, ok in zip(queued + down, later, strict=True) if ok),
        )
        return (
            f"stop asked with {unsent} of {len(inflight)} submits unanswered, "
            f"{unanswered} of {len(queued)} new join requests without a link yet, "
            f"{len(linked)} links open, {len(down)} requests made while down; "
            f"app back after {back:.1f} s"
        )

    async def all_waves(self, fake) -> dict[str, str]:
        facts = {}
        stamps = [("start", time.monotonic())]
        await self.together(self.wave("first"), paced=True)
        stamps.append(("first wave (banned accounts, 3 s minimum)", time.monotonic()))
        facts["Restart"] = await self.restart(fake)
        stamps.append(("restart wave", time.monotonic()))
        main = [j for j in self.wave("main") if j.spec.kind != "operator_banned"]
        await asyncio.gather(self.together(main, paced=False), self.operator_banned())
        stamps.append(("main wave", time.monotonic()))
        # Every account that will be banned is banned now; they ask while others join.
        await asyncio.gather(self.together(self.wave("last"), paced=False), self.ask_again())
        stamps.append(("last wave", time.monotonic()))
        facts["Wave durations"] = ", ".join(
            f"{name} {end - begin:.0f} s"
            for (_, begin), (name, end) in zip(stamps, stamps[1:], strict=False)
        )
        return facts


def facts_of(run: Run, seconds: float, sizes: dict[str, int]) -> dict[str, str]:
    stats, joiners = run.net.stats, list(run.joiners.values())
    admin = run.admins.seconds
    return {
        "Joiners": f"{len(joiners)} across {s.CHATS} chats; by wave {sizes}; "
                   f"peak verifying at once {stats.peak_active}",
        "Server minimum verification time": "default 3000 ms for the first wave (app run 1), "
                                            "0 from the restart on (app run 2)",
        "Total time": f"{seconds:.0f} s",
        "Precheck ms (median / p95 / worst)": checks.spread(stats.precheck_ms),
        "Submit ms (median / p95 / worst)": checks.spread(stats.submit_ms),
        "Join request to link ms": checks.spread([j.link_ms for j in joiners if j.link_ms]),
        "Join request to decision ms": checks.spread(
            [j.decided_ms for j in joiners if j.decided_ms]
        ),
        "App requests answered": f"{len(stats.finished)}, peak "
                                 f"{checks.peak_per_second(stats.finished)} in one second",
        "429 answers": str(stats.limited),
        "5xx answers": str(len(stats.server_errors)),
        "Admin actions that did not work": f"{len(run.admins.failures)}"
        + "".join(f"; {failure[:160]}" for failure in run.admins.failures[:3]),
        "Connections refused or dropped (restart)": str(stats.broken_connections),
        "Banned accounts asking again": f"{run.refused_again[0]} of {run.refused_again[1]} "
                                        "refused by Telegram itself",
        "Admin action seconds (median / p95 / worst)": "; ".join(
            f"{name} x{len(v)}: {checks.spread(v)}" for name, v in admin.items()
        ),
    }


def install_communities(fake, app_url: str) -> list[a.Community]:
    """Three protected chats, each set up by its own admin through the bot's buttons."""
    communities = [
        a.install(fake, title=title, admin_name=admin, short=title.split()[0])
        for title, admin in zip(TITLES, ADMINS, strict=True)
    ]
    for community in communities:
        community.app_url = app_url
    return communities


def execute(args, work: Path) -> int:
    fake_server = harness.start_fake(work)
    fake = PatientClient(fake_server.url)
    app = App(work, fake_server.url)
    started = time.monotonic()
    try:
        app.start(fake)
        communities = install_communities(fake, app.url)

        async def drive():
            net = Net(fake_server.url, app.url, [c.invite for c in communities],
                      [c.protected for c in communities])
            run = Run(net, Admins(communities, net), app, args.scale)
            try:
                waves = await run.all_waves(fake)
                await observe.quiet(fake)
            finally:
                await net.close()
            return run, waves

        run, waves = asyncio.run(drive())
        app.stop()
        requests, database = observe.collect(run, fake, os.environ["E2E_DATABASE_URL"])
        errors, noted = observe.log_problems(work)
        errors += run.net.stats.server_errors + run.admins.failures
        results = checks.invariants(requests, database, errors, observe.unknown(fake))
        facts = facts_of(run, time.monotonic() - started, s.wave_sizes(s.build(args.scale)))
        facts |= waves | noted
        facts["App peak memory"] = f"{app.peak_mb:.0f} MB" if app.peak_mb else "not read"
        facts["Logs"] = str(work)
    finally:
        app.stop()
        fake.close()
        fake_server.stop()
    text = checks.report(requests, results, facts)
    (work.parent / "report.md").write_text(text, encoding="utf-8")
    (work / "report.md").write_text(text, encoding="utf-8")
    print(text)
    return 1 if any(results.values()) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scale", type=float, default=1.0, help="share of the joiners to run")
    args = parser.parse_args()
    url = os.environ.get("STRESS_DATABASE_URL")
    if not url:
        print("STRESS_DATABASE_URL is not set; run scripts/stress.ps1")
        return 2
    os.environ["E2E_DATABASE_URL"] = url
    work = ROOT / "cache" / "stress" / datetime.now().strftime("run-%Y%m%d-%H%M%S")
    work.mkdir(parents=True)
    return execute(args, work)


if __name__ == "__main__":
    sys.exit(main())
