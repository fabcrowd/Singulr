"""Capture the device values three real browser engines report on this machine."""

import argparse
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

PROBE = """
() => {
  let renderer = null, vendor = null;
  try {
    const c = document.createElement('canvas');
    const gl = c.getContext('webgl') || c.getContext('experimental-webgl');
    if (gl) {
      const dbg = gl.getExtension('WEBGL_debug_renderer_info');
      if (dbg) {
        renderer = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL);
        vendor = gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL);
      }
    }
  } catch (e) { renderer = 'error'; }
  return {
    screen_w: screen.width, screen_h: screen.height,
    avail_w: screen.availWidth, avail_h: screen.availHeight,
    color_depth: screen.colorDepth, pixel_depth: screen.pixelDepth,
    dpr: window.devicePixelRatio,
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
    tz_offset: new Date().getTimezoneOffset(),
    platform: navigator.platform,
    cores: navigator.hardwareConcurrency === undefined ? null : navigator.hardwareConcurrency,
    memory: navigator.deviceMemory === undefined ? null : navigator.deviceMemory,
    touch: navigator.maxTouchPoints === undefined ? null : navigator.maxTouchPoints,
    languages: navigator.languages ? Array.from(navigator.languages) : null,
    language: navigator.language,
    renderer: renderer, vendor: vendor,
    ua: navigator.userAgent,
  };
}
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--headed", action="store_true", help="report the real screen")
    parser.add_argument("--json", type=Path, help="also write the values to this file")
    args = parser.parse_args()
    rows = {}
    with sync_playwright() as p:
        for name in ("chromium", "firefox", "webkit"):
            browser = getattr(p, name).launch(headless=not args.headed)
            # no_viewport: report the real screen, not an emulated one.
            context = (
                browser.new_context(no_viewport=True) if args.headed else browser.new_context()
            )
            page = context.new_page()
            page.goto("about:blank")
            rows[name] = page.evaluate(PROBE)
            browser.close()
    keys = list(next(iter(rows.values())).keys())
    for key in keys:
        values = [json.dumps(rows[name][key]) for name in rows]
        same = "SAME" if len(set(values)) == 1 else "DIFF"
        print(f"{key:12} {same}  " + "  |  ".join(v[:70] for v in values))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
