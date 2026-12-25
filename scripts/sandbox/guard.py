"""The hard limits of the sandbox: test servers only, and no secret in any output."""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SANDBOX = REPO / "cache" / "sandbox"
KEY_FILE = SANDBOX / "telegram_api.env"
APP_ENV = SANDBOX / "app.env"
STATE_FILE = SANDBOX / "state.json"
RESULTS_FILE = SANDBOX / "results.json"
REPORT_FILE = SANDBOX / "report.md"
SESSIONS = SANDBOX / "sessions"

TEST_DC_ID = 2
TEST_DC_IP = "149.154.167.40"
TEST_DC_PORT = 443
TEST_CODE = str(TEST_DC_ID) * 5
TEST_PHONE = re.compile(r"99966[1-3]\d{4}")
TEST_BOT_API = "https://api.telegram.org/bot{token}/test"

_BOT_TOKEN = re.compile(r"\d{5,}:[A-Za-z0-9_-]{30,}")
_LONG_HEX = re.compile(r"\b[0-9a-fA-F]{32,}\b")
_PHONE = re.compile(r"\+?99966\d(\d{4})")
_LINK_TOKEN = re.compile(r"(token=)[A-Za-z0-9_.-]+")


class Refused(RuntimeError):
    """The driver will not do this: it could reach Telegram's production servers."""


def check_phone(phone: str) -> str:
    """Only test numbers of the data center the client is connected to."""
    if not TEST_PHONE.fullmatch(phone) or phone[5] != str(TEST_DC_ID):
        raise Refused("the phone number is not a test number of data center 2")
    return phone


def check_session(session) -> None:
    """The client's session must point at the test data center before anything is sent."""
    found = (session.dc_id, session.server_address, session.port)
    if found != (TEST_DC_ID, TEST_DC_IP, TEST_DC_PORT):
        raise Refused(f"the client is not set to the test data center: {found}")


def check_bot_api(url: str) -> None:
    if url != TEST_BOT_API:
        raise Refused("TELEGRAM_API_BASE_URL is not the Bot API test form")


def mask(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Remove tokens and hashes; keep the last four digits of a test phone number."""
    for secret in secrets:
        if len(secret) >= 8:
            text = text.replace(secret, "<secret>")
    text = _BOT_TOKEN.sub("<bot-token>", text)
    text = _LINK_TOKEN.sub(r"\1<link-token>", text)
    text = _LONG_HEX.sub("<hex>", text)
    return _PHONE.sub(r"...\1", text)


def read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines of an env file; an absent file is empty."""
    if not path.exists():
        return {}
    pairs = {}
    for line in path.read_text("utf-8-sig").splitlines():
        name, sep, value = line.partition("=")
        if sep and not name.lstrip().startswith("#"):
            pairs[name.strip()] = value.strip().strip("\"'")
    return pairs


def api_key_status(path: Path = KEY_FILE) -> dict[str, bool]:
    """Whether each half of the owner's API key is filled in; never its value."""
    values = read_env(path)
    return {name: bool(values.get(name)) for name in ("TG_API_ID", "TG_API_HASH")}


def secrets_to_mask() -> tuple[str, ...]:
    """Every value the sandbox holds that must not reach a report or the console."""
    keys, app = read_env(KEY_FILE), read_env(APP_ENV)
    found = (keys.get("TG_API_HASH"), app.get("BOT_TOKEN"), app.get("ADMIN_API_KEY"))
    return tuple(value for value in found if value)


def say(text: str) -> None:
    """The only way the driver prints."""
    safe = mask(str(text), secrets_to_mask())
    print(safe.encode("ascii", "replace").decode(), flush=True)
