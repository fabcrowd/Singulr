"""Regression tests for app configuration and bot application wiring."""

from __future__ import annotations

import pytest

from singulr.config import Settings, get_settings


def test_settings_tolerates_blank_env_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Blank values in .env (e.g. `CHANNEL_ID=`) must fall back to defaults, not crash."""
    monkeypatch.setenv("CHANNEL_ID", "")
    monkeypatch.setenv("LOG_CHANNEL_ID", "")
    monkeypatch.setenv("ADMIN_OPS_CHAT_ID", "")
    monkeypatch.setenv("VERIFY_RATE_LIMIT_PER_MINUTE", "")
    monkeypatch.setenv("KEYSTROKE_SIMILARITY_THRESHOLD", "")

    settings = Settings()

    assert settings.channel_id == 0
    assert settings.log_channel_id == 0
    assert settings.admin_ops_chat_id == 0
    assert settings.verify_rate_limit_per_minute == 30
    assert settings.keystroke_similarity_threshold == 0.85


def test_settings_blank_string_fields_stay_blank(monkeypatch: pytest.MonkeyPatch) -> None:
    """Blank string fields are legitimate empty values, not coerced."""
    monkeypatch.setenv("BOT_TOKEN", "")
    assert Settings().bot_token == ""


def test_bot_application_schedules_periodic_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Watcher + chain reconciliation must both be scheduled — requires job-queue extra."""
    from singulr.bot.handlers import build_bot_application

    monkeypatch.setenv("BOT_TOKEN", "123456:TEST-token")
    get_settings.cache_clear()
    try:
        app = build_bot_application()
        assert app.job_queue is not None, (
            "JobQueue missing — install python-telegram-bot[job-queue]"
        )
        job_names = {job.name for job in app.job_queue.jobs()}
        assert job_names == {
            "run_watcher_job",
            "run_chain_reconcile_job",
            "run_waiting_reminder_job",
            "run_close_old_requests_job",
        }
    finally:
        get_settings.cache_clear()
