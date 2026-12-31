"""The load run's scenario and checks, without starting the app."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture(scope="module")
def modules():
    sys.path.insert(0, str(SCRIPTS))
    try:
        yield importlib.import_module("stress_scenario"), importlib.import_module("stress_checks")
    finally:
        sys.path.remove(str(SCRIPTS))


def test_full_scenario_is_large_enough_and_mostly_clean(modules) -> None:
    scenario, _ = modules
    specs = scenario.build()

    assert {s.chat for s in specs} == {0, 1, 2}
    assert scenario.wave_sizes(specs)["main"] >= 300
    assert sum(s.kind in scenario.CLEAN for s in specs) > len(specs) / 2
    assert len({(s.kind, s.chat, s.number) for s in specs}) == len(specs)


@pytest.mark.parametrize("scale", [1.0, 0.15, 0.01])
def test_every_evader_copies_a_banned_account(modules, scale: float) -> None:
    scenario, _ = modules
    specs = scenario.build(scale)
    people = {(s.kind, s.chat, s.number) for s in specs}

    for spec in specs:
        if spec.source is None:
            continue
        assert (spec.source[0], spec.source_chat, spec.source[1]) in people
        assert spec.source[0] in scenario.BANNED_SOURCES
        assert (spec.source_chat != spec.chat) == (spec.kind == "banned_elsewhere")


def test_checks_pass_on_a_good_record(modules) -> None:
    _, checks = modules
    requests = [
        checks.Request("clean", -1, 1, "member", False, approvals=1),
        checks.Request("same_token", -1, 2, "kicked", False, bans=1),
        checks.Request("held_wait", -1, 3, "left", True),
    ]
    database = checks.Database(
        profiles=[(1, -1, "approved"), (3, -1, "held")],
        actions=[(-1, 1, "admitted", "bot"), (-1, 2, "denied", "bot"), (-1, 3, "held", "bot")],
    )

    results = checks.invariants(requests, database, [], [])

    assert not any(results.values()), results
    assert "PASS I1" in checks.report(requests, results, {"Joiners": "3"})


def test_checks_name_what_broke(modules) -> None:
    _, checks = modules
    requests = [
        checks.Request("same_token", -1, 1, "member", False, approvals=1),
        checks.Request("clean", -1, 2, "left", True),  # lost: open request, no record
        checks.Request("clean", -1, 3, "member", False, approvals=1, declines=1),
        checks.Request("held_wait", -1, 4, "member", False, approvals=1),
    ]
    database = checks.Database(
        profiles=[(1, -1, "approved"), (9, -1, "held"), (5, -1, "approved")],
        bans=[(5, -1, "f"), (5, -1, "f")],
    )

    results = checks.invariants(requests, database, ["Traceback"], ["getX: unknown method"])

    assert all(results.values()), results
    assert len(results["I2 every join request ends in exactly one outcome"]) == 2
    assert len(results["I5 database rows are consistent"]) == 3


def _log_record(checks):
    """One joiner of each way the run ends, with the rows each must have."""
    requests = [
        checks.Request("clean", -1, 1, "member", False, approvals=1),
        checks.Request("button_banned", -1, 2, "kicked", False, approvals=1, bans=1),
        checks.Request("held_wait", -1, 3, "left", True),
        checks.Request("operator_banned", -1, 4, "left", False, declines=1),
        checks.Request("held_approve", -1, 5, "member", False, approvals=1),
    ]
    rows = [
        (-9, None, "bot_added", "admin"),
        (-1, 1, "admitted", "bot"),
        (-1, 2, "admitted", "bot"),
        (-1, 2, "banned", "admin"),
        (-1, 3, "held", "bot"),
        (None, 4, "banned", "operator"),
        (-1, 4, "denied", "bot"),
        (-1, 5, "held", "bot"),
        (-1, 5, "approved", "admin"),
    ]
    return requests, rows


def _log_lines(checks, requests, rows) -> list[str]:
    database = checks.Database(profiles=[(3, -1, "held")], actions=rows)
    return checks.log_mismatches(requests, database)


def test_action_log_of_a_clean_run_gives_no_line(modules) -> None:
    _, checks = modules

    assert _log_lines(checks, *_log_record(checks)) == []


@pytest.mark.parametrize(
    "extra, said",
    [
        ((-1, 1, "admitted", "bot"), "2 admitted/flagged/approved rows, 1 approvals"),
        ((-7, 1, "held", "bot"), "not protected"),
        ((-1, 99, "held", "bot"), "not a joiner"),
        ((-1, 2, "banned", "admin"), "2 banned rows"),
        ((-1, 1, "declined", "admin"), "nobody did that"),
        ((-1, 3, "held", "bot"), "2 held rows"),
    ],
)
def test_action_log_names_a_row_too_many(modules, extra: tuple, said: str) -> None:
    _, checks = modules
    requests, rows = _log_record(checks)

    found = _log_lines(checks, requests, [*rows, extra])

    assert len(found) == 1 and said in found[0], found


@pytest.mark.parametrize("missing", ["admitted", "approved", "held", "denied", "banned"])
def test_action_log_names_a_missing_row(modules, missing: str) -> None:
    _, checks = modules
    requests, rows = _log_record(checks)
    gone = next(row for row in rows if row[2] == missing)

    found = _log_lines(checks, requests, [row for row in rows if row is not gone])

    assert len(found) == 1, found


def test_action_log_that_is_empty_gives_a_line(modules) -> None:
    _, checks = modules
    requests, _ = _log_record(checks)

    assert _log_lines(checks, requests, []) == ["the action log holds no row about a person"]


def test_spread_reports_median_p95_and_worst(modules) -> None:
    _, checks = modules

    assert checks.spread([float(n) for n in range(1, 101)]) == "50 / 95 / 100"
    assert checks.spread([]) == "-"
