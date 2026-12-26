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

    def type(self, text: str) -> None:
        self.page.click("#typed")
        self.page.keyboard.type(text)

    def press_continue(self) -> str:
        self.page.check("#privacy")
        self.page.click("#submit")
        # An accepted submit leaves the hint as it was and shows the outcome instead.
        self.page.wait_for_function(
            "document.querySelector('#match-hint').textContent !== 'Submitting…'"
            " || document.querySelector('#form').classList.contains('hidden')"
        )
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

    tab.wait_for_form()

    assert [p["visitor_id"][:3] for p in tab.prechecks] == ["fb_", "fb_"]


def test_page_still_uses_a_fingerprint_script_that_arrives_late(open_page) -> None:
    tab = open_page(library="late")
    while tab.held is None or not tab.prechecks:
        tab.page.wait_for_timeout(50)
    # The page has had the first precheck's answer for a while before the script arrives,
    # so only a page that waits for the script can still use it.
    tab.page.wait_for_timeout(1000)
    tab.held.fulfill(content_type="application/javascript", body=LIBRARY)

    tab.wait_for_form()

    assert tab.prechecks[-1]["visitor_id"] == "library-id"


@pytest.mark.parametrize(("status", "code"), SERVER_CODES)
def test_a_refused_submit_is_explained_in_words(status, code, open_page) -> None:
    tab = open_page(refusal=(int(status), code))
    tab.wait_for_form()
    tab.type(VERIFICATION_SENTENCE)

    hint = tab.press_continue()

    assert code not in hint
    assert hint.endswith(".") and hint != GENERIC_FAILURE


def test_an_out_of_date_page_says_to_reload(open_page) -> None:
    tab = open_page(refusal=(400, "challenge_invalid"))
    tab.wait_for_form()
    tab.type(VERIFICATION_SENTENCE)

    assert "Reload this page" in tab.press_continue()


def test_a_second_browser_is_told_to_go_back_to_the_first(open_page) -> None:
    tab = open_page(precheck_refusal=(400, "visitor_id_mismatch"))

    tab.page.wait_for_selector("#error:not(.hidden)")

    assert "first opened in another browser" in tab.page.text_content("#error-text")


def test_emptying_the_box_starts_the_typing_sample_again(open_page) -> None:
    tab = open_page()
    tab.wait_for_form()
    for _ in range(4):
        tab.type(VERIFICATION_SENTENCE[:110])
        tab.page.keyboard.press("Control+A")
        tab.page.keyboard.press("Backspace")
    tab.type(VERIFICATION_SENTENCE)

    tab.press_continue()

    sent = tab.submits[-1]["keystrokes"]
    assert [event["key"] for event in sent] == list(VERIFICATION_SENTENCE)
    tab.page.wait_for_selector("#success:not(.hidden)", timeout=2_000)


def test_a_long_correction_history_still_fits_what_the_server_takes(open_page) -> None:
    tab = open_page()
    tab.wait_for_form()
    tab.type(VERIFICATION_SENTENCE[0])  # stays, so the box never empties
    for _ in range(3):
        tab.page.keyboard.type(VERIFICATION_SENTENCE[1:111])
        for _ in range(110):
            tab.page.keyboard.press("Backspace")
    tab.page.keyboard.type(VERIFICATION_SENTENCE[1:])

    tab.press_continue()

    sent = tab.submits[-1]["keystrokes"]
    assert len(sent) == 500
    assert sent[0]["down"] == 0
    tab.page.wait_for_selector("#success:not(.hidden)", timeout=2_000)
