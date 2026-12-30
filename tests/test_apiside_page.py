"""Static checks on the verify page's error and outcome messages (no browser)."""

from __future__ import annotations

from pathlib import Path

_STATIC = Path(__file__).resolve().parents[1] / "static"
_JS = (_STATIC / "verify.js").read_text(encoding="utf-8")
_HTML = (_STATIC / "verify.html").read_text(encoding="utf-8")


def _function(name: str) -> str:
    start = _JS.index(f"function {name}(")
    return _JS[start : _JS.index("\n}", start)]


def test_rate_limit_and_server_errors_have_their_own_messages() -> None:
    assert (
        "Too many attempts from your network. Wait a minute, then reload this page." in _JS
    )
    assert (
        "Something went wrong on our side. Reload this page in a moment; "
        "your link is still valid." in _JS
    )


def test_precheck_failure_never_claims_the_account_is_restricted() -> None:
    body = _function("handlePrecheckFailure")
    assert 'show("blocked")' not in body
    assert "429" in body


def test_precheck_network_failure_is_caught() -> None:
    body = _function("verify")
    assert "try {" in body
    assert "SERVER_ERROR_MESSAGE" in body


def test_failed_submit_reports_the_cause_and_allows_retry() -> None:
    body = _function("submit")
    assert "RATE_LIMIT_MESSAGE" in body
    assert "SUBMIT_SERVER_ERROR_MESSAGE" in body


def test_outcome_states_say_what_happens_next() -> None:
    assert "You are verified." in _HTML
    assert "the chat is now open to you" in _HTML
    assert "An admin will review your request." in _HTML
    assert "Telegram will notify you when you are let in." in _HTML
    assert "verify.js?v=20261230a" in _HTML
