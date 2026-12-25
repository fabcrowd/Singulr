"""Speed benchmark for the join-check decision. A measuring instrument, not a gate.

Seeds a database, times `check_known_bad` for four kinds of joiner and the
precheck/submit HTTP path, and reports the slowest SQL statements. SQLite always
runs; Postgres runs too when BENCH_DATABASE_URL is set (see bench.ps1). No
Telegram, no network, no `.env`. No application code changes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import random
import re
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

SEED = 20261224
CHANNEL = -1001000000001
OTHER_CHANNELS = [-1002000000000 - n for n in range(1, 51)]
PEER_IP = "127.0.0.1"
CHUNK = 5000
KINDS = {
    "a_clean_newcomer": "(a) clean newcomer",
    "b_shared_fingerprint": "(b) shared phone fingerprint of a ban",
    "c_banned_address": "(c) recent ban's address, typing profile",
    "d_member_device_token": "(d) member's device token",
}
HTTP = {"precheck": "HTTP precheck", "submit": "HTTP submit"}


def configure_environment(database_url: str) -> None:
    """Point the app at the scratch database and keep `.env` and ambient settings out."""
    os.environ["SINGULR_ENV_FILE"] = ""
    from singulr.config import Settings, get_settings

    names = {name.upper() for name in Settings.model_fields}
    for key in list(os.environ):
        if key.upper() in names:
            del os.environ[key]
    os.environ.update(
        DATABASE_URL=database_url,
        CHANNEL_ID=str(CHANNEL),
        TRUSTED_PROXY_IPS=PEER_IP,
        PUBLIC_BASE_URL="https://verify.invalid",
        # The load posts precheck and submit back to back.
        MIN_VERIFY_ELAPSED_MS="0",
    )
    get_settings.cache_clear()


def percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def timing_summary(times: list[float]) -> dict:
    return {
        "median_ms": round(statistics.median(times), 3),
        "p95_ms": round(percentile(times, 0.95), 3),
        "max_ms": round(max(times), 3),
        "calls": len(times),
    }


# --- typing ---------------------------------------------------------------


def keystrokes(rng: random.Random, device_type: str, length: int) -> list[dict]:
    """Plausible timings: a sentence-shaped pattern, a personal speed and noise."""
    speed = rng.lognormvariate(0, 0.25)
    events = []
    down = 0.0
    for index in range(length):
        pattern = 120 + 90 * ((index * 7) % 11) / 10
        gap = 0.0 if index == 0 else pattern * speed * rng.lognormvariate(0, 0.3)
        down += gap
        if device_type == "mobile":
            stamp = round(down, 1)
            events.append({"key": "input", "down": stamp, "up": stamp, "flight": round(gap, 1)})
        else:
            hold = rng.uniform(60, 130)
            events.append(
                {
                    "key": "a",
                    "down": round(down, 1),
                    "up": round(down + hold, 1),
                    "flight": round(max(0.0, gap - hold), 1),
                }
            )
    return events


def capture_method(device_type: str) -> str:
    return "input_timing" if device_type == "mobile" else "key_events"


def typing_profile(rng: random.Random, device_type: str) -> dict:
    from singulr.config import VERIFICATION_SENTENCE
    from singulr.services.keystroke import build_keystroke_profile

    events = keystrokes(rng, device_type, len(VERIFICATION_SENTENCE))
    return build_keystroke_profile(events, device_type, capture_method=capture_method(device_type))


# --- seeding --------------------------------------------------------------


async def bulk(model, rows: list[dict]) -> None:
    from sqlalchemy import insert

    from singulr.db import SessionLocal

    async with SessionLocal() as session:
        for start in range(0, len(rows), CHUNK):
            await session.execute(insert(model), rows[start : start + CHUNK])
        await session.commit()


def pattern_rows(profile_rows: list[dict], now: datetime) -> list[dict]:
    """The timing patterns a week of joins leaves, for the copy check to read."""
    from singulr.config import VERIFICATION_SENTENCE
    from singulr.services.copy_match import pattern_from_events

    # Its own generator, so the rest of the seed stays the one earlier results used.
    rng = random.Random(SEED + 1)
    rows = []
    for profile in profile_rows:
        if profile["created_at"] < now - timedelta(days=7):
            continue
        events = keystrokes(rng, profile["device_type"], len(VERIFICATION_SENTENCE))
        pattern = pattern_from_events(events)
        rows.append(
            {
                "channel_id": profile["channel_id"],
                "telegram_user_id": profile["telegram_user_id"],
                "created_at": profile["created_at"],
                "down_gaps": pattern.down,
                "client_gaps": pattern.client,
            }
        )
    return rows


async def seed(profiles: int, bans: int, sessions: int) -> dict:
    """Fill the database; return the facts the scenarios are built from."""
    from sqlalchemy import text

    from singulr.db import SessionLocal, engine, init_db
    from singulr.models import Ban, Identity, IPSession, Profile, TypingPattern
    from singulr.services.channel_policy import upsert_channel_security_settings
    from singulr.services.hashing import hash_device_token, hash_fingerprint, hash_ip

    rng = random.Random(SEED)
    now = datetime.now(UTC)
    await init_db()
    async with SessionLocal() as session:
        row = await upsert_channel_security_settings(
            session,
            channel_id=CHANNEL,
            preset="balanced",
            evasion_mode="high_only",
            admin_ops_chat_id=None,
        )
        row.wizard_completed_at = now
        await session.commit()

    addresses = [hash_ip(f"seed-address-{n}") for n in range(max(10, sessions // 10))]
    shared = [hash_fingerprint(f"phone-model-{n}") for n in range(200)]
    statuses = ["approved"] * 90 + ["held"] * 5 + ["banned"] * 5
    profile_rows, identity_rows = [], []
    for n in range(profiles):
        device_type = "mobile" if rng.random() < 0.6 else "desktop"
        # 30% of all profiles share a phone model: half of the 60% on mobile.
        uses_shared = device_type == "mobile" and rng.random() < 0.5
        identity = str(uuid.UUID(int=rng.getrandbits(128), version=4))
        identity_rows.append({"id": identity})
        profile_rows.append(
            {
                "telegram_user_id": 1_000_000 + n,
                "channel_id": CHANNEL,
                "identity_id": identity,
                "fingerprint_hash": rng.choice(shared)
                if uses_shared
                else hash_fingerprint(f"seed-device-{n}"),
                "device_token_hash": hash_device_token(f"seed-device-token-{n:012d}"),
                "keystroke_profile": typing_profile(rng, device_type),
                "device_type": device_type,
                "ip_hash": rng.choice(addresses),
                "status": statuses[(n * 37) % 100] if profiles >= 100 else statuses[n % 100],
                "created_at": now - timedelta(seconds=rng.uniform(0, 180 * 86400)),
            }
        )
    banned = [p for p in profile_rows if p["status"] == "banned"]
    if not banned:
        banned = profile_rows[-max(1, profiles // 20) :]
        for profile in banned:
            profile["status"] = "banned"
    # (b) needs at least one ban of this chat on a shared phone fingerprint.
    banned[0]["fingerprint_hash"] = shared[0]
    banned[0]["device_type"] = "mobile"
    banned[0]["keystroke_profile"] = typing_profile(rng, "mobile")

    own_count = bans // 2
    ban_rows = []
    for n in range(bans):
        own = n < own_count
        profile = banned[n] if own and n < len(banned) else None
        age = rng.uniform(0, 180 * 86400)
        if own and n < max(1, own_count // 20):
            age = rng.uniform(0, 3 * 86400)
        ban_rows.append(
            {
                "telegram_user_id": profile["telegram_user_id"] if profile else 5_000_000 + n,
                "channel_id": CHANNEL if own else rng.choice(OTHER_CHANNELS),
                "shared": True,
                "fingerprint_hash": profile["fingerprint_hash"]
                if profile
                else hash_fingerprint(f"banned-device-{n}"),
                "device_token_hash": profile["device_token_hash"]
                if profile
                else hash_device_token(f"banned-device-token-{n:012d}"),
                "ip_hash": profile["ip_hash"] if profile else rng.choice(addresses),
                "reason": "benchmark",
                "status": "active",
                "banned_at": now - timedelta(seconds=age),
            }
        )

    actions = ["opened"] * 45 + ["approve"] * 45 + ["pending"] * 6 + ["block"] * 4
    session_rows = []
    for _ in range(sessions):
        profile = rng.choice(profile_rows)
        session_rows.append(
            {
                "ip_hash": rng.choice(addresses),
                "telegram_user_id": profile["telegram_user_id"],
                "channel_id": CHANNEL if rng.random() < 0.5 else rng.choice(OTHER_CHANNELS),
                "action": rng.choice(actions),
                "fingerprint_hash": profile["fingerprint_hash"],
                "shared": rng.random() < 0.8,
                "timestamp": now - timedelta(seconds=rng.uniform(0, 30 * 86400)),
            }
        )

    await bulk(Identity, identity_rows)
    await bulk(Profile, profile_rows)
    await bulk(Ban, ban_rows)
    await bulk(IPSession, session_rows)
    await bulk(TypingPattern, pattern_rows(profile_rows, now))
    if engine.dialect.name == "postgresql":
        async with engine.connect() as conn:
            autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await autocommit.execute(text("VACUUM ANALYZE"))

    own_bans = ban_rows[: min(own_count, len(banned))]
    recent = [
        (ban, banned[n])
        for n, ban in enumerate(own_bans)
        if ban["banned_at"] >= now - timedelta(days=6)
    ]
    shared_set = set(shared)
    return {
        "shared_ban_fps": [b["fingerprint_hash"] for b in own_bans if b["fingerprint_hash"] in shared_set],
        "recent_bans": [(b["ip_hash"], p["device_type"]) for b, p in recent],
        "member_tokens": [p["device_token_hash"] for p in profile_rows if p["status"] == "approved"],
    }


# --- SQL observation ------------------------------------------------------


def normalize_sql(statement: str) -> str:
    """One text per statement shape: collapse whitespace and IN lists."""
    flat = " ".join(statement.split())
    param = r"(?:\?|\$\d+(?:::\w+(?: \w+)*(?:\[\])?)?)"
    flat = re.sub(rf"IN \({param}(?:, {param})*\)", "IN (...)", flat)
    return re.sub(r"\$\d+", "$n", flat)


def call_site() -> str:
    """The `singulr/` line that led to the current statement."""
    import greenlet

    frame = sys._getframe()
    current = greenlet.getcurrent()
    package = str(ROOT / "singulr") + os.sep
    while frame is not None:
        filename = frame.f_code.co_filename
        if filename.startswith(package):
            return f"singulr/{Path(filename).relative_to(package).as_posix()}:{frame.f_lineno}"
        frame = frame.f_back
        if frame is None and current.parent is not None:
            current = current.parent
            frame = current.gr_frame
    return "?"


class Recorder:
    """Counts and times every statement; keeps the slowest example of each shape."""

    def __init__(self, engine) -> None:
        from sqlalchemy import event

        self.recording = False
        self.executed: list[tuple[str, str]] = []
        self.statements: dict[str, dict] = {}
        self._started = 0.0
        event.listen(engine.sync_engine, "before_cursor_execute", self._before)
        event.listen(engine.sync_engine, "after_cursor_execute", self._after)

    def _before(self, conn, cursor, statement, parameters, context, executemany) -> None:
        self._started = time.perf_counter()

    def _after(self, conn, cursor, statement, parameters, context, executemany) -> None:
        elapsed = (time.perf_counter() - self._started) * 1000
        key = normalize_sql(statement)
        self.executed.append((key, repr(parameters)))
        if not self.recording:
            return
        entry = self.statements.get(key)
        if entry is None:
            entry = self.statements[key] = {
                "count": 0,
                "total_ms": 0.0,
                "worst_ms": -1.0,
                "sites": set(),
            }
        entry["count"] += 1
        entry["total_ms"] += elapsed
        entry["sites"].add(call_site())
        if elapsed > entry["worst_ms"]:
            entry.update(worst_ms=elapsed, raw=statement, parameters=parameters)


async def explain(engine, entry: dict) -> tuple[list[str], list[str]]:
    """The full plan of a statement and the lines about scans; changes are rolled back."""
    postgres = engine.dialect.name == "postgresql"
    prefix = "EXPLAIN (ANALYZE, BUFFERS) " if postgres else "EXPLAIN QUERY PLAN "
    async with engine.connect() as conn:
        transaction = await conn.begin()
        result = await conn.exec_driver_sql(prefix + entry["raw"], entry["parameters"])
        plan = [str(row[0] if postgres else row[-1]) for row in result.fetchall()]
        await transaction.rollback()
    wanted = ("Seq Scan", "Index", "Bitmap Heap", "Rows Removed", "Execution Time")
    if not postgres:
        wanted = ("SCAN", "SEARCH", "TEMP B-TREE")
    summary = [line.strip() for line in plan if any(word in line for word in wanted)]
    buffers = next((line.strip() for line in plan if "Buffers:" in line), None)
    if buffers:
        summary.append(buffers)
    # Plans print the bound values; keep them out of the report.
    return (
        [re.sub(r"'[^']*'", "'?'", line) for line in plan],
        [re.sub(r"'[^']*'", "'?'", line) for line in summary],
    )


# --- measurements ---------------------------------------------------------


def joiner(kind: str, n: int, facts: dict, rng: random.Random) -> dict:
    """Arguments of one `check_known_bad` call; every call is a new account."""
    from singulr.services.hashing import hash_device_token, hash_fingerprint, hash_ip

    args = {
        "telegram_user_id": 8_000_000 + list(KINDS).index(kind) * 100_000 + n,
        "fingerprint_hash": hash_fingerprint(f"newcomer-{kind}-{n}"),
        "ip_hash": hash_ip(f"new-address-{kind}-{n}"),
        "device_token_hash": hash_device_token(f"new-device-token-{kind}-{n:08d}"),
    }
    if kind == "b_shared_fingerprint":
        args["fingerprint_hash"] = rng.choice(facts["shared_ban_fps"])
    elif kind == "c_banned_address":
        args["ip_hash"], device_type = rng.choice(facts["recent_bans"])
        args["keystroke_profile"] = typing_profile(rng, device_type)
    elif kind == "d_member_device_token":
        args["device_token_hash"] = rng.choice(facts["member_tokens"])
    return args


async def measure_engine(recorder: Recorder, facts: dict, calls: int, warmup: int) -> dict:
    from singulr.db import SessionLocal
    from singulr.models import VerificationToken
    from singulr.services.blockchain import ChainClient
    from singulr.services.matching import check_known_bad

    chain = ChainClient()
    assert not chain.enabled, "the benchmark must not have a configured chain client"
    rng = random.Random(SEED + 1)
    results = {}
    for kind in KINDS:
        times, counts, decisions = [], [], Counter()
        factors: list[str] = []
        for n in range(warmup + calls):
            args = joiner(kind, n, facts, rng)
            token = f"bench-{kind}-{n}"
            async with SessionLocal() as session:
                session.add(
                    VerificationToken(
                        token=token,
                        telegram_user_id=args["telegram_user_id"],
                        channel_id=CHANNEL,
                        expires_at=datetime.now(UTC) + timedelta(minutes=10),
                        join_username=f"joiner{n}",
                        join_display_name="Alex Morgan",
                        join_has_profile_photo=True,
                    )
                )
                await session.commit()
            async with SessionLocal() as session:
                token_row = await session.get(VerificationToken, token)
                recorder.executed.clear()
                recorder.recording = n >= warmup
                started = time.perf_counter()
                result = await check_known_bad(
                    session, chain, channel_id=CHANNEL, token_row=token_row, **args
                )
                elapsed = (time.perf_counter() - started) * 1000
                recorder.recording = False
            if n >= warmup:
                times.append(elapsed)
                counts.append(len(recorder.executed))
                decisions[result.decision.value] += 1
                factors = result.risk_factors
        results[kind] = {
            **timing_summary(times),
            "statements": statistics.median(counts),
            "statements_max": max(counts),
            "decisions": dict(decisions),
            "last_factors": factors,
        }
    return results


async def measure_http(recorder: Recorder, pairs: int) -> tuple[dict, list[dict]]:
    """Precheck then submit of a clean newcomer through the real app."""
    import httpx
    from verify_helpers import challenge_proof_for

    from singulr.config import VERIFICATION_SENTENCE
    from singulr.db import SessionLocal
    from singulr.main import app
    from singulr.services.tokens import create_token

    rng = random.Random(SEED + 2)
    times = {name: [] for name in HTTP}
    counts = {name: [] for name in HTTP}
    repeats: dict[tuple[str, str, bool], int] = {}
    decisions: Counter[str] = Counter()

    def note(name: str, started: float) -> None:
        times[name].append((time.perf_counter() - started) * 1000)
        counts[name].append(len(recorder.executed))
        shapes = Counter(key for key, _ in recorder.executed)
        exact = Counter(recorder.executed)
        for (key, _), number in exact.items():
            if number > 1:
                repeats[(name, key, True)] = max(number, repeats.get((name, key, True), 0))
        for key, number in shapes.items():
            if number > 1:
                repeats[(name, key, False)] = max(number, repeats.get((name, key, False), 0))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for n in range(pairs):
            visitor = f"http-visitor-{n}"
            headers = {"X-Forwarded-For": f"10.{n // 65536}.{n // 256 % 256}.{n % 256}"}
            client.headers.update(headers)
            device_type = "mobile" if rng.random() < 0.6 else "desktop"
            async with SessionLocal() as session:
                token = await create_token(
                    session,
                    telegram_user_id=9_000_000 + n,
                    channel_id=CHANNEL,
                    join_username=f"newcomer{n}",
                    join_display_name="Alex Morgan",
                    join_has_profile_photo=True,
                )
            recorder.executed.clear()
            recorder.recording = True
            started = time.perf_counter()
            # The helper makes the precheck request and computes the proof.
            proof = await challenge_proof_for(client, token, visitor_id=visitor)
            note("precheck", started)
            recorder.recording = False
            body = {
                "token": token,
                "visitor_id": visitor,
                "device_type": device_type,
                "capture_method": capture_method(device_type),
                "typed_text": VERIFICATION_SENTENCE,
                "keystrokes": keystrokes(rng, device_type, len(VERIFICATION_SENTENCE)),
                "privacy_accepted": True,
                "env_flags": {},
                "challenge_proof": proof,
            }
            recorder.executed.clear()
            recorder.recording = True
            started = time.perf_counter()
            response = await client.post("/api/verify/submit", json=body)
            note("submit", started)
            recorder.recording = False
            assert response.status_code == 200, response.text
            decisions[response.json()["decision"]] += 1

    results = {
        name: {**timing_summary(times[name]), "statements": statistics.median(counts[name])}
        for name in HTTP
    }
    results["submit"]["decisions"] = dict(decisions)
    duplicated = [
        {"request": name, "same_parameters": exact, "times": number, "sql": key}
        for (name, key, exact), number in sorted(repeats.items())
    ]
    return results, duplicated


async def run_backend(args: argparse.Namespace) -> dict:
    """Seed and measure on the database the environment points at."""
    from sqlalchemy import text

    from singulr.db import engine

    logging.disable(logging.INFO)
    started = time.perf_counter()
    facts = await seed(args.profiles, args.bans, args.sessions)
    seed_seconds = time.perf_counter() - started
    recorder = Recorder(engine)
    engine_results = await measure_engine(recorder, facts, args.calls, args.warmup)
    http_results, duplicated = await measure_http(recorder, args.http_pairs)

    total = sum(entry["total_ms"] for entry in recorder.statements.values())
    ranked = sorted(recorder.statements.items(), key=lambda item: -item[1]["total_ms"])
    slowest = []
    for key, entry in ranked[:3]:
        plan, summary = await explain(engine, entry)
        slowest.append(
            {
                "sql": key,
                "share_percent": round(100 * entry["total_ms"] / total, 1),
                "count": entry["count"],
                "mean_ms": round(entry["total_ms"] / entry["count"], 3),
                "sites": sorted(entry["sites"]),
                "plan_summary": summary,
                "plan": plan,
            }
        )
    async with engine.connect() as conn:
        query = (
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1"
            if engine.dialect.name == "postgresql"
            else "SELECT name FROM sqlite_master WHERE type = 'index' ORDER BY 1"
        )
        indexes = [row[0] for row in (await conn.execute(text(query))).fetchall()]
    await engine.dispose()
    return {
        "sizes": {"profiles": args.profiles, "bans": args.bans, "sessions": args.sessions},
        "seed_seconds": round(seed_seconds, 1),
        "engine": engine_results,
        "http": http_results,
        "slowest_statements": slowest,
        "repeated_in_one_request": duplicated,
        "indexes": indexes,
    }


# --- orchestration and output ---------------------------------------------


def run_child(args: argparse.Namespace, database_url: str, divisor: int) -> dict:
    """One backend per process: the app builds its engine at import time."""
    with tempfile.TemporaryDirectory() as scratch:
        output = Path(scratch) / "result.json"
        sizes = {name: max(1, getattr(args, name) // divisor) for name in ("profiles", "bans", "sessions")}
        command = [sys.executable, str(Path(__file__).resolve()), "--child", str(output)]
        for name, value in sizes.items():
            command += [f"--{name}", str(value)]
        command += ["--calls", str(args.calls), "--warmup", str(args.warmup)]
        command += ["--http-pairs", str(args.http_pairs)]
        url = database_url or f"sqlite+aiosqlite:///{(Path(scratch) / 'bench.db').as_posix()}"
        environment = {k: v for k, v in os.environ.items() if k != "BENCH_DATABASE_URL"}
        environment["BENCH_CHILD_DATABASE_URL"] = url
        subprocess.run(command, check=True, env=environment)
        return json.loads(output.read_text(encoding="utf-8"))


def rows_of(report: dict) -> dict[tuple[str, str], dict]:
    rows = {}
    for backend, result in report["backends"].items():
        for name, label in {**KINDS, **HTTP}.items():
            section = "engine" if name in KINDS else "http"
            if name in result[section]:
                rows[(backend, label)] = result[section][name]
    return rows


def print_table(report: dict) -> None:
    head = f"{'backend':<9} {'measurement':<42} {'median ms':>10} {'p95 ms':>10} {'max ms':>10} {'SQL':>5}"
    print(head)
    print("-" * len(head))
    for (backend, label), row in rows_of(report).items():
        print(
            f"{backend:<9} {label:<42} {row['median_ms']:>10.2f} {row['p95_ms']:>10.2f} "
            f"{row['max_ms']:>10.2f} {row['statements']:>5g}"
        )
    for backend, result in report["backends"].items():
        sizes = result["sizes"]
        print(f"\n{backend}: {sizes}, seeded in {result['seed_seconds']} s")
        for name, row in result["engine"].items():
            print(f"  {name} decisions {row['decisions']} factors {row['last_factors']}")
        print(f"  submit decisions {result['http']['submit']['decisions']}")
        for item in result["slowest_statements"]:
            print(
                f"\n  {item['share_percent']}% of SQL time, {item['count']} runs, "
                f"mean {item['mean_ms']} ms, from {', '.join(item['sites'])}"
            )
            print(f"  {item['sql']}")
            for line in item["plan_summary"]:
                print(f"    | {line}")
        print("\n  Repeated within one request:")
        for item in result["repeated_in_one_request"]:
            how = "same parameters" if item["same_parameters"] else "same text"
            print(f"  {item['request']} x{item['times']} ({how}): {item['sql'][:150]}")


def print_comparison(before: dict, after: dict) -> None:
    head = f"{'backend':<9} {'measurement':<42} {'median before':>13} {'after':>9} {'p95 before':>11} {'after':>9} {'SQL':>9}"
    print("\n" + head)
    print("-" * len(head))
    earlier = rows_of(before)
    for key, row in rows_of(after).items():
        old = earlier.get(key)
        if old is None:
            continue
        counts = f"{old['statements']:g}->{row['statements']:g}"
        print(
            f"{key[0]:<9} {key[1]:<42} {old['median_ms']:>13.2f} {row['median_ms']:>9.2f} "
            f"{old['p95_ms']:>11.2f} {row['p95_ms']:>9.2f} {counts:>9}"
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles", type=int, default=50_000)
    parser.add_argument("--bans", type=int, default=5_000)
    parser.add_argument("--sessions", type=int, default=200_000)
    parser.add_argument("--calls", type=int, default=200)
    parser.add_argument("--warmup", type=int, default=20)
    parser.add_argument("--http-pairs", type=int, default=100)
    parser.add_argument("--label", default="baseline", help="name of the JSON file")
    parser.add_argument("--compare", help="earlier JSON file, by path or name in the output folder")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "cache" / "bench")
    parser.add_argument("--child", type=Path, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main() -> None:
    args = parse_args()
    if args.child:
        configure_environment(os.environ.pop("BENCH_CHILD_DATABASE_URL"))
        args.child.write_text(json.dumps(asyncio.run(run_backend(args))), encoding="utf-8")
        return

    before = None
    if args.compare:
        path = Path(args.compare)
        if not path.exists():
            path = args.out_dir / args.compare
        # Read first: the new report may go to the same file.
        before = json.loads(path.read_text(encoding="utf-8"))

    postgres = os.environ.get("BENCH_DATABASE_URL")
    backends = {}
    if postgres:
        backends["postgres"] = run_child(args, postgres, 1)
    backends["sqlite"] = run_child(args, "", 10 if postgres else 1)
    report = {"label": args.label, "seed": SEED, "backends": backends}
    args.out_dir.mkdir(parents=True, exist_ok=True)
    target = args.out_dir / f"{args.label}.json"
    target.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print_table(report)
    if before:
        print_comparison(before, report)
    print(f"\nWrote {target}")


if __name__ == "__main__":
    main()
