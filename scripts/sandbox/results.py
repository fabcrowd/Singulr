"""Everything the run observes, saved as it goes so that a crash loses nothing."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from scripts.sandbox import guard


class Results:
    def __init__(self, path: Path = guard.RESULTS_FILE) -> None:
        self.path = path
        self.data = {"steps": [], "messages": [], "floods": [], "notes": []}
        self._lock = threading.RLock()

    @classmethod
    def load(cls, path: Path = guard.RESULTS_FILE) -> Results:
        results = cls(path)
        if path.exists():
            results.data |= json.loads(path.read_text("utf-8"))
        return results

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        text = guard.mask(json.dumps(self.data, indent=1), guard.secrets_to_mask())
        self.path.write_text(text, encoding="utf-8")

    def _add(self, key: str, item) -> None:
        with self._lock:
            self.data[key].append(item)
            self._save()

    def step(
        self, name: str, expected: str, actual: str, *, ok: bool | None = None,
        detail: str = "", to_bot: float | None = None, to_decision: float | None = None,
    ) -> None:
        passed = expected == actual if ok is None else ok
        self._add("steps", {
            "name": name, "expected": expected, "actual": actual, "ok": passed,
            "detail": detail, "to_bot": to_bot, "to_decision": to_decision,
        })
        guard.say(f"[{'PASS' if passed else 'FAIL'}] {name}: expected {expected}, got {actual}")

    def message(self, to: str, text: str, buttons: list[str]) -> None:
        self._add("messages", {"to": to, "text": text, "buttons": buttons})

    def flood(self, seconds: int, where: str) -> None:
        self._add("floods", {"seconds": seconds, "where": where, "at": time.strftime("%H:%M:%S")})
        guard.say(f"flood wait of {seconds}s on {where}")

    def note(self, text: str) -> None:
        self._add("notes", text)
        guard.say(text)
