"""What the load run reads afterwards: Telegram's state, the database, logs and memory."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import asyncpg
import httpx

import stress_checks as checks


def bot_running(url: str) -> bool:
    return httpx.get(f"{url}/health", trust_env=False).json()["bot_running"]


def peak_memory_mb(pid: int) -> float:
    """Largest peak working set of the process and its children (Windows venv launcher)."""
    if sys.platform != "win32":
        return 0.0
    query = (
        f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid} OR ParentProcessId={pid}' "
        "| Measure-Object PeakWorkingSetSize -Maximum).Maximum"
    )
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", query], capture_output=True, text=True,
        timeout=60,
    )
    found = done.stdout.strip()
    return int(float(found)) / 1024 if found else 0.0  # the value is in KB


async def quiet(fake, seconds: float = 3.0, limit: float = 90.0) -> None:
    """Wait until the bot has made no call for a while: queued alerts are still going out."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    seen, since = -1, loop.time()
    while loop.time() - since < seconds and loop.time() < deadline:
        count = len(await asyncio.to_thread(fake.calls))
        if count != seen:
            seen, since = count, loop.time()
        await asyncio.sleep(0.5)


def _decision_calls(calls: list[dict]) -> dict[str, Counter]:
    """Per method, how many successful calls each (user, chat) got; and the refused ones."""
    counted: dict[str, Counter] = {}
    for call in calls:
        if call["method"] not in (
            "approveChatJoinRequest", "declineChatJoinRequest", "banChatMember"
        ):
            continue
        name = call["method"] if call["ok"] else f"refused {call['method']}"
        key = (call["params"]["user_id"], call["params"]["chat_id"])
        counted.setdefault(name, Counter())[key] += 1
    return counted


async def _read(url: str) -> checks.Database:
    conn = await asyncpg.connect(url.replace("+asyncpg", ""))
    try:
        profiles = await conn.fetch("select telegram_user_id, channel_id, status from profiles")
        bans = await conn.fetch(
            "select telegram_user_id, coalesce(channel_id, 0), fingerprint_hash "
            "from bans where status = 'active'"
        )
        waiting = await conn.fetch("select telegram_user_id, channel_id from waiting_people")
        actions = await conn.fetch(
            "select channel_id, subject_id, action, actor_kind from action_log order by id"
        )
    finally:
        await conn.close()
    return checks.Database(
        [tuple(r) for r in profiles], [tuple(r) for r in bans], [tuple(r) for r in waiting],
        [tuple(r) for r in actions],
    )


def collect(run, fake, url: str) -> tuple[list[checks.Request], checks.Database]:
    calls = _decision_calls(fake.calls())
    chats = run.net.chats
    pending = {chat: set(fake.pending_requests(chat)) for chat in chats}
    requests = []
    for joiner in run.joiners.values():
        chat = chats[joiner.spec.chat]
        if not joiner.user:
            continue
        key = (joiner.user, chat)
        requests.append(checks.Request(
            joiner.spec.kind, chat, joiner.user,
            fake.member(chat, joiner.user)["status"], joiner.user in pending[chat],
            calls.get("approveChatJoinRequest", Counter())[key],
            calls.get("declineChatJoinRequest", Counter())[key],
            calls.get("banChatMember", Counter())[key],
            tuple(joiner.problems),
        ))
    return requests, asyncio.run(_read(url))


def unknown(fake) -> list[str]:
    return [f"{c['method']}: {c['reason']}" for c in fake.unknown_calls()]


def _server_error(line: str) -> bool:
    if '"http_request"' not in line:
        return False
    try:
        return json.loads(line[line.index("{"):])["status"] >= 500
    except (ValueError, KeyError):
        return False


def _traceback_shape(lines: list[str], number: int) -> str:
    """The exception and the deepest app line of the traceback that starts at `number`.

    The app's formatter keeps a traceback on one line; uvicorn's spreads it over many.
    """
    block = lines[number]
    for line in lines[number + 1: number + 600]:
        if line.startswith(("INFO:", "ERROR:", "{", "20")):
            break
        block += " | " + line
    places = re.findall(r'singulr[\\/]+([\w\\/]+\.py)", line (\d+), in (\w+)', block)
    place = "{0}:{1} {2}".format(*places[-1]).replace("\\", "/") if places else "outside singulr"
    kinds = re.findall(r"\b((?:sqlalchemy|telegram|asyncpg|httpx)[\w.]*(?:Error|TimedOut))", block)
    return f"{kinds[-1] if kinds else 'exception'} at singulr/{place}"


def log_problems(work: Path) -> tuple[list[str], dict[str, str]]:
    """Tracebacks and 5xx lines as failures; other error lines are only counted."""
    failures: list[str] = []
    levels: Counter = Counter()
    shapes: Counter = Counter()
    shutdowns = 0
    for log in sorted(work.glob("app*.log")):
        lines = log.read_text("utf-8", errors="replace").splitlines()
        shutdowns += any("Application shutdown complete" in line for line in lines)
        for number, line in enumerate(lines):
            if "Traceback (most recent call last)" in line:
                shape = _traceback_shape(lines, number)
                shapes[shape] += 1
                failures.append(f"{log.name}:{number + 1} {shape}")
            elif _server_error(line):
                failures.append(f"{log.name}:{number + 1} {line[:300]}")
            found = re.search(r" (WARNING|ERROR|CRITICAL) (.{0,90})", line)
            if found:
                text = found.group(2).split(" | ")[0]
                levels[re.sub(r"-?\d+", "N", f"{found.group(1)} {text}")] += 1
    noted = "; ".join(f"{n}x {shape}" for shape, n in levels.most_common(8)) or "none"
    return failures, {
        "App runs that ended with a graceful shutdown": str(shutdowns),
        "Warnings and errors in the app log": noted,
        "Tracebacks by exception and place": "; ".join(
            f"{n}x {shape}" for shape, n in shapes.most_common(10)
        ) or "none",
    }
