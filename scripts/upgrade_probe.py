"""Child processes and the lock probe of the upgrade measurement."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import asyncpg

# Runs in a child: `init_db` of whichever checkout PYTHONPATH names, every statement timed.
TIMED_INIT = """
import asyncio, json, pathlib, sys, time
from sqlalchemy import event
import singulr
from singulr import db

steps = []

def before(conn, cursor, statement, parameters, context, executemany):
    context._started = time.perf_counter()

def after(conn, cursor, statement, parameters, context, executemany):
    steps.append([" ".join(statement.split()), time.perf_counter() - context._started])

event.listen(db.engine.sync_engine, "before_cursor_execute", before)
event.listen(db.engine.sync_engine, "after_cursor_execute", after)

async def main():
    started = time.perf_counter()
    await db.init_db()
    total = time.perf_counter() - started
    await db.engine.dispose()
    samples = []
    if "--samples" in sys.argv:
        import random
        from singulr.config import VERIFICATION_SENTENCE
        from singulr.services.keystroke import build_keystroke_profile
        for seed in range(200):
            rng, down, events = random.Random(seed), 0.0, []
            for key in VERIFICATION_SENTENCE:
                events.append({"key": key, "down": round(down, 1), "up": round(down + 80, 1),
                               "flight": 60.0})
                down += rng.lognormvariate(5.0, 0.4)
            samples.append(build_keystroke_profile(events, "desktop"))
    code = str(pathlib.Path(singulr.__file__).resolve().parents[1])
    print("RESULT " + json.dumps(
        {"total": total, "steps": steps, "samples": samples, "code": code}))

asyncio.run(main())
"""

PROBED = ("profiles", "bans", "ip_sessions", "tokens")


async def init_db(code: Path, workdir: Path, env: dict[str, str], *args: str) -> dict:
    env = env | {"PYTHONPATH": str(code)}
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", TIMED_INIT, *args, cwd=workdir, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(child.communicate(), 900)
    text = out.decode("utf-8", errors="replace")
    if child.returncode or "RESULT " not in text:
        raise RuntimeError(f"init_db of {code} failed:\n{err.decode(errors='replace')[-3000:]}")
    result = json.loads(text.split("RESULT ", 1)[1])
    if os.path.normcase(result["code"]) != os.path.normcase(str(code)):
        raise RuntimeError(f"ran {result['code']}, not {code}")
    return result


async def _probe(url: str, table: str, statement: str, worst: dict, done: asyncio.Event):
    conn = await asyncpg.connect(url)
    try:
        while not done.is_set():
            started = time.perf_counter()
            await conn.execute(statement)
            waited = time.perf_counter() - started
            worst[table] = max(worst.get(table, 0.0), waited)
            await asyncio.sleep(0.01)
    finally:
        await conn.close()


async def while_probing(url: str, work):
    """Await `work` while other sessions read and write the big tables.

    Returns its result with the longest wait of a read and of a write per table.
    """
    done = asyncio.Event()
    reads: dict[str, float] = {}
    writes: dict[str, float] = {}
    probes = []
    for table in PROBED:
        key = "token" if table == "tokens" else "id"
        probes.append(asyncio.create_task(
            _probe(url, table, f"SELECT 1 FROM {table} LIMIT 1", reads, done)
        ))
        # Matches no row, yet takes the lock every write takes.
        nothing = "''" if key == "token" else "-1"
        probes.append(asyncio.create_task(_probe(
            url, table, f"DELETE FROM {table} WHERE {key} = {nothing}", writes, done
        )))
    await asyncio.sleep(0.5)
    try:
        result = await work
    finally:
        done.set()
        await asyncio.gather(*probes)
    return result, reads, writes


async def schema(url: str) -> list[str]:
    """Columns, indexes (with their files, so a rebuild shows) and constraints."""
    conn = await asyncpg.connect(url)
    try:
        rows = await conn.fetch(
            "SELECT table_name || '.' || column_name || ' ' || data_type AS item "
            "FROM information_schema.columns WHERE table_schema = 'public' "
            "UNION ALL SELECT c.relname || ' file ' || c.relfilenode || ' ' || "
            "pg_get_indexdef(i.indexrelid) FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' "
            "UNION ALL SELECT conname || ' ' || pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE connamespace = 'public'::regnamespace"
        )
        return sorted(r["item"] for r in rows)
    finally:
        await conn.close()
