"""python -m scripts.sandbox preflight | setup | run | report | teardown"""

from __future__ import annotations

import argparse
import importlib
import socket
import sys

from scripts.sandbox import guard
from scripts.sandbox.state import load_state


def preflight() -> int:
    """Checks without contacting Telegram; 0 only when a run can start."""
    ready = True
    for name, present in guard.api_key_status().items():
        guard.say(f"{name}: {'present' if present else 'missing'}")
        ready &= present
    for module in ("telethon", "playwright.sync_api"):
        try:
            importlib.import_module(module)
            guard.say(f"{module}: imports")
        except ImportError as exc:
            guard.say(f"{module}: does not import ({exc})")
            ready = False
    fingerprint = guard.REPO / "cache" / "e2e" / "fingerprintjs.iife.min.js"
    guard.say(f"fingerprint script cache: {'present' if fingerprint.exists() else 'missing'}")
    ready &= fingerprint.exists()
    port = load_state().get("port")
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port or 0))
            guard.say(f"port {port or '(any)'}: free")
        except OSError:
            guard.say(f"port {port}: in use")
            ready = False
    guard.say("preflight: ready" if ready else "preflight: NOT ready")
    return 0 if ready else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts.sandbox", description=__doc__)
    parser.add_argument("command", choices=("preflight", "setup", "run", "report", "teardown"))
    command = parser.parse_args(argv).command
    if command == "preflight":
        return preflight()
    if command == "report":
        from scripts.sandbox.summary import report

        return report()
    if command != "teardown" and not all(guard.api_key_status().values()):
        guard.say("the API key is missing from cache/sandbox/telegram_api.env; see preflight")
        return 1
    from scripts.sandbox import commands

    try:
        return getattr(commands, command)()
    except Exception as exc:  # noqa: BLE001 - a traceback could quote a token or a number
        guard.say(f"{command} failed: {type(exc).__name__}: {exc}")
        trace = exc.__traceback__
        while trace:
            code = trace.tb_frame.f_code
            guard.say(f"  {code.co_filename}:{trace.tb_lineno} {code.co_name}")
            trace = trace.tb_next
        return 1


if __name__ == "__main__":
    sys.exit(main())
