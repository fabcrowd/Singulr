"""Measure the schema upgrade from the released code on a database of realistic size.

Starts its own Postgres 16 container and a detached checkout of the old commit, fills the
old schema, runs the current `init_db` twice, then starts the current app against it and
checks /health and one decision that rests on an old ban row. Removes what it created.
Writes cache/upgrade/report.md; exits 1 when a check fails.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests" / "e2e")]

import httpx  # noqa: E402

import actions as a  # noqa: E402
import harness  # noqa: E402
import upgrade_probe as probe  # noqa: E402
import upgrade_seed as old_data  # noqa: E402
from fake_telegram.client import FakeTelegramClient  # noqa: E402

OLD_COMMIT = "a63b74e"
DATABASE = "singulr_upgrade_e2e"


def docker(*args: str, env: dict | None = None) -> str:
    done = subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=True, env=env, timeout=600
    )
    return done.stdout.strip()


def start_postgres(name: str) -> str:
    """A throwaway Postgres 16; returns its asyncpg URL."""
    password = secrets.token_hex(16)
    # Passed through the environment so it never appears on a command line.
    env = os.environ | {"POSTGRES_PASSWORD": password}
    docker("run", "-d", "--name", name, "-e", "POSTGRES_PASSWORD", "-e",
           f"POSTGRES_DB={DATABASE}", "-p", "127.0.0.1::5432", "postgres:16", env=env)
    for _ in range(90):
        ready = subprocess.run(
            ["docker", "exec", name, "pg_isready", "-q", "-h", "127.0.0.1", "-U", "postgres"]
        )
        if ready.returncode == 0:
            break
        time.sleep(1)
    port = docker("port", name, "5432/tcp").splitlines()[0].rsplit(":", 1)[1]
    return f"postgresql://postgres:{password}@127.0.0.1:{port}/{DATABASE}"


def git(*args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True, timeout=120
    )
    return done.stdout.strip()


def step_rows(result: dict) -> list[tuple[str, float]]:
    """One row per statement that changes something; catalog queries are summed."""
    rows, reading = [], 0.0
    for statement, seconds in result["steps"]:
        if statement.lstrip().upper().startswith("SELECT"):
            reading += seconds
        else:
            rows.append((statement[:110], seconds))
    accounted = sum(s for _, s in rows) + reading
    rows.append(("catalog and backfill queries (SELECT)", reading))
    rows.append(("connect, commit and everything else", result["total"] - accounted))
    rows.append(("TOTAL init_db", result["total"]))
    return rows


def check_app(url: str, work: Path) -> dict[str, str]:
    """Start the current app on the upgraded data; health, then one old ban at work."""
    os.environ["E2E_DATABASE_URL"] = url.replace("postgresql://", "postgresql+asyncpg://")
    fake_server = harness.start_fake(work)
    fake = FakeTelegramClient(fake_server.url)
    server = None
    try:
        port = harness.free_port()
        env = harness.app_env(work, port=port, fake_url=fake_server.url)
        env["CHANNEL_ID"] = str(old_data.CHAT)
        started = time.monotonic()
        server = harness.Server(
            ["uvicorn", "singulr.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=work, env=env, log=work / "app.log", port=port,
        )
        app_url = f"http://127.0.0.1:{port}"
        server.wait_until(
            "health",
            lambda: httpx.get(f"{app_url}/health", trust_env=False).json()["bot_running"],
            timeout=600,
        )
        start = time.monotonic() - started
        health = httpx.get(f"{app_url}/health", trust_env=False).json()
        admin = fake.create_user("Morgan", username="morgan_boss", language_code="en")
        chat = fake.create_chat("supergroup", "Harbor Readers", owner_id=admin)
        assert chat == old_data.CHAT, chat
        fake.set_bot(chat, by_user_id=admin, rights=a.rights_for("supergroup"))
        community = a.Community(fake, "supergroup", "Harbor Readers", admin, chat)
        user = a.new_user(fake)
        link = a.ask_to_join(community, user)
        asked = time.monotonic()
        answer = a.precheck(link, a.Device(device_token=old_data.BANNED_BROWSER_TOKEN))
        seconds = time.monotonic() - asked
        status = fake.member(chat, user)["status"]
        return {
            "app start to healthy with the bot running": f"{start:.1f} s",
            "health": f"status={health['status']} db_ok={health['db_ok']}",
            "new account on an old ban's browser": f"precheck {answer.status_code} "
            f"{answer.json()} in {seconds * 1000:.0f} ms; Telegram status {status}",
            "_ok": str(health["db_ok"] and answer.json()["allowed"] is False
                       and status == "kicked"),
        }
    finally:
        if server is not None:
            server.stop()
        fake.close()
        fake_server.stop()


async def measure(url: str, old: Path, work: Path) -> tuple[dict, list]:
    os.environ["E2E_DATABASE_URL"] = url.replace("postgresql://", "postgresql+asyncpg://")
    env = harness.app_env(work, port=1, fake_url="http://127.0.0.1:9")
    made = await probe.init_db(old, work, env, "--samples")
    counts = await old_data.seed(url, made["samples"])
    before = await probe.schema(url)
    first, reads, writes = await probe.while_probing(url, probe.init_db(ROOT, work, env))
    after = await probe.schema(url)
    second, again_reads, again_writes = await probe.while_probing(
        url, probe.init_db(ROOT, work, env)
    )
    facts = {
        "Old code": f"{OLD_COMMIT}, its own init_db",
        "Rows": ", ".join(f"{k} {v}" for k, v in counts.items()),
        "Added by the upgrade": "; ".join(
            item.split(" file ")[0] for item in sorted(set(after) - set(before))
        ),
        "Removed by the upgrade": str(sorted(set(before) - set(after)) or "nothing"),
        "Second run changes the schema or rebuilds an index": str(
            await probe.schema(url) != after
        ),
    }
    for label, r, w in (("first", reads, writes), ("second", again_reads, again_writes)):
        facts[f"Longest wait during the {label} run, read / write (s)"] = ", ".join(
            f"{t} {r.get(t, 0):.2f} / {w.get(t, 0):.2f}" for t in probe.PROBED
        )
    return facts, [("first run", step_rows(first)), ("second run", step_rows(second))]


def report(facts: dict[str, str], tables: list) -> str:
    lines = ["# Schema upgrade at size", ""]
    lines += [f"- {k}: {v}" for k, v in facts.items() if not k.startswith("_")]
    for title, rows in tables:
        lines += ["", f"## Current init_db, {title}", "", "| Step | Seconds |", "|---|---|"]
        lines += [f"| {step.replace('|', '/')} | {seconds:.3f} |" for step, seconds in rows]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, help="where the old checkout is put")
    args = parser.parse_args()
    scratch = Path(tempfile.mkdtemp(prefix="singulr-upgrade-", dir=args.scratch)).resolve()
    old, work = scratch / "old", scratch / "work"
    work.mkdir()
    name = f"singulr-load-upgrade-{os.getpid()}"
    try:
        git("worktree", "add", "--detach", str(old), OLD_COMMIT)
        url = start_postgres(name)
        facts, tables = asyncio.run(measure(url, old, work))
        facts |= check_app(url, work)
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)
        if old.exists():
            git("worktree", "remove", "--force", str(old))
        shutil.rmtree(scratch, ignore_errors=True)
    out = ROOT / "cache" / "upgrade"
    out.mkdir(parents=True, exist_ok=True)
    text = report(facts, tables)
    (out / "report.md").write_text(text, encoding="utf-8")
    print(text)
    passed = facts["_ok"] == "True" and facts[
        "Second run changes the schema or rebuilds an index"
    ] == "False"
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
