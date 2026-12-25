"""The rhythm evaluation runs end to end on synthetic typists and reports every method."""

from __future__ import annotations

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import rhythm_eval  # noqa: E402
from balance import Person  # noqa: E402


def _typist(name: str, seed: int) -> Person:
    rng = random.Random(seed)
    base_dd = [rng.uniform(0.15, 0.6) for _ in range(10)]
    base_hold = [rng.uniform(0.06, 0.14) for _ in range(10)]
    reps = []
    for _ in range(400):
        dd = [v * rng.uniform(0.8, 1.2) for v in base_dd]
        hold = [v * rng.uniform(0.8, 1.2) for v in base_hold]
        ud = [d - h for d, h in zip(dd, hold, strict=True)]
        reps.append({"dd": dd, "hold": hold, "ud": ud})
    return Person(name, tuple(reps))


def test_reports_every_method(monkeypatch) -> None:
    # One sample offset keeps the sample count small.
    monkeypatch.setattr(rhythm_eval, "OFFSETS", (0,))
    monkeypatch.setattr(rhythm_eval, "DISJOINT_OFFSETS", (0, 14))
    monkeypatch.setattr(rhythm_eval, "SCRIPTED_SAMPLES", 5)
    monkeypatch.setattr(rhythm_eval, "script_thresholds", lambda people: [])
    # The edited-copy and short-pair passes are large: one size of each shows they run.
    monkeypatch.setattr(rhythm_eval, "EDIT_COUNTS", (1,))
    monkeypatch.setattr(rhythm_eval, "SHORT_LENGTHS", (25,))
    monkeypatch.setattr(rhythm_eval, "SHORT_PAIRS", 50)
    monkeypatch.setattr(rhythm_eval, "STRICT_LENGTHS", (25,))
    monkeypatch.setattr(rhythm_eval, "STRICT_PAIRS", 50)
    monkeypatch.setattr(rhythm_eval, "HONEST_PAIRS", 5)
    people = [_typist(f"t{i}", i) for i in range(8)]
    names = [p.name for p in people]

    report = rhythm_eval.run_evaluation(
        people, names[:4], names[4:], returning=6, innocent=12, workers=1
    )

    for device, expected_features in (
        ("desktop", {"gaps", "holds", "holds+gaps"}),
        ("phone", {"gaps"}),
    ):
        rows = [r for r in report["rows"] if r["device"] == device]
        methods = {r["method"] for r in rows}
        expected = {
            "current",
            "current-small (app)",
            "current-small (no minimum)",
            "centered",
            "centered-abs",
            "scaled-manhattan",
            "manhattan-znorm",
            "shipped",
        }
        if device == "desktop":
            expected.add("with-holds")
        assert methods == expected
        assert {r["features"] for r in rows} == expected_features
        assert all(0 <= r["heldout_catch"] <= 1 and 0 <= r["heldout_false"] <= 1 for r in rows)
    assert "current-small" in rhythm_eval.render(report)
    assert all("condition" in r for r in report["rows"] if r["method"] == "shipped")
    assert {r["kind"] for r in report["short_samples"]} == {"per character", "word per event"}
    znorm = [r for r in report["rows"] if r["method"] == "manhattan-znorm"]
    assert {r["design"] for r in znorm} == {0.02, 0.03}
    assert set(report["derived_thresholds"]) == set(report["module_thresholds"])
    assert all(c["shipped_human_pairs"] > 0 for c in report["copies"])
    assert [c["capture"] for c in report["copies"]] == ["key_events", "input_timing"]
    for capture in report["copies"]:
        exact = capture["copies"][0]
        assert exact["similarity_caught"] == 1 and exact["difference_caught"] == 1
    edited = report["edited_copies"]
    assert edited and all(row["found"] == row["copies"] for row in edited)
    assert all(row["pairs"] == 50 for row in report["short_copy_pairs"])
    strict = report["short_strict"]
    assert all(row["pairs"] == 50 for row in strict["humans"])
    assert all(row["found"]["exact"] == 1 for row in strict["replays"])
    honest = len(rhythm_eval.HONEST_SAMPLES) * len(rhythm_eval.HONEST_VARIATION)
    assert len(strict["honest"]) == honest
    constant = report["scripted"]["rows"][0]
    assert constant["sample"] == "constant" and constant["synthetic"] == 1


def test_rank_rule_matches_the_app() -> None:
    assert rhythm_eval.ranks_first(0.9, [0.1] * 20, 20)
    assert not rhythm_eval.ranks_first(0.9, [0.1] * 19, 20)
    assert not rhythm_eval.ranks_first(0.9, [0.9] + [0.1] * 20, 20)


def test_script_thresholds_use_every_repetition() -> None:
    rows = rhythm_eval.script_thresholds([_typist("t0", 0)])
    assert [r["samples"] for r in rows] == [400] * 4
