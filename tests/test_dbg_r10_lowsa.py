"""Round 10: mistyped chain settings, and the privacy wording."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest

from singulr import main
from singulr.config import get_settings

REPO = Path(__file__).resolve().parents[1]

ADDRESS = "0x" + "12" * 20
# Throwaway values made for this test; no wallet uses them.
GOOD_KEY = "0x" + "11" * 32
BAD_KEY = "0x" + "ab" * 31


def _chain(monkeypatch: pytest.MonkeyPatch, address: str, key: str) -> None:
    monkeypatch.setenv("CONTRACT_ADDRESS", address)
    monkeypatch.setenv("WALLET_PRIVATE_KEY", key)
    monkeypatch.setenv("BOT_TOKEN", "")
    monkeypatch.setenv("ADMIN_API_KEY", "a-long-random-value-for-tests")
    get_settings.cache_clear()


async def _no_retention() -> None:
    return None


@pytest.fixture(autouse=True)
def _no_daily_clean_up(monkeypatch: pytest.MonkeyPatch) -> None:
    # A start that is stopped at once would cancel the clean-up inside its first query.
    monkeypatch.setattr(main, "run_retention_loop", _no_retention)


async def _start_and_ask_health(caplog: pytest.LogCaptureFixture) -> tuple[dict, str]:
    with caplog.at_level(logging.INFO):
        async with main.lifespan(main.app):
            body = json.loads((await main.health()).body)
    return body, caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("address", "key", "named", "not_named"),
    [
        ("0x1234", GOOD_KEY, "CONTRACT_ADDRESS", "WALLET_PRIVATE_KEY"),
        (ADDRESS, BAD_KEY, "WALLET_PRIVATE_KEY", "CONTRACT_ADDRESS"),
    ],
)
async def test_a_mistyped_chain_setting_is_named_and_degrades_health(
    app_db, monkeypatch, caplog, address: str, key: str, named: str, not_named: str
) -> None:
    _chain(monkeypatch, address, key)
    try:
        body, log = await _start_and_ask_health(caplog)
    finally:
        get_settings.cache_clear()

    assert body["status"] == "degraded"
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith(named)]
    assert not_named not in line
    # The key, and any part of it, stays out of the log and the answer.
    for secret in (key, key[2:18]):
        assert secret not in log
        assert secret not in json.dumps(body)


@pytest.mark.asyncio
@pytest.mark.parametrize(("address", "key"), [("", ""), (ADDRESS, GOOD_KEY), ("0x1234", "")])
async def test_chain_off_or_well_configured_stays_ok(
    app_db, monkeypatch, caplog, address: str, key: str
) -> None:
    _chain(monkeypatch, address, key)
    try:
        body, log = await _start_and_ask_health(caplog)
    finally:
        get_settings.cache_clear()

    assert body["status"] == "ok"
    assert "is not a valid" not in log


@pytest.mark.asyncio
async def test_the_privacy_page_and_the_terms_say_chat() -> None:
    page = (await main.privacy_page()).body.decode()
    terms = (REPO / "docs" / "TERMS.md").read_text(encoding="utf-8")

    assert "contact the chat administrator" in page
    for text in (page, terms):
        assert not re.search(r"(?i)\bchannels?\b", text)
