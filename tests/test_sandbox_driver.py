"""The pure parts of the sandbox driver. Nothing here contacts Telegram."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts.sandbox import expected, guard, state  # noqa: E402

TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1"
HASH = "0123456789abcdef0123456789abcdef"


def _session(dc=2, ip="149.154.167.40", port=443):
    return SimpleNamespace(dc_id=dc, server_address=ip, port=port)


def test_test_data_center_is_accepted():
    guard.check_session(_session())


@pytest.mark.parametrize(
    "session",
    [_session(ip="149.154.167.51"), _session(ip="149.154.167.50"), _session(dc=4),
     _session(port=80)],
)
def test_any_other_address_is_refused(session):
    with pytest.raises(guard.Refused):
        guard.check_session(session)


@pytest.mark.parametrize("phone", ["9996620000", "9996629999"])
def test_test_numbers_are_accepted(phone):
    assert guard.check_phone(phone) == phone


@pytest.mark.parametrize(
    "phone",
    ["15551234567", "+9996621234", "999662123", "99966212345", "9996641234", "9996611234"],
)
def test_other_numbers_are_refused(phone):
    with pytest.raises(guard.Refused):
        guard.check_phone(phone)


def test_only_the_bot_api_test_form_is_accepted():
    guard.check_bot_api("https://api.telegram.org/bot{token}/test")
    for url in ("", "https://api.telegram.org/bot", "https://api.telegram.org/bot{token}"):
        with pytest.raises(guard.Refused):
            guard.check_bot_api(url)


def test_masking():
    text = (
        f"POST https://api.telegram.org/bot{TOKEN}/test/getMe key={HASH} "
        "phone 9996621234 http://127.0.0.1/verify?token=abc.def-123 secret-value-xyz"
    )
    masked = guard.mask(text, ("secret-value-xyz",))
    for leaked in (TOKEN, HASH, "999662", "abc.def-123", "secret-value-xyz"):
        assert leaked not in masked
    assert "...1234" in masked


def test_state_keeps_test_numbers(tmp_path):
    path = tmp_path / "state.json"
    kept = {"accounts": {"admin": {"phone": "9996621234", "user_id": 5}}, "port": 1}
    state.save_state(kept, path)
    assert state.load_state(path) == kept


@pytest.mark.parametrize(
    "bad",
    [{"accounts": {}, "bot_token": TOKEN}, {"accounts": {}, "bot_username": TOKEN},
     {"accounts": {"a": {"hash": HASH}}}],
)
def test_state_never_holds_a_token_or_hash(tmp_path, bad):
    path = tmp_path / "state.json"
    with pytest.raises(ValueError):
        state.save_state(bad, path)
    assert not path.exists()


def test_key_status_reports_presence_only(tmp_path):
    path = tmp_path / "keys.env"
    path.write_text("# comment\nTG_API_ID=\nTG_API_HASH=abc\n", encoding="utf-8")
    assert guard.api_key_status(path) == {"TG_API_ID": False, "TG_API_HASH": True}


def _balanced_column() -> dict[str, str]:
    text = (REPO / "tests" / "e2e" / "EXPECTATIONS.md").read_text("utf-8")
    rows = re.findall(r"^\| (R\w+) \|[^|]*\|[^|]*\|([^|]*)\|", text, re.MULTILINE)
    return {name: cell.strip() for name, cell in rows}


def test_expected_table_matches_expectations():
    column = _balanced_column()
    for rule, outcome in expected.BALANCED.items():
        assert rule in column, f"{rule} is not a rule of EXPECTATIONS.md"
        assert column[rule].split()[0].rstrip(";,") == outcome, f"{rule}: {column[rule]}"


def _seen(**changes):
    values = {"visitor_id": "fp", "device_token": "t", "profile": "p", "address": "a"}
    return expected.Seen(**(values | changes))


def _ledger():
    ledger = expected.Ledger()
    ledger.ban(1, _seen())
    return ledger


@pytest.mark.parametrize(
    ("user", "seen", "member_fp", "outcome"),
    [
        (1, _seen(), None, "DENY"),  # E0
        (2, _seen(), None, "DENY"),  # E1
        (2, _seen(device_token="n"), None, "DENY"),  # E2, R3
        (2, _seen(device_token="n"), "fp", "HOLD"),  # E2, R3b
        (2, _seen(device_token="n", address="b"), None, "HOLD"),  # E3, R4a
        (2, _seen(device_token="n", address="b"), "fp", "ADMIT+NOTE"),  # E3, R4b
        (2, _seen(device_token="n", visitor_id="other"), None, "HOLD"),  # E4, R5b
        (2, _seen(device_token="n", visitor_id="other", profile="q"), None, "ADMIT+NOTE"),
        (2, _seen(device_token="n", visitor_id="other", address="b"), None, "ADMIT"),
    ],
)
def test_ladder_expectations(user, seen, member_fp, outcome):
    ledger = _ledger()
    if member_fp:
        ledger.members[3] = _seen(visitor_id=member_fp, device_token="m", address="z")
    assert expected.expected_for(expected.rules_for(ledger, user, seen)) == outcome


def test_replayed_sample_is_held():
    stranger = _seen(visitor_id="x", device_token="n", address="b")
    rules = expected.rules_for(_ledger(), 2, stranger, replayed=True)
    assert rules == ["R9d"]
    assert expected.expected_for(rules) == "HOLD"
