"""Typing-rhythm matching evaluation on the CMU keystroke benchmark. A report, not a gate.

"Linked" means: rhythm says this joiner is the banned person. Catch rate is the share of the
banned person's later samples that are linked; false rate is the share of other people's samples
that are linked. Parameters are chosen on the tuning subjects and applied once to the held-out
subjects. No application code changes; `.env` and the database are never read.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

os.environ["SINGULR_ENV_FILE"] = ""
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from balance import (  # noqa: E402
    DEFAULT_DATASET,
    REPS_PER_SESSION,
    SEED,
    Cast,
    Person,
    input_events,
    key_events,
    load_people,
)

from singulr.config import VERIFICATION_SENTENCE  # noqa: E402
from singulr.services import copy_match, rhythm_match  # noqa: E402
from singulr.services import keystroke_validation as validation  # noqa: E402
from singulr.services.keystroke import (  # noqa: E402
    MIN_RHYTHM_POSITIONS,
    _derived_flights,
    build_keystroke_profile,
    comparable_rhythm_similarity,
)
from singulr.services.keystroke_validation import (  # noqa: E402
    MIN_FLIGHT_CV,
    MIN_TYPING_DURATION_MS,
)

try:
    from math import sumprod
except ImportError:  # Python 3.11

    def sumprod(a, b):
        return sum(x * y for x, y in zip(a, b, strict=True))


OUT_DIR = ROOT / "cache" / "rhythm"
EARLY, LATER = (1, 2), (5, 6, 7, 8)
# Sample start offsets inside a 50-repetition session (a sentence uses about 14 repetitions).
OFFSETS = (0, 13, 26)
BUDGET = 0.03
# Design false rates for the threshold of the shipped method (`manhattan-znorm`).
DESIGNS = (0.02, 0.03)
SHIPPED_DESIGN = 0.02
SHIPPED_POOLS = (5, 10, 20, 40)
# Timing-variation thresholds reported next to today's.
CV_CANDIDATES = (0.12, 0.15)
CAPTURES = {"desktop": "key_events", "phone": "input_timing"}
CURRENT_POOLS = (0, 5, 10, 20, 40)
POOLS = (5, 10, 20, 40)
RETURNING, INNOCENT = 2000, 10000


def build_sample(person: Person, session: int, offset: int, device: str) -> dict:
    """One verification-sentence sample: the app's profile plus log gap and log hold vectors."""
    shifted = Person(person.name, person.reps[offset:] + person.reps[:offset])
    if device == "desktop":
        events = key_events(shifted, session, VERIFICATION_SENTENCE)
    else:
        events = input_events(shifted, session, VERIFICATION_SENTENCE, per_word=False)
    profile = build_keystroke_profile(
        events, "desktop" if device == "desktop" else "mobile", capture_method=CAPTURES[device]
    )
    gaps = [math.log(v) if v > 0 else None for v in profile["rhythm"]]
    features = {"gaps": gaps}
    if device == "desktop":
        holds = [math.log(v) if v > 0 else None for v in profile["holds"]]
        features["holds"] = holds
        features["holds+gaps"] = holds + gaps
    return {"profile": profile, "f": features}


def build_samples(people: list[Person], device: str) -> dict:
    return {
        (p.name, session, offset): build_sample(p, session, offset, device)
        for p in people
        for session in range(1, 9)
        for offset in OFFSETS
    }


def make_trials(
    subjects: list[str], everyone: list[str], returning: int, innocent: int, seed: int
) -> list[tuple]:
    """(is_returning, banned key, probe key, 40-or-fewer member keys). Pools are nested."""
    rng = random.Random(seed)

    def key(name: str, sessions) -> tuple:
        return (name, rng.choice(sessions), rng.choice(OFFSETS))

    trials = []
    for index in range(returning + innocent):
        is_returning = index < returning
        banned = subjects[index % len(subjects)]
        other = banned if is_returning else rng.choice([s for s in subjects if s != banned])
        candidates = [n for n in everyone if n not in (banned, other)]
        members = rng.sample(candidates, min(max(CURRENT_POOLS), len(candidates)))
        trials.append(
            (
                is_returning,
                key(banned, EARLY),
                key(other, LATER),
                tuple(key(n, range(1, 9)) for n in members),
            )
        )
    return trials


def unit(vector: list[float]) -> list[float] | None:
    """Zero mean, unit length: the dot product of two such vectors is their Pearson r."""
    mean = sum(vector) / len(vector)
    centred = [v - mean for v in vector]
    norm = math.sqrt(sumprod(centred, centred))
    if norm == 0:
        return None
    return [v / norm for v in centred]


def column_stats(members: list[list]) -> tuple[list, list]:
    """Per position: the pool mean and mean absolute deviation (None where nobody has a value)."""
    means, spreads = [], []
    count = len(members)
    for column in zip(*members, strict=True):
        if None in column:
            column = [v for v in column if v is not None]
            if not column:
                means.append(None)
                spreads.append(None)
                continue
            count_here = len(column)
        else:
            count_here = count
        mean = sum(column) / count_here
        means.append(mean)
        spreads.append(sum([abs(v - mean) for v in column]) / count_here)
    return means, spreads


def centred_correlation(a: list, b: list, means: list) -> float | None:
    """Pearson r of two log vectors after removing the pool mean; positions missing drop out."""
    pairs = [
        (x - m, y - m)
        for x, y, m in zip(a, b, means, strict=True)
        if x is not None and y is not None and m is not None
    ]
    if len(pairs) < MIN_RHYTHM_POSITIONS:
        return None
    left = unit([p[0] for p in pairs])
    right = unit([p[1] for p in pairs])
    if left is None or right is None:
        return None
    return sumprod(left, right)


def correlations(probe: list, others: list[list], means: list) -> list[float | None]:
    """`centred_correlation` of the probe with each vector, fast when nothing is missing."""
    if None in probe or None in means or any(None in v for v in others):
        return [centred_correlation(probe, v, means) for v in others]
    if len(probe) < MIN_RHYTHM_POSITIONS:
        return [None] * len(others)
    left = unit([x - m for x, m in zip(probe, means, strict=True)])
    out = []
    for vector in others:
        right = unit([x - m for x, m in zip(vector, means, strict=True)])
        out.append(None if left is None or right is None else sumprod(left, right))
    return out


def manhattan(a: list, b: list, spreads: list) -> float | None:
    """Mean Manhattan distance with each position scaled by the pool's deviation there."""
    terms = [
        abs(x - y) / s
        for x, y, s in zip(a, b, spreads, strict=True)
        if x is not None and y is not None and s
    ]
    if len(terms) < MIN_RHYTHM_POSITIONS:
        return None
    return sum(terms) / len(terms)


def ranks_first(ban: float | None, members: list, minimum: int) -> bool:
    """The rule in `matching._rhythm_ranks_ban_first`, with a settable member minimum."""
    if ban is None:
        return False
    compared = 0
    for score in members:
        if score is None:
            continue
        if score >= ban:
            return False
        compared += 1
    return compared >= minimum


def score_trials(samples: dict, trials: list[tuple]) -> dict:
    """{(method, features, pool): [score per trial]}; higher means "link"; None never links.

    Rank methods score 1.0 or 0.0. Threshold methods score a number compared with a threshold.
    """
    features = list(next(iter(samples.values()))["f"])
    cache: dict[tuple, float | None] = {}

    def app_score(probe_key: tuple, other_key: tuple) -> float | None:
        pair = (probe_key, other_key)
        if pair not in cache:
            cache[pair] = comparable_rhythm_similarity(
                samples[probe_key]["profile"], samples[other_key]["profile"]
            )
        return cache[pair]

    scores: dict[tuple, list] = {}

    def add(method: str, feature: str, pool: int, value: float | None) -> None:
        scores.setdefault((method, feature, pool), []).append(value)

    for _, banned_key, probe_key, member_keys in trials:
        ban = app_score(probe_key, banned_key)
        member_scores = [app_score(probe_key, k) for k in member_keys]
        for pool in CURRENT_POOLS:
            pooled = member_scores[:pool]
            if pool >= 20:
                add("current", "gaps", pool, float(ranks_first(ban, pooled, 20)))
            else:
                # The app itself answers "no evidence" below 20 members: always 0.
                add("current-small (app)", "gaps", pool, float(ranks_first(ban, pooled, 20)))
                add("current-small (no minimum)", "gaps", pool, float(ranks_first(ban, pooled, 0)))
        for feature in features:
            probe = samples[probe_key]["f"][feature]
            banned = samples[banned_key]["f"][feature]
            members = [samples[k]["f"][feature] for k in member_keys]
            for pool in POOLS:
                chosen = members[:pool]
                means, spreads = column_stats(chosen)
                ban_r, *member_r = correlations(probe, [banned, *chosen], means)
                linked = float(ranks_first(ban_r, member_r, min(pool, len(chosen))))
                name = "centered" if feature == "gaps" else "with-holds"
                add(name, feature, pool, linked)
                if feature == "gaps":
                    add("centered-abs", feature, pool, ban_r)
                ban_d = manhattan(probe, banned, spreads)
                add("scaled-manhattan", feature, pool, None if ban_d is None else -ban_d)
                member_d = [d for v in chosen if (d := manhattan(probe, v, spreads)) is not None]
                z = None
                if ban_d is not None and len(member_d) > 1:
                    mean = sum(member_d) / len(member_d)
                    deviation = math.sqrt(sum((d - mean) ** 2 for d in member_d) / len(member_d))
                    if deviation > 0:
                        z = (mean - ban_d) / deviation
                add("manhattan-znorm", feature, pool, z)
    return scores


RANK_METHODS = (
    "current",
    "current-small (app)",
    "current-small (no minimum)",
    "centered",
    "with-holds",
)


def threshold_for(innocent: list, budget: float = BUDGET) -> float:
    """Lowest threshold t with share(innocent > t) at most the budget."""
    ordered = sorted((-math.inf if s is None else s for s in innocent), reverse=True)
    return ordered[int(budget * len(ordered))]


def rates(scores: list, trials: list[tuple], threshold: float) -> tuple[float, float]:
    hits = [0, 0]
    totals = [0, 0]
    for score, trial in zip(scores, trials, strict=True):
        group = 0 if trial[0] else 1
        totals[group] += 1
        hits[group] += score is not None and score > threshold
    return hits[0] / totals[0], hits[1] / totals[1]


def evaluate(job: tuple) -> list[dict]:
    """Every method for one capture method: tune, then score the held-out subjects once."""
    people, tuning, heldout, device, returning, innocent, designs = job
    samples = build_samples(people, device)
    names = [p.name for p in people]
    trials = {
        "tuning": make_trials(tuning, names, returning, innocent, SEED),
        "heldout": make_trials(heldout, names, returning, innocent, SEED + 1),
    }
    scored = {split: score_trials(samples, t) for split, t in trials.items()}
    rows = []
    for key, tuning_scores in scored["tuning"].items():
        method, feature, pool = key
        for design in designs if method == "manhattan-znorm" else (None,):
            if method in RANK_METHODS:
                threshold = 0.5
            else:
                innocent_scores = [
                    s for s, t in zip(tuning_scores, trials["tuning"], strict=True) if not t[0]
                ]
                threshold = threshold_for(innocent_scores, design or BUDGET)
            tune_catch, tune_false = rates(tuning_scores, trials["tuning"], threshold)
            held_catch, held_false = rates(scored["heldout"][key], trials["heldout"], threshold)
            rows.append(
                {
                    "device": device,
                    "method": method,
                    "features": feature,
                    "pool": pool,
                    "design": design,
                    "threshold": None if method in RANK_METHODS else threshold,
                    "tuning_catch": tune_catch,
                    "tuning_false": tune_false,
                    "heldout_catch": held_catch,
                    "heldout_false": held_false,
                }
            )
    return rows


def shipped(job: tuple) -> dict:
    """`rhythm_links_ban` itself on the same trials, with profiles as they are stored."""
    people, tuning, heldout, device, returning, innocent, pool, with_holds = job
    samples = build_samples(people, device)
    profiles = {
        key: sample["profile"]
        if with_holds
        else {k: v for k, v in sample["profile"].items() if k != "holds"}
        for key, sample in samples.items()
    }
    names = [p.name for p in people]
    table = (
        rhythm_match.HOLDS_AND_GAPS_THRESHOLDS
        if with_holds and device == "desktop"
        else rhythm_match.GAPS_ONLY_THRESHOLDS
    )
    row = {
        "device": device,
        "method": "shipped",
        "features": "holds+gaps" if with_holds and device == "desktop" else "gaps",
        "pool": pool,
        "design": SHIPPED_DESIGN,
        "threshold": rhythm_match.threshold_for_pool(table, pool),
    }
    for label, subjects, seed in (("tuning", tuning, SEED), ("heldout", heldout, SEED + 1)):
        trials = make_trials(subjects, names, returning, innocent, seed)
        linked, today = [], []
        for _, banned, probe, members in trials:
            pooled = [profiles[k] for k in members[:pool]]
            linked.append(
                float(rhythm_match.rhythm_links_ban(profiles[probe], [profiles[banned]], pooled))
            )
            # Today's rule: rank first, and no evidence below 20 members.
            ban = comparable_rhythm_similarity(profiles[probe], profiles[banned])
            others = [comparable_rhythm_similarity(profiles[probe], p) for p in pooled]
            today.append(float(ranks_first(ban, others, 20)))
        row[f"{label}_catch"], row[f"{label}_false"] = rates(linked, trials, 0.5)
        row[f"today_{label}_catch"], row[f"today_{label}_false"] = rates(today, trials, 0.5)
    row["condition"] = replacement_condition(row)
    return row


def replacement_condition(row: dict) -> str:
    """Which of the two conditions for replacing today's rule the held-out numbers meet."""
    catch, false = row["heldout_catch"], row["heldout_false"]
    today_catch, today_false = row["today_heldout_catch"], row["today_heldout_false"]
    met = []
    if catch - today_catch >= 0.10 and false <= BUDGET:
        met.append("A: +10 points")
    if today_false > BUDGET and false <= BUDGET and catch >= today_catch - 0.03:
        met.append("B: fixes false rate")
    return " and ".join(met) or "neither"


def derived_thresholds(rows: list[dict]) -> dict:
    """Per pool size, the tuning threshold at the shipped design rate (strictest capture)."""
    out = {}
    for constant, feature in (
        ("HOLDS_AND_GAPS_THRESHOLDS", "holds+gaps"),
        ("GAPS_ONLY_THRESHOLDS", "gaps"),
    ):
        table = {}
        for pool in SHIPPED_POOLS:
            values = [
                r["threshold"]
                for r in rows
                if r["method"] == "manhattan-znorm"
                and r["features"] == feature
                and r["pool"] == pool
                and r["design"] == SHIPPED_DESIGN
            ]
            if values:
                # Rounded up, so the constant is never looser than the tuned value.
                table[pool] = math.ceil(max(values) * 100) / 100
        out[constant] = table
    return out


SHORT_GAPS = (4, 10, 19)


def short_samples(people: list[Person]) -> list[dict]:
    """Timing variation of samples with few gaps: a word per event, and cut-off samples."""
    values: dict[tuple, list] = {}
    for person in people:
        for start in range(len(person.reps)):
            shifted = Person(person.name, person.reps[start:] + person.reps[:start])
            for kind, per_word in (("per character", False), ("word per event", True)):
                events = input_events(shifted, 1, VERIFICATION_SENTENCE, per_word=per_word)
                lengths = [len(events) - 1] if per_word else []
                for gaps in [*lengths, *SHORT_GAPS]:
                    profile = build_keystroke_profile(
                        events[: gaps + 1], "mobile", capture_method="input_timing"
                    )
                    values.setdefault((kind, gaps), []).append(profile["flight_cv"])
    rows = []
    for (kind, gaps), found in values.items():
        ordered = sorted(found)
        rows.append(
            {
                "kind": kind,
                "gaps": gaps,
                "samples": len(ordered),
                "min": ordered[0],
                "p1": ordered[int(0.01 * len(ordered))],
                "p5": ordered[int(0.05 * len(ordered))],
                "flagged": {
                    str(t): sum(v < t for v in ordered) for t in (MIN_FLIGHT_CV, *CV_CANDIDATES)
                },
            }
        )
    return rows


def script_thresholds(people: list[Person]) -> list[dict]:
    """Timing variation and duration of a sentence started at every recorded repetition."""
    rows = []
    for device, method in CAPTURES.items():
        variations, durations = [], []
        for person in people:
            for start in range(len(person.reps)):
                profile = build_sample(person, 1, start, device)["profile"]
                variations.append(profile["flight_cv"])
                durations.append(profile["duration_ms"])
        for name, values, current in (
            ("flight_cv", variations, MIN_FLIGHT_CV),
            ("duration_ms", durations, MIN_TYPING_DURATION_MS),
        ):
            ordered = sorted(values)
            rows.append(
                {
                    "capture": method,
                    "measure": name,
                    "samples": len(ordered),
                    "min": ordered[0],
                    "p1": ordered[int(0.01 * len(ordered))],
                    "p5": ordered[int(0.05 * len(ordered))],
                    "current": current,
                    "flagged": sum(v < current for v in ordered),
                    "flagged_below": {
                        str(t): sum(v < t for v in ordered)
                        for t in (CV_CANDIDATES if name == "flight_cv" else ())
                    },
                    # A threshold 25% under the lowest human value flags nobody, with margin.
                    "largest_safe": ordered[0] * 0.75,
                }
            )
    return rows


REPS_PER_SENTENCE = math.ceil(len(VERIFICATION_SENTENCE) / 10)
# Samples that share no recorded repetition, as many as fit in a session.
DISJOINT_OFFSETS = tuple(
    range(0, REPS_PER_SESSION - REPS_PER_SENTENCE + 1, REPS_PER_SENTENCE)
)
COPY_KINDS = (
    ("exact", 1.0, 0.0, 0.0),
    ("rescaled x0.8", 0.8, 0.0, 0.0),
    ("rescaled x1.25", 1.25, 0.0, 0.0),
    ("noise 1%", 1.0, 0.01, 0.0),
    ("noise 2%", 1.0, 0.02, 0.0),
    ("noise 5%", 1.0, 0.05, 0.0),
    ("noise 10%", 1.0, 0.10, 0.0),
    ("offset +5 ms", 1.0, 0.0, 5.0),
)


def sample_events(person: Person, session: int, offset: int, device: str) -> list[dict]:
    shifted = Person(person.name, person.reps[offset:] + person.reps[:offset])
    if device == "desktop":
        return key_events(shifted, session, VERIFICATION_SENTENCE)
    return input_events(shifted, session, VERIFICATION_SENTENCE, per_word=False)


def copied_events(
    events: list[dict], scale: float, noise: float, offset_ms: float, rng: random.Random
) -> list[dict]:
    """A replayed sample: timings rescaled, then each gap jittered or shifted.

    The key-down gaps change like the flight times, and each key keeps its hold.
    """
    out = []
    down = last = 0.0
    for index, event in enumerate(events):
        factor = 1 + rng.uniform(-noise, noise)
        flight = event["flight"] * scale
        if flight > 0:
            flight = flight * factor + offset_ms
        if index:
            down += (event["down"] - last) * scale * factor + offset_ms
        else:
            down = event["down"] * scale
        last = event["down"]
        out.append(
            {
                "key": event["key"],
                "down": round(down, 1),
                "up": round(down + (event["up"] - event["down"]) * scale, 1),
                "flight": round(flight, 1),
            }
        )
    return out


def down_gap_similarity(first: dict, second: dict) -> float | None:
    """The position-by-position similarity of two profiles' key-down gaps."""
    return comparable_rhythm_similarity(
        {"rhythm": first["down_gaps"]}, {"rhythm": second["down_gaps"]}
    )


def relative_difference(a: list[float], b: list[float]) -> float:
    """Mean of |a-b| / ((a+b)/2) over the positions where both gaps are positive."""
    terms = [2 * abs(x - y) / (x + y) for x, y in zip(a, b, strict=True) if x > 0 and y > 0]
    return sum(terms) / len(terms)


def quantiles(values: list[float]) -> dict:
    ordered = sorted(values)
    last = len(ordered) - 1
    return {
        "pairs": len(ordered),
        "min": ordered[0],
        "p0.1": ordered[round(0.001 * last)],
        "p1": ordered[round(0.01 * last)],
        "median": ordered[round(0.5 * last)],
        "p99": ordered[round(0.99 * last)],
        "p99.9": ordered[round(0.999 * last)],
        "max": ordered[last],
    }


EDIT_COUNTS = (1, 2, 3)
# What each edit does to the later keys of the replayed sample.
EDIT_KINDS = (
    "removed, gaps joined",
    "removed, rest moved up",
    "added inside a gap",
    "added, rest moved back",
    "some added, some removed",
)
# (label, speed factor, small random change) each edited copy starts from.
EDIT_BASES = (("exact", 1.0, 0.0), ("x1.25", 1.25, 0.0), ("noise 2%", 1.0, 0.02))
SHORT_LENGTHS = (20, 25, 30, 40, 60)
SHORT_PAIRS = 100_000


def _remove_key(keys: list[list[float]], rng: random.Random, *, move_up: bool) -> None:
    index = rng.randrange(1, len(keys) - 1)
    gap = keys[index][0] - keys[index - 1][0]
    del keys[index]
    if move_up:
        for later in keys[index:]:
            later[0] -= gap


def _add_key(keys: list[list[float]], rng: random.Random, *, move_back: bool) -> None:
    index = rng.randrange(1, len(keys))
    before, after = keys[index - 1][0], keys[index][0]
    if move_back:
        other = rng.randrange(1, len(keys))
        gap = keys[other][0] - keys[other - 1][0]
        for later in keys[index:]:
            later[0] += gap
        down = before + gap
    else:
        down = before + (after - before) * rng.uniform(0.2, 0.8)
    keys.insert(index, [down, keys[index - 1][1]])


def edited_events(events: list[dict], kind: str, count: int, rng: random.Random) -> list[dict]:
    """``count`` keys added to or removed from a sample; the page's own gaps follow."""
    keys = [[event["down"], event["up"] - event["down"]] for event in events]
    for number in range(count):
        removes = kind.startswith("removed") or (kind.startswith("some") and number % 2 == 0)
        if removes:
            _remove_key(keys, rng, move_up=kind == "removed, rest moved up")
        else:
            _add_key(keys, rng, move_back=kind == "added, rest moved back")
    out = [
        {"key": "input", "down": round(down, 1), "up": round(down + hold, 1)}
        for down, hold in keys
    ]
    for event, flight in zip(out, _derived_flights(out), strict=True):
        event["flight"] = round(flight, 1)
    return out


def edit_copies(job: tuple) -> dict:
    """Of one typist's samples: how many edited copies are found, per kind and count."""
    person, split, device = job
    rng = random.Random(f"{SEED} {person.name} {device}")
    found: dict[tuple, list[int]] = {}
    for session in range(1, 9):
        for offset in DISJOINT_OFFSETS:
            events = sample_events(person, session, offset, device)
            original = copy_match.pattern_from_events(events)
            for _, scale, noise in EDIT_BASES:
                base = copied_events(events, scale, noise, 0.0, rng)
                for kind in EDIT_KINDS:
                    for count in EDIT_COUNTS:
                        probe = copy_match.pattern_from_events(
                            edited_events(base, kind, count, rng)
                        )
                        counts = found.setdefault((kind, count), [0, 0, 0])
                        counts[0] += copy_match.is_copy(probe, original)
                        # A client that leaves its own gaps out or garbles them.
                        down_only = copy_match.Pattern(down=probe.down)
                        counts[1] += copy_match.is_copy(down_only, original)
                        counts[2] += 1
    return {"device": device, "split": split, "found": found}


def short_copy_pairs(job: tuple) -> dict:
    """Human pairs flagged when samples are cut short, with and without lining up."""
    people, device, length = job
    rng = random.Random(SEED + length)
    patterns = [
        (p.name, copy_match.pattern_from_events(events[: length + 1]))
        for p in people
        for session in range(1, 9)
        for offset in DISJOINT_OFFSETS
        for events in [sample_events(p, session, offset, device)]
    ]
    pairs = [tuple(rng.sample(range(len(patterns)), 2)) for _ in range(SHORT_PAIRS)]
    flagged = []
    saved = copy_match.MIN_ALIGNED_GAPS
    try:
        # Patched in this process only: position by position, then lined up at any length.
        for minimum in (10**6, MIN_RHYTHM_POSITIONS):
            copy_match.MIN_ALIGNED_GAPS = minimum
            flagged.append(
                sum(copy_match.is_copy(patterns[a][1], patterns[b][1]) for a, b in pairs)
            )
    finally:
        copy_match.MIN_ALIGNED_GAPS = saved
    return {
        "capture": CAPTURES[device],
        "gaps": length,
        "pairs": len(pairs),
        "in_place": flagged[0],
        "lined_up": flagged[1],
    }


# --- short samples: the stricter similarity (R9d below FULL_GAPS gaps) --------

STRICT_LENGTHS = (10, 15, 20, 25, 30, 39)
STRICT_PAIRS = 1_000_000
# Random change of each gap in a replayed short sample.
SHORT_NOISE = (0.005, 0.01, 0.02, 0.03, 0.05, 0.10)


def _short_patterns(people: list[Person], device: str, gaps: int, per_word: bool) -> list:
    """(person, events, pattern) of samples that share no recorded repetition."""
    out = []
    reps = math.ceil((gaps + 1) / 10) if not per_word else REPS_PER_SENTENCE
    for person in people:
        for session in range(1, 9):
            for offset in range(0, REPS_PER_SESSION - reps + 1, reps):
                if per_word:
                    shifted = Person(person.name, person.reps[offset:] + person.reps[:offset])
                    events = input_events(shifted, session, VERIFICATION_SENTENCE, per_word=True)
                else:
                    events = sample_events(person, session, offset, device)
                events = events[: gaps + 1]
                out.append((person.name, events, copy_match.pattern_from_events(events)))
    return out


def _list_similarity(first: bytes, second: bytes) -> float:
    present = [(x, y) for x, y in zip(first, second, strict=False) if x and y]
    score = copy_match._similarity([x for x, _ in present], [y for _, y in present])
    return 0.0 if score is None else score


def short_human_pairs(job: tuple) -> dict:
    """The highest similarity of two different people's short samples, over random pairs."""
    people, device, length, per_word, pairs = job
    samples = _short_patterns(people, device, length, per_word)
    rng = random.Random(f"{SEED} strict {device} {length} {per_word}")
    highest, flagged, done = 0.0, 0, 0
    while done < pairs:
        first, second = rng.sample(samples, 2)
        if first[0] == second[0]:
            continue
        done += 1
        a, b = first[2], second[2]
        score = max(_list_similarity(a.down, b.down), _list_similarity(a.client, b.client))
        highest = max(highest, score)
        flagged += copy_match.is_copy(a, b)
    return {
        "capture": CAPTURES[device],
        "input": "word per event" if per_word else "per character",
        "gaps": min(length, len(samples[0][1]) - 1),
        "pairs": done,
        "max_similarity": highest,
        "flagged": flagged,
    }


def short_replays(job: tuple) -> dict:
    """Replayed short samples that are still found, exact, rescaled and randomly changed."""
    people, device, length, per_word = job
    rng = random.Random(f"{SEED} replay {device} {length} {per_word}")
    samples = _short_patterns(people, device, length, per_word)
    kinds = [("exact", 1.0, 0.0), ("x0.8", 0.8, 0.0), ("x1.25", 1.25, 0.0)]
    kinds += [(f"noise {noise:.1%}", 1.0, noise) for noise in SHORT_NOISE]
    found = {}
    for label, scale, noise in kinds:
        found[label] = sum(
            copy_match.is_copy(
                copy_match.pattern_from_events(copied_events(events, scale, noise, 0.0, rng)),
                original,
            )
            for _, events, original in samples
        ) / len(samples)
    return {
        "capture": CAPTURES[device],
        "input": "word per event" if per_word else "per character",
        "gaps": min(length, len(samples[0][1]) - 1),
        "samples": len(samples),
        "found": found,
    }


HONEST_VARIATION = (0.01, 0.02, 0.03, 0.05, 0.10, 0.12, 0.15, 0.17, 0.20, 0.30, 0.40)
HONEST_PAIRS = 5000
# (label, sample): two made-up people who share only what the sentence gives everyone.
HONEST_SAMPLES = (
    ("per character, long pauses between words, long sample", "characters", None),
    ("per character, long pauses between words, 30 gaps", "characters", 30),
    ("word at a time, time by word length", "words", None),
)


def honest_events(kind: str, variation: float, gaps: int | None, rng: random.Random) -> list:
    """One honest typist: the sentence's shared shape, each gap changed by the person."""
    if kind == "words":
        base = [120.0 * len(word) for word in VERIFICATION_SENTENCE.split()[1:]]
    else:
        base = [
            700.0 if before == " " or after == " " else 150.0
            for before, after in zip(VERIFICATION_SENTENCE, VERIFICATION_SENTENCE[1:])
        ]
    down, events = 0.0, []
    for gap in [0.0, *base[:gaps]]:
        down += gap * rng.lognormvariate(0, variation)
        stamp = round(down, 1)
        events.append({"key": "input", "down": stamp, "up": stamp})
    for event, flight in zip(events, _derived_flights(events), strict=True):
        event["flight"] = round(flight, 1)
    return events


def honest_pairs(job: tuple) -> dict:
    """Share of pairs of honest typists the rule flags, with the old and the new threshold."""
    label, kind, gaps, variation, pairs = job
    rng = random.Random(f"{SEED} honest {label} {variation}")
    drawn = [
        tuple(
            copy_match.pattern_from_events(honest_events(kind, variation, gaps, rng))
            for _ in range(2)
        )
        for _ in range(pairs)
    ]
    new = sum(copy_match.is_copy(a, b) for a, b in drawn)
    saved = copy_match.SHORT_COPY_SIMILARITY
    try:
        # Patched in this process only.
        copy_match.SHORT_COPY_SIMILARITY = copy_match.COPY_SIMILARITY
        old = sum(copy_match.is_copy(a, b) for a, b in drawn)
    finally:
        copy_match.SHORT_COPY_SIMILARITY = saved
    return {
        "sample": label,
        "gaps": len(drawn[0][0].down) - 1,
        "variation": variation,
        "old": old / pairs,
        "new": new / pairs,
    }


def strict_analysis(people: list[Person], executor=None) -> dict:
    """The numbers behind ``SHORT_COPY_SIMILARITY``, and what it means for honest typists."""
    human_jobs = [
        (people, device, length, False, STRICT_PAIRS)
        for device in CAPTURES
        for length in STRICT_LENGTHS
    ]
    human_jobs += [(people, "phone", length, True, STRICT_PAIRS) for length in (20, 24)]
    replay_jobs = [
        (people, device, length, False)
        for device in CAPTURES
        for length in STRICT_LENGTHS
        if length >= MIN_RHYTHM_POSITIONS
    ]
    replay_jobs.append((people, "phone", 24, True))
    honest_jobs = [
        (label, kind, gaps, variation, HONEST_PAIRS)
        for label, kind, gaps in HONEST_SAMPLES
        for variation in HONEST_VARIATION
    ]
    run = executor.map if executor else map
    humans = run(short_human_pairs, human_jobs)
    replays = run(short_replays, replay_jobs)
    honest = run(honest_pairs, honest_jobs)
    return {"humans": list(humans), "replays": list(replays), "honest": list(honest)}


def render_strict(report: dict) -> list[str]:
    strict = report["short_strict"]
    lines = [
        "",
        f"## Short samples: the stricter similarity ({copy_match.SHORT_COPY_SIMILARITY}, "
        f"below {copy_match.FULL_GAPS} gaps)",
        "",
        "| capture | input | gaps | different-person pairs | highest similarity | flagged |",
        "|---|---|---|---|---|---|",
    ]
    for r in strict["humans"]:
        lines.append(
            f"| {r['capture']} | {r['input']} | {r['gaps']} | {r['pairs']} "
            f"| {r['max_similarity']:.5f} | {r['flagged']} |"
        )
    lines += ["", "Replayed short samples still found:", ""]
    for r in strict["replays"]:
        shares = ", ".join(f"{label} {share:.1%}" for label, share in r["found"].items())
        lines.append(
            f"- {r['capture']}, {r['input']}, {r['gaps']} gaps ({r['samples']} samples): {shares}"
        )
    lines += [
        "",
        "Two honest synthetic typists who share the sentence's shape, share of pairs flagged",
        "(for the documentation, not a rule):",
        "",
        "| sample | gaps | per-person variation | old threshold | new threshold |",
        "|---|---|---|---|---|",
    ]
    for r in strict["honest"]:
        lines.append(
            f"| {r['sample']} | {r['gaps']} | {r['variation']:.0%} "
            f"| {r['old']:.2%} | {r['new']:.2%} |"
        )
    return lines


def merged_edit_rows(jobs: list[dict]) -> list[dict]:
    totals: dict[tuple, list[int]] = {}
    for job in jobs:
        for (kind, count), counts in job["found"].items():
            key = (CAPTURES[job["device"]], job["split"], kind, count)
            total = totals.setdefault(key, [0, 0, 0])
            for index, value in enumerate(counts):
                total[index] += value
    return [
        {
            "capture": capture,
            "split": split,
            "kind": kind,
            "edits": count,
            "found": hits,
            "found_down_only": down,
            "copies": copies,
        }
        for (capture, split, kind, count), (hits, down, copies) in totals.items()
    ]


def copy_analysis(job: tuple) -> dict:
    """How close two different human samples get, against how close a copy stays."""
    people, tuning, device = job
    method = CAPTURES[device]
    kind = "desktop" if device == "desktop" else "mobile"

    def profile(events: list[dict]) -> dict:
        return build_keystroke_profile(events, kind, capture_method=method)

    samples = [
        (p.name, session, events, profile(events))
        for p in people
        for session in range(1, 9)
        for offset in DISJOINT_OFFSETS
        for events in [sample_events(p, session, offset, device)]
    ]
    groups = {
        "same subject, same session": ([], [], []),
        "different subjects": ([], [], []),
    }
    flagged = checked = 0
    # [flagged, pairs]; the same person counts across sessions too.
    by_person = {"same person": [0, 0], "different people": [0, 0]}
    by_split = {"tuning": [0, 0], "heldout": [0, 0], "one of each": [0, 0]}
    patterns = [copy_match.pattern_from_events(events) for _, _, events, _ in samples]
    for i, (name, session, _, first) in enumerate(samples):
        for j, (other_name, other_session, _, second) in enumerate(samples[i + 1 :], i + 1):
            checked += 1
            hit = copy_match.is_copy(patterns[j], patterns[i])
            flagged += hit
            sides = (name in tuning) + (other_name in tuning)
            for counts in (
                by_person["same person" if name == other_name else "different people"],
                by_split[("heldout", "one of each", "tuning")[sides]],
            ):
                counts[0] += hit
                counts[1] += 1
            if name != other_name:
                group = groups["different subjects"]
            elif session == other_session:
                group = groups["same subject, same session"]
            else:
                continue
            group[0].append(comparable_rhythm_similarity(first, second))
            group[1].append(relative_difference(first["rhythm"], second["rhythm"]))
            group[2].append(down_gap_similarity(first, second))
    human = [
        {
            "pairs_of": name,
            "similarity": quantiles([s for s in similarity if s is not None]),
            "difference": quantiles(difference),
            "down_gap_similarity": quantiles([s for s in downs if s is not None]),
        }
        for name, (similarity, difference, downs) in groups.items()
    ]
    closest_similarity = max(h["similarity"]["max"] for h in human)
    closest_difference = min(h["difference"]["min"] for h in human)
    # Halfway between the closest human pair and an exact copy (similarity 1, difference 0).
    similarity_threshold = (1 + closest_similarity) / 2
    difference_threshold = closest_difference / 2

    rng = random.Random(SEED)
    copies = []
    for label, scale, noise, offset_ms in COPY_KINDS:
        similarity, difference, downs = [], [], []
        caught = 0
        for (_, _, events, original), pattern in zip(samples, patterns, strict=True):
            replayed = copied_events(events, scale, noise, offset_ms, rng)
            copy = profile(replayed)
            caught += copy_match.is_copy(copy_match.pattern_from_events(replayed), pattern)
            downs.append(down_gap_similarity(original, copy))
            similarity.append(comparable_rhythm_similarity(original, copy))
            difference.append(relative_difference(original["rhythm"], copy["rhythm"]))
        copies.append(
            {
                "copy": label,
                "shipped_caught": caught / len(samples),
                "down_gap_similarity_min": min(downs),
                "similarity_median": quantiles(similarity)["median"],
                "similarity_min": min(similarity),
                # 1e-9: an exact copy can come out a rounding error under 1.
                "similarity_caught": sum(s >= similarity_threshold - 1e-9 for s in similarity)
                / len(similarity),
                "difference_median": quantiles(difference)["median"],
                "difference_max": max(difference),
                "difference_caught": sum(d <= difference_threshold for d in difference)
                / len(difference),
            }
        )
    return {
        "capture": method,
        "shipped_human_pairs": checked,
        "shipped_human_flagged": flagged,
        "shipped_flagged_by_person": by_person,
        "shipped_flagged_by_split": by_split,
        "samples": len(samples),
        "reps_per_sentence": REPS_PER_SENTENCE,
        "human": human,
        "similarity_threshold": similarity_threshold,
        "similarity_margin": similarity_threshold - closest_similarity,
        "difference_threshold": difference_threshold,
        "difference_margin": closest_difference - difference_threshold,
        "copies": copies,
    }


SCRIPTED_SAMPLES = 1000
SCRIPTED_DURATION_S = 20.0
GAP_SHAPES = (
    [("constant", "uniform", 0.0)]
    + [(f"uniform noise {p:.0%}", "uniform", p) for p in (0.02, 0.05, 0.10, 0.20, 0.40)]
    + [(f"normal CV {p}", "normal", p) for p in (0.05, 0.1, 0.2)]
)
DURATIONS_S = (1, 2, 3, 5)


def scripted_events(shape: str, amount: float, duration_s: float, rng: random.Random) -> list:
    """A generated sentence whose first-to-last timestamp is exactly the given duration."""
    raw = [
        1 + rng.uniform(-amount, amount)
        if shape == "uniform"
        else max(0.01, rng.gauss(1.0, amount))
        for _ in range(len(VERIFICATION_SENTENCE) - 1)
    ]
    unit_ms = duration_s * 1000 / sum(raw)
    events = [{"key": "input", "down": 0.0, "up": 0.0, "flight": 0.0}]
    now = 0.0
    for value in raw:
        gap = value * unit_ms
        now += gap
        events.append({"key": "input", "down": now, "up": now, "flight": gap})
    events[-1]["down"] = events[-1]["up"] = duration_s * 1000.0
    return events


def scripted_catch(thresholds: list[dict]) -> dict:
    """Catch rates on scripted samples, with today's and with the largest safe thresholds."""
    lowest = {
        measure: min(
            (r["largest_safe"] for r in thresholds if r["measure"] == measure), default=current
        )
        for measure, current in (
            ("flight_cv", MIN_FLIGHT_CV),
            ("duration_ms", MIN_TYPING_DURATION_MS),
        )
    }
    settings = {
        "current": (MIN_FLIGHT_CV, MIN_TYPING_DURATION_MS),
        "largest safe": (lowest["flight_cv"], lowest["duration_ms"]),
        **{f"variation {t}": (t, MIN_TYPING_DURATION_MS) for t in CV_CANDIDATES},
    }
    cases = [(name, shape, amount, SCRIPTED_DURATION_S) for name, shape, amount in GAP_SHAPES]
    cases += [(f"duration {d} s", "uniform", 0.40, d) for d in DURATIONS_S]
    rows = []
    for setting, (min_cv, min_duration) in settings.items():
        # Patched in this process only, to run the app's own functions at another threshold.
        saved = validation.MIN_FLIGHT_CV, validation.MIN_TYPING_DURATION_MS
        validation.MIN_FLIGHT_CV, validation.MIN_TYPING_DURATION_MS = min_cv, min_duration
        try:
            rng = random.Random(SEED)
            for name, shape, amount, duration in cases:
                hits = [0, 0, 0]
                for _ in range(SCRIPTED_SAMPLES):
                    events = scripted_events(shape, amount, duration, rng)
                    profile = build_keystroke_profile(events, "mobile", None, 0, "input_timing")
                    hits[0] += validation.is_synthetic_keystroke_rhythm(events)
                    hits[1] += validation.is_too_fast_typing(events)
                    hits[2] += bool(validation.keystroke_risk_factors_from_profile(profile))
                rows.append(
                    {
                        "setting": setting,
                        "sample": name,
                        "synthetic": hits[0] / SCRIPTED_SAMPLES,
                        "too_fast": hits[1] / SCRIPTED_SAMPLES,
                        "profile_any": hits[2] / SCRIPTED_SAMPLES,
                    }
                )
        finally:
            validation.MIN_FLIGHT_CV, validation.MIN_TYPING_DURATION_MS = saved
    return {"thresholds": settings, "rows": rows}


def split_subjects(people: list[Person]) -> tuple[list[str], list[str]]:
    """The simulator's seeded split: banned pool tunes; legit pool and extremes are held out."""
    cast = Cast(people)
    tuning = sorted(p.name for p in cast.banned_pool)
    heldout = sorted(p.name for p in [*cast.legit_pool, *cast.extremes])
    return tuning, heldout


def run_evaluation(
    people: list[Person],
    tuning: list[str],
    heldout: list[str],
    *,
    returning: int = RETURNING,
    innocent: int = INNOCENT,
    workers: int = 2,
    designs: tuple[float, ...] = DESIGNS,
) -> dict:
    common = (people, tuning, heldout)
    jobs = [(*common, device, returning, innocent, designs) for device in CAPTURES]
    copy_jobs = [(people, set(tuning), device) for device in CAPTURES]
    edit_jobs = [
        (person, "tuning" if person.name in tuning else "heldout", device)
        for device in CAPTURES
        for person in people
        if person.name in tuning or person.name in heldout
    ]
    short_jobs = [
        ([p for p in people if p.name in tuning], device, length)
        for device in CAPTURES
        for length in SHORT_LENGTHS
    ]
    # Desktop without holds is the fallback for profiles stored before holds were.
    shipped_jobs = [
        (*common, device, returning, innocent, pool, with_holds)
        for device, with_holds in (("desktop", True), ("desktop", False), ("phone", True))
        for pool in SHIPPED_POOLS
    ]
    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as executor:
            running = executor.map(evaluate, jobs)
            copying = executor.map(copy_analysis, copy_jobs)
            shipping = executor.map(shipped, shipped_jobs)
            editing = executor.map(edit_copies, edit_jobs)
            shortening = executor.map(short_copy_pairs, short_jobs)
            strict = strict_analysis(people, executor)
            results, copies = list(running), list(copying)
            shipped_rows = list(shipping)
            edits, short_pairs = list(editing), list(shortening)
    else:
        strict = strict_analysis(people)
        results = [evaluate(job) for job in jobs]
        copies = [copy_analysis(job) for job in copy_jobs]
        shipped_rows = [shipped(job) for job in shipped_jobs]
        edits = [edit_copies(job) for job in edit_jobs]
        short_pairs = [short_copy_pairs(job) for job in short_jobs]
    rows = [row for device_rows in results for row in device_rows] + shipped_rows
    thresholds = script_thresholds(people)
    return {
        "seed": SEED,
        "budget": BUDGET,
        "trials_per_setting": {"returning": returning, "innocent": innocent},
        "tuning_subjects": tuning,
        "heldout_subjects": heldout,
        "rows": rows,
        "derived_thresholds": derived_thresholds(rows),
        "module_thresholds": {
            "HOLDS_AND_GAPS_THRESHOLDS": rhythm_match.HOLDS_AND_GAPS_THRESHOLDS,
            "GAPS_ONLY_THRESHOLDS": rhythm_match.GAPS_ONLY_THRESHOLDS,
        },
        "script_thresholds": thresholds,
        "short_samples": short_samples(people),
        "scripted": scripted_catch(thresholds),
        "copies": copies,
        "edited_copies": merged_edit_rows(edits),
        "short_copy_pairs": short_pairs,
        "short_strict": strict,
        "copy_setting": {
            "max_edits": copy_match.MAX_EDITS,
            "min_aligned_gaps": copy_match.MIN_ALIGNED_GAPS,
            "similarity": copy_match.COPY_SIMILARITY,
        },
    }


def render_edited(report: dict) -> list[str]:
    lines = [
        "",
        "## Copies with key events added or removed",
        "",
        f"Setting: {report['copy_setting']}. Each row covers exact, x1.25 and 2% noise bases.",
        "",
        "| capture | split | edit | events | found | found from the server gaps alone |",
        "|---|---|---|---|---|---|",
    ]
    for r in report["edited_copies"]:
        lines.append(
            f"| {r['capture']} | {r['split']} | {r['kind']} | {r['edits']} "
            f"| {r['found']} of {r['copies']} | {r['found_down_only']} of {r['copies']} |"
        )
    lines.append("")
    for c in report["copies"]:
        flagged = ", ".join(
            f"{split} {hits} of {pairs}"
            for split, (hits, pairs) in c["shipped_flagged_by_split"].items()
        )
        lines.append(f"Human pairs flagged ({c['capture']}), by split: {flagged}.")
    lines += [
        "",
        "Samples cut short (tuning subjects, random human pairs):",
        "",
        "| capture | gaps | pairs | flagged position by position | flagged when lined up too |",
        "|---|---|---|---|---|",
    ]
    for r in report["short_copy_pairs"]:
        lines.append(
            f"| {r['capture']} | {r['gaps']} | {r['pairs']} | {r['in_place']} | {r['lined_up']} |"
        )
    return lines + render_strict(report)


def render(report: dict) -> str:
    lines = [
        "# Typing rhythm evaluation",
        "",
        f"Seed {report['seed']}. Per setting and split: "
        f"{report['trials_per_setting']['returning']} returning and "
        f"{report['trials_per_setting']['innocent']} innocent trials. "
        f"False-rate budget {report['budget']:.0%}.",
        f"Tuning subjects ({len(report['tuning_subjects'])}): "
        f"{', '.join(report['tuning_subjects'])}",
        f"Held-out subjects ({len(report['heldout_subjects'])}): "
        f"{', '.join(report['heldout_subjects'])}",
        "Member pools are drawn from all other subjects.",
        f"Derived thresholds (tuning only, design {SHIPPED_DESIGN:.0%}, per pool size): "
        f"{report['derived_thresholds']}; in rhythm_match: {report['module_thresholds']}.",
    ]
    for device in CAPTURES:
        lines += [
            "",
            f"## {device} ({CAPTURES[device]})",
            "",
            "| method | features | pool | design | tune catch | tune false | held catch "
            "| held false | threshold |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for r in report["rows"]:
            if r["device"] != device:
                continue
            threshold = "rank" if r["threshold"] is None else f"{r['threshold']:.3f}"
            lines.append(
                f"| {r['method']} | {r['features']} | {r['pool']} "
                f"| {'-' if r['design'] is None else format(r['design'], '.0%')} "
                f"| {r['tuning_catch']:.1%} "
                f"| {r['tuning_false']:.1%} | {r['heldout_catch']:.1%} "
                f"| {r['heldout_false']:.1%} | {threshold} |"
            )
    lines += [
        "",
        "## Script-detection thresholds against recorded humans",
        "",
        "| capture | measure | samples | min | p1 | p5 | current | humans flagged "
        "| largest safe (min x 0.75) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in report["script_thresholds"]:
        lines.append(
            f"| {r['capture']} | {r['measure']} | {r['samples']} | {r['min']:.3f} "
            f"| {r['p1']:.3f} | {r['p5']:.3f} | {r['current']} | {r['flagged']} "
            f"| {r['largest_safe']:.3f} |"
        )
    lines.append("")
    for t in map(str, CV_CANDIDATES):
        flagged = ", ".join(
            f"{r['capture']} {r['flagged_below'][t]}"
            for r in report["script_thresholds"]
            if r["measure"] == "flight_cv"
        )
        lines.append(f"Recorded humans flagged at variation below {t}: {flagged}.")
    lines += [
        "",
        "## Few gaps (phone-style), timing variation of recorded humans",
        "",
        "| kind | gaps | samples | min | p1 | p5 | flagged below 0.08 / 0.12 / 0.15 |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in report["short_samples"]:
        lines.append(
            f"| {r['kind']} | {r['gaps']} | {r['samples']} | {r['min']:.3f} | {r['p1']:.3f} "
            f"| {r['p5']:.3f} | {' / '.join(str(v) for v in r['flagged'].values())} |"
        )
    lines += [
        "",
        "## Shipped method beside today's rule, same trials (catch/false)",
        "",
        "| capture | features | pool | new tuning | today tuning | new held-out "
        "| today held-out | condition |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in report["rows"]:
        if r["method"] != "shipped":
            continue
        cells = " | ".join(
            f"{r[p + 'catch']:.1%} / {r[p + 'false']:.1%}"
            for p in ("tuning_", "today_tuning_", "heldout_", "today_heldout_")
        )
        lines.append(
            f"| {r['device']} | {r['features']} | {r['pool']} | {cells} | {r['condition']} |"
        )
    lines += ["", "## Scripted samples caught", ""]
    for name, (cv, duration) in report["scripted"]["thresholds"].items():
        lines.append(f"- {name}: variation below {cv:.3f}, duration below {duration:.0f} ms")
    lines += [
        f"- {SCRIPTED_SAMPLES} samples a row; gap-shape rows last {SCRIPTED_DURATION_S:.0f} s; "
        "duration rows use 40% uniform noise.",
        "",
        "| thresholds | scripted sample | synthetic rhythm | too fast | profile check (either) |",
        "|---|---|---|---|---|",
    ]
    for r in report["scripted"]["rows"]:
        lines.append(
            f"| {r['setting']} | {r['sample']} | {r['synthetic']:.1%} | {r['too_fast']:.1%} "
            f"| {r['profile_any']:.1%} |"
        )
    lines += ["", "## Copied samples"]
    for c in report["copies"]:
        lines += [
            "",
            f"### {c['capture']}",
            "",
            f"{c['samples']} sentence samples, each {c['reps_per_sentence']} consecutive "
            "different repetitions; samples share no repetition. None repeats one repetition.",
            "",
            "| human pairs | measure | pairs | min | p0.1 | p1 | median | p99 | p99.9 | max |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        for h in c["human"]:
            for measure in ("similarity", "difference", "down_gap_similarity"):
                q = h[measure]
                cells = " | ".join(
                    f"{q[k]:.4f}"
                    for k in ("min", "p0.1", "p1", "median", "p99", "p99.9", "max")
                )
                lines.append(f"| {h['pairs_of']} | {measure} | {q['pairs']} | {cells} |")
        lines += [
            "",
            f"Copy if similarity >= {c['similarity_threshold']:.4f} (margin to the closest "
            f"human pair {c['similarity_margin']:.4f}); or if difference <= "
            f"{c['difference_threshold']:.4f} (margin {c['difference_margin']:.4f}).",
            "",
            f"`is_copy` flags {c['shipped_human_flagged']} of "
            f"{c['shipped_human_pairs']} pairs of different human samples; share of each copy "
            "caught: "
            + ", ".join(f"{r['copy']} {r['shipped_caught']:.1%}" for r in c["copies"])
            + ".",
            "Flagged by either vector: "
            + ", ".join(
                f"{who} {hits} of {pairs} pairs"
                for who, (hits, pairs) in c["shipped_flagged_by_person"].items()
            )
            + ".",
            "Lowest key-down gap similarity of each copy: "
            + ", ".join(f"{r['copy']} {r['down_gap_similarity_min']:.4f}" for r in c["copies"])
            + ".",
            "",
            "| copy | similarity median | similarity min | caught | difference median "
            "| difference max | caught |",
            "|---|---|---|---|---|---|---|",
        ]
        for r in c["copies"]:
            lines.append(
                f"| {r['copy']} | {r['similarity_median']:.4f} | {r['similarity_min']:.4f} "
                f"| {r['similarity_caught']:.1%} | {r['difference_median']:.4f} "
                f"| {r['difference_max']:.4f} | {r['difference_caught']:.1%} |"
            )
    lines += render_edited(report)
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    parser.add_argument(
        "--design",
        type=float,
        nargs="+",
        default=list(DESIGNS),
        help="design false rates for manhattan-znorm",
    )
    args = parser.parse_args()
    if not args.dataset.is_file():
        print(f"dataset not found: {args.dataset}", file=sys.stderr)
        return 2
    started = time.monotonic()
    people = load_people(args.dataset)
    report = run_evaluation(
        people,
        *split_subjects(people),
        workers=min(12, os.cpu_count() or 1),
        designs=tuple(sorted({*args.design, SHIPPED_DESIGN})),
    )
    text = render(report)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "latest.md").write_text(text, encoding="utf-8")
    (args.out / "latest.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(text)
    print(f"runtime: {time.monotonic() - started:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
