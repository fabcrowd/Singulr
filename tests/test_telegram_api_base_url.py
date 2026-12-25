"""The Bot API address can be pointed at a local or test server."""

from __future__ import annotations

from singulr.bot import handlers
from singulr.config import Settings

TOKEN = "123456:unit-test-token"


def _build_with(monkeypatch, **overrides):
    settings = Settings(_env_file=None, bot_token=TOKEN, **overrides)
    monkeypatch.setattr(handlers, "get_settings", lambda: settings)
    return handlers.build_bot_application()


def test_setting_reads_env_variable(monkeypatch) -> None:
    monkeypatch.setenv("TELEGRAM_API_BASE_URL", "http://127.0.0.1:8081/bot")

    assert Settings(_env_file=None).telegram_api_base_url == "http://127.0.0.1:8081/bot"


def test_application_uses_configured_base_url(monkeypatch) -> None:
    app = _build_with(monkeypatch, telegram_api_base_url="http://127.0.0.1:8081/bot")

    assert app.bot.base_url == f"http://127.0.0.1:8081/bot{TOKEN}"


def test_empty_setting_keeps_telegram_default(monkeypatch) -> None:
    monkeypatch.delenv("TELEGRAM_API_BASE_URL", raising=False)

    app = _build_with(monkeypatch)

    assert app.bot.base_url == f"https://api.telegram.org/bot{TOKEN}"
