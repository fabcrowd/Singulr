"""What the sandbox remembers between commands. No token, hash or key goes in here."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.sandbox import guard

# The only keys state.json may hold; anything else is refused rather than written.
STATE_KEYS = frozenset(
    {"accounts", "bot_username", "bot_id", "port", "public_host", "app_pid", "group_id",
     "invite", "group_used", "bot_create_log"}
)


def load_state(path: Path = guard.STATE_FILE) -> dict:
    if not path.exists():
        return {"accounts": {}}
    return {"accounts": {}} | json.loads(path.read_text("utf-8"))


def save_state(state: dict, path: Path = guard.STATE_FILE) -> None:
    unknown = set(state) - STATE_KEYS
    if unknown:
        raise ValueError(f"not a state key: {sorted(unknown)}")
    text = json.dumps(state, indent=2)
    if guard.mask(text, guard.secrets_to_mask()) != _phones_masked(text):
        raise ValueError("the state would contain a token or a hash")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _phones_masked(text: str) -> str:
    """Test phone numbers are allowed in the state: they are needed to reuse an account."""
    return guard._PHONE.sub(r"...\1", text)
