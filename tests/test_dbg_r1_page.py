"""The real verify page in a browser, with the app's answers stubbed.

Skipped without Playwright, except where PAGE_TESTS_REQUIRE_BROWSER is set: CI's browser
job sets it, so that the one run that has a browser cannot pass without running these.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from singulr.api.verify import SubmitBody
from singulr.config import VERIFICATION_SENTENCE

REQUIRE_BROWSER = bool(os.environ.get("PAGE_TESTS_REQUIRE_BROWSER"))
if REQUIRE_BROWSER:
    from playwright import sync_api
else:
    sync_api = pytest.importorskip("playwright.sync_api")

REPO = Path(__file__).resolve().parents[1]
BASE = "http://page.test"
TYPES = {".js": "text/javascript", ".css": "text/css", ".html": "text/html"}
LIBRARY = """window.FingerprintJS = { load: async () => ({ get: async () =>
  ({ visitorId: "library-id", requestId: null, confidence: { score: 0.9 } }) }) };"""
GENERIC_FAILURE = "Verification failed. Reload this page and try again."
# Every plain-text refusal in the verify routes, with the status it comes with.
SERVER_CODES = sorted(
    set(
        re.findall(
            r'status_code=(\d+), detail="(\w+)"',
            (REPO / "singulr" / "api" / "verify.py").read_text(encoding="utf-8"),
        )
    )
)


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as playwright:
        try:
            chromium = playwright.chromium.launch()
        except sync_api.Error as exc:
            if REQUIRE_BROWSER:
                raise
            pytest.skip(f"no Chromium for Playwright: {exc}")
        yield chromium
        chromium.close()


class Page:
    """One tab on the verify page.

    `library` is what happens to the fingerprint script: "blocked", "hung" (never
    answered) or "late" (held until the test answers it).
    """

    def __init__(self, browser, *, library="blocked", precheck_refusal=None, refusal=None):
        self.library = library
        self.precheck_refusal = precheck_refusal
        self.refusal = refusal
        self.held = None
        self.prechecks: list[dict] = []
        self.submits: list[dict] = []
        self.context = browser.new_context()
        self.context.route("**/*", self._route)
        self.page = self.context.new_page()
        self.page.goto(f"{BASE}/verify?token=abc", wait_until="commit")

    def _route(self, route) -> None:
        url = route.request.url
        if url.startswith("https://openfpcdn.io/"):
            if self.library == "blocked":
                route.abort("blockedbyclient")
            else:
                self.held = route
            return
        path = url.removeprefix(BASE).split("?")[0]
        if path == "/verify":
            path = "/static/verify.html"
        if path.startswith("/static/"):
            file = REPO / path.lstrip("/")
            route.fulfill(body=file.read_bytes(), content_type=TYPES[file.suffix])
        elif path == "/api/verify/precheck":
            self._precheck(route)
        elif path == "/api/verify/submit":
            self._submit(route)
        else:
            route.fulfill(status=404, body="")

    def _precheck(self, route) -> None:
        self.prechecks.append(route.request.post_data_json)
        if self.precheck_refusal and len(self.prechecks) == 2:
            status, detail = self.precheck_refusal
            route.fulfill(status=status, json={"detail": detail})
            return
        route.fulfill(
            json={
                "allowed": True,
                "sentence": VERIFICATION_SENTENCE,
                "challenge_secret": "s" * 40,
                "fingerprint_public_key": None,
            }
        )

    def _submit(self, route) -> None:
        body = json.loads(route.request.post_data)
        self.submits.append(body)
        if self.refusal:
            status, detail = self.refusal
            route.fulfill(status=status, json={"detail": detail})
            return
        try:
            SubmitBody(**body)  # the server's own limits
        except ValueError:
            route.fulfill(status=422, json={"detail": [{"msg": "invalid"}]})
            return
        route.fulfill(json={"decision": "approve"})

    def wait_for_form(self) -> None:
        self.page.wait_for_selector("#form:not(.hidden)", timeout=10_000)

    def press_verify(self) -> None:
        """Consent and press Verify: only now does the page check anything."""
        self.wait_for_form()
        self.page.check("#privacy")
        self.page.click("#submit")

    def wait_for_checks(self) -> None:
        """Press Verify and wait for the submit, or for whatever stops short of it."""
        self.press_verify()
        self.page.wait_for_function(
            "document.querySelector('#form').classList.contains('hidden')"
            " || !document.querySelector('#submit').disabled", timeout=10_000
        )

    def press_continue(self) -> str:
        # An accepted submit leaves the hint as it was and shows the outcome instead.
        self.wait_for_checks()
        return self.page.text_content("#match-hint")


@pytest.fixture
def open_page(browser):
    opened: list[Page] = []

    def make(**options) -> Page:
        opened.append(Page(browser, **options))
        return opened[-1]

    yield make
    for tab in opened:
        tab.context.close()


def test_page_goes_on_when_the_fingerprint_script_never_answers(open_page) -> None:
    tab = open_page(library="hung")

    tab.wait_for_checks()

    assert [p["visitor_id"][:3] for p in tab.prechecks] == ["fb_", "fb_"]


def test_page_still_uses_a_fingerprint_script_that_arrives_late(open_page) -> None:
    tab = open_page(library="late")
    tab.press_verify()
    while tab.held is None or not tab.prechecks:
        tab.page.wait_for_timeout(50)
    # The page has had the first precheck's answer for a while before the script arrives,
    # so only a page that waits for the script can still use it.
    tab.page.wait_for_timeout(1000)
    tab.held.fulfill(content_type="application/javascript", body=LIBRARY)

    tab.page.wait_for_selector("#success:not(.hidden)", timeout=10_000)

    assert tab.prechecks[-1]["visitor_id"] == "library-id"


@pytest.mark.parametrize(("status", "code"), SERVER_CODES)
def test_a_refused_submit_is_explained_in_words(status, code, open_page) -> None:
    tab = open_page(refusal=(int(status), code))
    tab.wait_for_form()

    hint = tab.press_continue()

    assert code not in hint
    assert hint.endswith(".") and hint != GENERIC_FAILURE


def test_an_out_of_date_page_says_to_reload(open_page) -> None:
    tab = open_page(refusal=(400, "challenge_invalid"))
    tab.wait_for_form()

    assert "Reload this page" in tab.press_continue()


def test_a_second_browser_is_told_to_go_back_to_the_first(open_page) -> None:
    tab = open_page(precheck_refusal=(400, "visitor_id_mismatch"))

    tab.press_verify()
    tab.page.wait_for_selector("#error:not(.hidden)")

    assert "first opened in another browser" in tab.page.text_content("#error-text")


def test_nothing_is_sent_or_stored_before_verify(open_page) -> None:
    tab = open_page()
    tab.wait_for_form()
    tab.page.check("#privacy")
    tab.page.wait_for_timeout(500)

    assert not tab.prechecks and not tab.submits
    assert tab.page.evaluate("localStorage.length") == 0
    assert tab.page.evaluate("window.FingerprintJS === undefined")
    assert tab.page.locator("script[src^='https://']").count() == 0


def test_a_double_click_checks_once(open_page) -> None:
    tab = open_page()
    tab.wait_for_form()
    tab.page.check("#privacy")
    tab.page.dblclick("#submit")
    tab.page.wait_for_selector("#success:not(.hidden)", timeout=10_000)

    assert (len(tab.prechecks), len(tab.submits)) == (2, 1)


def test_consent_and_verify_without_typing(open_page) -> None:
    tab = open_page()
    tab.wait_for_form()
    assert tab.page.locator("textarea").count() == 0
    assert tab.page.is_disabled("#submit")
    tab.press_continue()
    sent = tab.submits[-1]
    assert sent["privacy_accepted"] and sent["challenge_proof"]
    assert not {"keystrokes", "typed_text", "capture_method", "wpm"} & sent.keys()
