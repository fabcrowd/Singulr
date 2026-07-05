"""Smoke test for the API ↔ bot application bridge."""

from __future__ import annotations

from unittest.mock import MagicMock

from singulr.bot import runtime


def test_get_application_returns_registered_app() -> None:
    """set_application registers the app that get_application returns."""
    original = runtime.get_application()
    try:
        app = MagicMock()
        runtime.set_application(app)
        assert runtime.get_application() is app
    finally:
        runtime._application = original
