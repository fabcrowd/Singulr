"""Round 4 findings on the verify page, driven in a real browser (see test_dbg_r1_page)."""

from __future__ import annotations

from singulr.services.hashing import hash_device_profile
from tests.test_dbg_r1_page import browser  # noqa: F401 (fixtures)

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
        tab.wait_for_checks()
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
        tab.wait_for_checks()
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
