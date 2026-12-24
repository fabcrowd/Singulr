"""Secrets stay out of logs, placeholder keys are refused, outages and big tables are survived."""

from __future__ import annotations

import asyncio
import logging
import logging.config
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
import uvicorn.config
from fastapi import HTTPException
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telegram.error import NetworkError

from singulr import logging_setup, main
from singulr.api.security import require_admin_key
from singulr.config import get_settings
from singulr.db import Base, _apply_schema_patches, engine
from singulr.models import IPSession, MessageLog, VerificationToken
from singulr.services import retention

LINK = "S3cretLinkTokenAbCdEfGh"
BOT_TOKEN = "123456789:" + "A" * 35
_LOGGERS = (
    "",
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "singulr.access",
    "aiosqlite",
    "sqlalchemy.engine",
    "httpx",
    "httpcore",
    "telegram",
)


@pytest.fixture
def uvicorn_logging():
    """Call to apply uvicorn's own logging set-up; it is put back afterwards.

    Applied inside the test, so its handlers write to the stream capsys is reading.
    """
    saved = {}
    for name in _LOGGERS:
        logger = logging.getLogger(name)
        saved[name] = (list(logger.handlers), logger.level, logger.propagate)
    yield lambda: logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)
    for name, (handlers, level, propagate) in saved.items():
        logger = logging.getLogger(name)
        logger.handlers, logger.propagate = handlers, propagate
        logger.setLevel(level)


AWKWARD = [
    f"GET /verify?token={LINK}",
    f"next=https%3A%2F%2Fx%2Fverify%3Ftoken%3D{LINK}",
    f"url=/verify%3fa%3d1%26token%3d{LINK} done",
    f"[SQL: SELECT 1 WHERE tokens.token = ?] [parameters: ('{LINK}', '[x]')]",
    f"calling https://api.telegram.org/bot{BOT_TOKEN.replace(':', '%3A')}/getMe",
    f"token {BOT_TOKEN}",
]


@pytest.mark.parametrize("message", AWKWARD)
@pytest.mark.parametrize("name", ["uvicorn.error", "uvicorn", "singulr.x"])
def test_no_token_on_any_handler(capsys, uvicorn_logging, name: str, message: str) -> None:
    uvicorn_logging()
    logging_setup.configure_logging("DEBUG", secrets=())
    logging.getLogger(name).error(message)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "[redacted]" in output
    assert LINK not in output
    assert "A" * 35 not in output


def test_no_token_in_a_chain_of_exceptions(capsys, uvicorn_logging) -> None:
    uvicorn_logging()
    logging_setup.configure_logging("INFO", secrets=())
    try:
        try:
            raise ValueError(f"GET /verify?token={LINK}")
        except ValueError as exc:
            raise RuntimeError(f"while serving /verify?token={LINK}") from exc
    except RuntimeError:
        logging.getLogger("uvicorn.error").error("Exception in ASGI application", exc_info=True)
    captured = capsys.readouterr()
    assert "ValueError" in captured.err
    assert LINK not in captured.out + captured.err


@pytest.mark.parametrize("level", ["DEBUG", "INFO", "ERROR"])
def test_chatty_libraries_stay_at_warning_or_above(uvicorn_logging, level: str) -> None:
    uvicorn_logging()
    logging_setup.configure_logging(level)
    for name in ("aiosqlite", "sqlalchemy.engine", "httpx", "httpcore", "telegram"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING, name


def test_the_engine_hides_sql_parameters() -> None:
    assert engine.sync_engine.hide_parameters


# --- the operator key -----------------------------------------------------------


@pytest.mark.parametrize("key", ["", "changeme", "CHANGE-ME", "<your key>"])
def test_placeholder_operator_key_is_refused(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    monkeypatch.setenv("ADMIN_API_KEY", key)
    get_settings.cache_clear()
    try:
        with pytest.raises(HTTPException) as refused:
            require_admin_key(key or "anything")
    finally:
        get_settings.cache_clear()
    assert refused.value.status_code == 503
    assert "ADMIN_API_KEY" in refused.value.detail


# --- an outage at start-up ------------------------------------------------------


def _bot(failures: int) -> list[MagicMock]:
    """Applications handed out one per attempt; the first `failures` cannot reach Telegram."""
    built = []
    for number in range(failures + 1):
        app = MagicMock()
        app.initialize = AsyncMock(
            side_effect=NetworkError(f"https://api.telegram.org/bot{BOT_TOKEN}/getMe")
            if number < failures
            else None
        )
        app.start = app.stop = app.shutdown = AsyncMock()
        app.bot.shutdown = AsyncMock()
        app.updater.start_polling = app.updater.stop = AsyncMock()
        app.updater.running = True
        app.running = True
        app.updater._Updater__polling_task = None
        built.append(app)
    return built


async def test_network_error_at_start_up_is_retried_in_the_background(
    app_db, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    apps = _bot(2)
    build = MagicMock(side_effect=apps)
    monkeypatch.setenv("BOT_TOKEN", BOT_TOKEN)
    get_settings.cache_clear()
    monkeypatch.setattr(main, "build_bot_application", build)
    monkeypatch.setattr(main, "set_application", MagicMock())
    monkeypatch.setattr(main, "init_db", AsyncMock())
    monkeypatch.setattr(main, "run_retention_loop", AsyncMock())
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        assert not main.bot_running(main._bot_app)
        waits.append(seconds)

    monkeypatch.setattr(main, "_retry_sleep", sleep)
    with caplog.at_level(logging.WARNING, logger="singulr.main"):
        async with main.lifespan(main.app):
            assert main._bot_app is None
            await main._bot_task
            assert main._bot_app is apps[2]
    get_settings.cache_clear()
    assert waits == [main.BOT_RETRY_FIRST_SECONDS, main.BOT_RETRY_FIRST_SECONDS * 2]
    attempts = [r.getMessage() for r in caplog.records if "reach Telegram" in r.getMessage()]
    assert len(attempts) == 2
    assert not any("A" * 35 in line for line in attempts)


def test_the_retry_delay_is_capped() -> None:
    assert main.BOT_RETRY_FIRST_SECONDS < main.BOT_RETRY_MAX_SECONDS
    assert main._next_delay(main.BOT_RETRY_MAX_SECONDS) == main.BOT_RETRY_MAX_SECONDS


# --- clean-up -------------------------------------------------------------------


async def test_each_clean_up_batch_uses_an_index(monkeypatch: pytest.MonkeyPatch) -> None:
    own = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with own.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _apply_schema_patches(conn)
    sessions = async_sessionmaker(own, expire_on_commit=False)
    old = datetime.now(UTC) - timedelta(days=400)
    async with sessions() as session:
        for number in range(25):
            at = old + timedelta(seconds=number // 3)
            session.add(
                VerificationToken(
                    token=f"t{number:03}", telegram_user_id=number, channel_id=1, expires_at=at
                )
            )
            action = "approve" if number % 5 == 0 else "opened"
            session.add(
                IPSession(
                    ip_hash="i",
                    telegram_user_id=number % 10,
                    channel_id=2 if number % 2 else 1,
                    action=action,
                    timestamp=at,
                )
            )
            marks = {"alert_mark": 1} if number % 7 == 0 else {}
            session.add(
                MessageLog(
                    telegram_user_id=number, channel_id=1, message_features=marks, timestamp=at
                )
            )
        await session.commit()
        expected_kept = await session.scalar(
            select(func.count()).select_from(
                select(func.max(IPSession.id))
                .where(IPSession.action.in_(("approve", "flag")))
                .group_by(IPSession.telegram_user_id, IPSession.channel_id)
                .subquery()
            )
        )

    selects: list[tuple[str, tuple]] = []

    def record(_conn, _cursor, statement, parameters, _context, _many):
        if statement.startswith("SELECT"):
            selects.append((statement, parameters))

    event.listen(own.sync_engine, "before_cursor_execute", record)
    monkeypatch.setattr(retention, "RETENTION_BATCH_SIZE", 4)
    monkeypatch.setattr(retention, "RETENTION_BATCH_PAUSE_SECONDS", 0)
    removed = await retention.purge_old_data(sessions)
    event.remove(own.sync_engine, "before_cursor_execute", record)

    assert removed["tokens"] == 25
    assert removed["ip_sessions"] == 25 - expected_kept
    async with own.connect() as conn:
        for statement, parameters in selects:
            plan = await conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)
            first = plan.fetchall()[0][-1]
            assert first.startswith("SEARCH") and "INDEX" in first, (first, statement)
        indexes = await conn.execute(text("SELECT name FROM sqlite_master WHERE type='index'"))
        names = {row[0] for row in indexes}
    assert {"ix_tokens_expires_at", "ix_ip_sessions_timestamp", "ix_messages_timestamp"} <= names
    await own.dispose()


async def test_a_clean_up_error_at_start_up_does_not_stop_the_app(
    app_db, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    failed = asyncio.Event()

    async def broken():
        failed.set()
        raise RuntimeError("disk full")

    monkeypatch.setattr(retention, "purge_old_data", broken)
    monkeypatch.setattr(main, "init_db", AsyncMock())
    async with main.lifespan(main.app):
        async with asyncio.timeout(1):
            await failed.wait()
    assert "Could not remove old data" in caplog.text
