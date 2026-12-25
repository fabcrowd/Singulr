"""Round 4 findings on the verify page, driven in a real browser (see test_dbg_r1_page)."""

from __future__ import annotations

import pytest

from singulr.config import VERIFICATION_SENTENCE
from singulr.services.hashing import hash_device_profile
from singulr.services.keystroke import build_keystroke_profile
from singulr.services.keystroke_validation import (
    down_gap_cv,
    keystroke_risk_factors_from_profile,
)
from tests.test_dbg_r1_page import browser, open_page  # noqa: F401 (fixtures)

END = "secure."
WRONG = VERIFICATION_SENTENCE[: -len(END)] + "safe."
# The fallback id as the page has always built it, with the screen sides as the browser names them.
ID_FROM_SCREEN = """() => {
  const parts = [navigator.userAgent, navigator.language, screen.width, screen.height,
    screen.colorDepth, Intl.DateTimeFormat().resolvedOptions().timeZone].join("|");
  let hash = 0;
  for (let i = 0; i < parts.length; i += 1) {
    hash = (hash << 5) - hash + parts.charCodeAt(i);
    hash |= 0;
  }
  return `fb_${Math.abs(hash)}`;
}"""


def _factors(body: dict) -> list[str]:
    """What the server reads in the typing sample of a submit."""
    profile = build_keystroke_profile(
        body["keystrokes"], body["device_type"], capture_method=body["capture_method"]
    )
    profile["down_gap_cv"] = down_gap_cv(body["keystrokes"])
    return keystroke_risk_factors_from_profile(profile)


def _quick_correction(tab) -> None:
    for _ in "safe.":
        tab.page.keyboard.press("Backspace")
        tab.page.wait_for_timeout(40)
    for index, key in enumerate(END):
        tab.page.keyboard.press(key)
        tab.page.wait_for_timeout(30 + 25 * (index % 3))


@pytest.mark.parametrize("pieces", [1, 3], ids=["all_at_once", "quick_pieces"])
def test_dictated_text_with_a_quick_correction_is_not_too_fast(pieces, open_page) -> None:  # noqa: F811
    tab = open_page()
    tab.wait_for_form()
    tab.page.click("#typed")
    words = WRONG.split(" ")
    size = -(-len(words) // pieces)
    tab.page.wait_for_timeout(3_500)  # speaking
    for start in range(0, len(words), size):
        piece = " ".join(words[start : start + size])
        tab.page.keyboard.insert_text(piece + (" " if start + size < len(words) else ""))
        tab.page.wait_for_timeout(100)
    _quick_correction(tab)

    tab.press_continue()

    assert "too_fast_verify" not in _factors(tab.submits[-1])


def test_dictation_spread_over_time_is_measured_from_its_first_words(open_page) -> None:  # noqa: F811
    tab = open_page()
    tab.wait_for_form()
    tab.page.click("#typed")
    tab.page.keyboard.insert_text(WRONG[:60])
    tab.page.wait_for_timeout(3_500)
    tab.page.keyboard.insert_text(WRONG[60:])
    _quick_correction(tab)

    tab.press_continue()

    assert "too_fast_verify" not in _factors(tab.submits[-1])


@pytest.mark.parametrize("fill_first", [False, True], ids=["keys", "fill_then_keys"])
def test_a_scripted_instant_entry_is_still_too_fast(fill_first, open_page) -> None:  # noqa: F811
    tab = open_page()
    tab.wait_for_form()
    if fill_first:
        tab.page.fill("#typed", WRONG)
        tab.page.click("#typed")
        tab.page.keyboard.press("Control+End")
        for _ in "safe.":
            tab.page.keyboard.press("Backspace")
        tab.page.keyboard.type(END)
    else:
        tab.type(VERIFICATION_SENTENCE)

    tab.press_continue()

    assert "too_fast_verify" in _factors(tab.submits[-1])


def test_pieces_entered_at_a_constant_interval_are_still_constant_timing(open_page) -> None:  # noqa: F811
    tab = open_page()
    tab.wait_for_form()
    tab.page.click("#typed")
    tab.page.wait_for_timeout(3_200)  # one long wait must not hide the even timing after it
    words = VERIFICATION_SENTENCE.split(" ")
    size = -(-len(words) // 8)
    for start in range(0, len(words), size):
        piece = " ".join(words[start : start + size])
        tab.page.keyboard.insert_text(piece + (" " if start + size < len(words) else ""))
        tab.page.wait_for_timeout(250)  # long enough that timer jitter stays under the floor

    tab.press_continue()

    assert "synthetic_keystroke" in _factors(tab.submits[-1])


def test_a_paste_is_still_refused(open_page) -> None:  # noqa: F811
    tab = open_page()
    tab.wait_for_form()
    tab.page.check("#privacy")
    tab.page.evaluate(
        """(text) => {
          const data = new DataTransfer();
          data.setData("text/plain", text);
          document.querySelector("#typed").dispatchEvent(
            new ClipboardEvent("paste", { clipboardData: data, cancelable: true }));
        }""",
        VERIFICATION_SENTENCE,
    )

    assert tab.page.input_value("#typed") == ""
    assert tab.page.is_disabled("#submit")


@pytest.mark.parametrize(
    ("before", "after"), [("", " "), ("", "\n"), (" ", "")], ids=["space", "enter", "leading"]
)
def test_white_space_around_the_sentence_is_not_a_mistake(before, after, open_page) -> None:  # noqa: F811
    tab = open_page()
    tab.wait_for_form()
    tab.page.check("#privacy")
    tab.page.fill("#typed", before + VERIFICATION_SENTENCE + after)

    assert tab.page.text_content("#match-hint") == "Sentence matches."
    assert not tab.page.is_disabled("#submit")


class _Device:
    """The browser, opening every tab as one particular device."""

    def __init__(self, chromium, **options) -> None:
        self.chromium = chromium
        self.options = options

    def new_context(self):
        return self.chromium.new_context(**self.options)


def _fallback_id(chromium, width: int, height: int, *, phone: bool) -> tuple[str, str]:
    """The id the page sends, and the one built from the screen as the browser names it."""
    from tests.test_dbg_r1_page import Page

    size = {"width": width, "height": height}
    device = _Device(chromium, screen=size, viewport=size, has_touch=phone, is_mobile=phone)
    tab = Page(device)
    try:
        tab.wait_for_form()
        return tab.prechecks[0]["visitor_id"], tab.page.evaluate(ID_FROM_SCREEN)
    finally:
        tab.context.close()


def test_turning_a_phone_keeps_its_fallback_id(browser) -> None:  # noqa: F811
    upright, today = _fallback_id(browser, 412, 915, phone=True)
    turned, _ = _fallback_id(browser, 915, 412, phone=True)

    assert upright == today
    assert turned == upright


def test_a_desktop_keeps_its_fallback_id(browser) -> None:  # noqa: F811
    sent, today = _fallback_id(browser, 1920, 1080, phone=False)

    assert sent == today


# The profile exactly as the page has always read it, with the sides as the browser names them.
PROFILE_AS_NAMED = """() => ({
  screen_w: screen.width, screen_h: screen.height, pixel_ratio: window.devicePixelRatio,
  color_depth: screen.colorDepth, time_zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
  platform: navigator.platform, touch_points: navigator.maxTouchPoints })"""


def _profile(chromium, width: int, height: int, *, phone: bool) -> tuple[dict, dict]:
    """The device profile the page sends, and the one with the sides as the browser names them."""
    from tests.test_dbg_r1_page import Page

    size = {"width": width, "height": height}
    device = _Device(chromium, screen=size, viewport=size, has_touch=phone, is_mobile=phone)
    tab = Page(device)
    try:
        tab.wait_for_form()
        return tab.prechecks[0]["device_profile"], tab.page.evaluate(PROFILE_AS_NAMED)
    finally:
        tab.context.close()


def test_turning_a_phone_keeps_its_device_profile(browser) -> None:  # noqa: F811
    upright, today = _profile(browser, 412, 915, phone=True)
    turned, _ = _profile(browser, 915, 412, phone=True)

    assert hash_device_profile(upright) == hash_device_profile(today)
    assert hash_device_profile(turned) == hash_device_profile(upright)


def test_a_desktop_keeps_its_device_profile(browser) -> None:  # noqa: F811
    sent, today = _profile(browser, 1920, 1080, phone=False)

    assert hash_device_profile(sent) == hash_device_profile(today)
