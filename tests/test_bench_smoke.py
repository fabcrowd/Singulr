"""The speed benchmark runs end to end on SQLite with tiny sizes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_benchmark_reports_every_kind(tmp_path: Path) -> None:
    # A separate process: the app builds its database engine at import time.
    environment = {k: v for k, v in os.environ.items() if k != "BENCH_DATABASE_URL"}
    sizes = ["--profiles", "100", "--bans", "20", "--sessions", "200"]
    runs = ["--calls", "5", "--warmup", "1", "--http-pairs", "5"]
    command = [sys.executable, str(ROOT / "scripts" / "bench_decision.py"), *sizes, *runs]

    done = subprocess.run(
        [*command, "--label", "smoke", "--out-dir", str(tmp_path)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert done.returncode == 0, done.stderr
    result = json.loads((tmp_path / "smoke.json").read_text(encoding="utf-8"))
    sqlite = result["backends"]["sqlite"]
    assert set(sqlite["engine"]) == {
        "a_clean_newcomer",
        "b_shared_fingerprint",
        "c_banned_address",
        "d_member_device_token",
    }
    for row in sqlite["engine"].values():
        assert row["calls"] == 5
        assert row["statements"] > 0
    assert sqlite["http"]["precheck"]["calls"] == 5
    assert sqlite["http"]["submit"]["calls"] == 5
    assert len(sqlite["slowest_statements"]) == 3
