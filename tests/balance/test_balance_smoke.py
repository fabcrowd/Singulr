"""Plumbing check for scripts/balance.py on two made-up typists."""

from __future__ import annotations

import csv
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "cache" / "balance" / "DSL-StrongPasswordData.csv"
KEYS = ["period", "t", "i", "e", "five", "Shift.r", "o", "a", "n", "l", "Return"]


def _write_fixture(path: Path) -> None:
    pairs = list(zip(KEYS[:-1], KEYS[1:], strict=True))
    header = ["subject", "sessionIndex", "rep"] + [f"H.{key}" for key in KEYS]
    header += [f"{kind}.{a}.{b}" for a, b in pairs for kind in ("DD", "UD")]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=header)
        writer.writeheader()
        # Different rhythms, so the app can tell the two apart. Not merely opposite: one shifted
        # by a key would be the other, which the copy check reads as a copy.
        for person, slow in (("made_up_1", {0, 2, 4, 6, 8}), ("made_up_2", {0, 1, 5})):
            for session in range(1, 9):
                for rep in range(1, 3):
                    row = {"subject": person, "sessionIndex": session, "rep": rep}
                    row.update({f"H.{key}": 0.08 + 0.001 * rep for key in KEYS})
                    for index, (a, b) in enumerate(pairs):
                        gap = 0.60 if index in slow else 0.12
                        row[f"DD.{a}.{b}"] = gap
                        row[f"UD.{a}.{b}"] = gap - 0.08
                    writer.writerow(row)


@pytest.mark.skipif(not DATASET.is_file(), reason="run scripts/balance.ps1 once first")
def test_smoke_scenario_runs_end_to_end(tmp_path: Path) -> None:
    fixture = tmp_path / "typists.csv"
    report = tmp_path / "report.md"
    _write_fixture(fixture)

    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "balance.py"), "--smoke",
         "--dataset", str(fixture), "--out", str(report)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )

    assert done.returncode == 0, done.stderr
    text = report.read_text(encoding="utf-8")
    assert "legitimate joiners admitted with zero admin actions: 1 of 1" in text
    assert "Seeded identities admitted before their ban: 1 of 1" in text
    assert "ban row for user id=1" in text
    assert "| E1 | 1 | 0 |" in text
