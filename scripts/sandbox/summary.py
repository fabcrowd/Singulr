"""The report: what was expected, what happened, how long it took, what went wrong."""

from __future__ import annotations

from statistics import median

from scripts.sandbox import guard
from scripts.sandbox.results import Results

LOG_MARKS = (" ERROR ", " WARNING ", "ERROR:", "WARNING:", "Traceback", "Exception")


def _cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "/")


def timing_line(steps: list[dict], key: str, what: str) -> str:
    values = [s[key] for s in steps if s.get(key) is not None]
    if not values:
        return f"- {what}: no measurement"
    return (
        f"- {what}: median {median(values):.1f}s, worst {max(values):.1f}s "
        f"({len(values)} measured)"
    )


def table(steps: list[dict]) -> list[str]:
    rows = ["| Step | Expected | Actual | Result |", "|---|---|---|---|"]
    rows += [
        f"| {_cell(s['name'])} | {_cell(s['expected'])} | {_cell(s['actual'])} | "
        f"{'pass' if s['ok'] else 'FAIL'} |"
        for s in steps
    ]
    return rows


def log_errors() -> list[str]:
    found: dict[str, int] = {}
    for path in sorted(guard.SANDBOX.glob("app-*.log")):
        for line in path.read_text("utf-8", errors="replace").splitlines():
            if any(mark in line for mark in LOG_MARKS):
                short = f"{path.name}: {line[:400]}"
                found[short] = found.get(short, 0) + 1
    return [f"- {line}" + (f" (x{n})" if n > 1 else "") for line, n in list(found.items())[:200]]


def render(data: dict) -> str:
    steps = data["steps"]
    failed = [s for s in steps if not s["ok"]]
    lines = [
        "# Sandbox stress test (Telegram test servers)", "",
        f"{len(steps)} steps, {len(steps) - len(failed)} passed, {len(failed)} failed.", "",
        *table(steps), "", "## Timings", "",
        timing_line(steps, "to_bot", "join request to the bot's message"),
        timing_line(steps, "to_decision", "bot's message to the page's decision (with typing)"),
        "", "## Failed steps", "",
        *[f"- {s['name']}: {s['detail']}" for s in failed],
        "", "## Flood waits", "",
        *[f"- {f['at']} {f['seconds']}s: {f['where']}" for f in data["floods"]],
        "", "## Notes", "", *[f"- {note}" for note in data["notes"]],
        "", "## Every distinct bot message (judge the wording here)", "",
        *_distinct(data["messages"]),
        "", "## Step details", "",
        *[f"- {s['name']}: {s['detail']}" for s in steps if s["detail"]],
        "", "## Errors and warnings in the app's log", "", *log_errors(),
    ]
    return guard.mask("\n".join(lines) + "\n", guard.secrets_to_mask())


def _distinct(messages: list[dict]) -> list[str]:
    seen: dict[tuple[str, str], int] = {}
    for message in messages:
        key = (message["to"], _cell(message["text"]))
        seen[key] = seen.get(key, 0) + 1
    return [f"- to {to} (x{count}): {text}" for (to, text), count in seen.items()]


def report() -> int:
    results = Results.load()
    text = render(results.data)
    guard.REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    guard.REPORT_FILE.write_text(text, encoding="utf-8")
    for row in table(results.data["steps"]):
        guard.say(row)
    guard.say(f"report written to {guard.REPORT_FILE}")
    return 0
