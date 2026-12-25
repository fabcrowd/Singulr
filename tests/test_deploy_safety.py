"""Behaviour an admin needs to deploy the bot and leave it running."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from telegram.error import Conflict, InvalidToken, NetworkError

from singulr.config import Settings, get_settings
from singulr.models import (
    Ban,
    ChatRole,
    Identity,
    IPSession,
    MessageLog,
    Profile,
    VerificationToken,
)

REPO = Path(__file__).resolve().parents[1]
TOKEN = "123456789:AAE-made-up-token-for-tests-only-0000"
LINK_SECRET = "made-up-link-secret-value"
LONG_AGO = timedelta(days=90)


@pytest.fixture
def settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """Change settings through environment variables, with the cache cleared around it."""

    def set_env(**values: str) -> None:
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()

    monkeypatch.set_env = set_env
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


# --- 1: tests never load the developer's .env or database -------------------


def test_dotenv_in_the_current_directory_cannot_influence_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(
        "BOT_TOKEN=999:from-dotenv\nPUBLIC_BASE_URL=https://from-dotenv.example\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)

    settings = Settings()

    assert settings.bot_token == ""
    assert settings.public_base_url == "http://localhost:8000"


def test_tests_run_on_an_in_memory_database() -> None:
    assert get_settings().database_url == "sqlite+aiosqlite:///:memory:"


@pytest.mark.parametrize(
    ("env_file", "expected"), [(None, "from-dotenv"), ("other.env", "from-other"), ("", "")]
)
def test_singulr_env_file_names_the_env_file(
    tmp_path: Path, env_file: str | None, expected: str
) -> None:
    (tmp_path / ".env").write_text("LOG_CHANNEL_ID=\nSOCIAL_API_KEY=from-dotenv\n", "utf-8")
    (tmp_path / "other.env").write_text("SOCIAL_API_KEY=from-other\n", "utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("SINGULR_ENV_FILE", "SOCIAL_API_KEY")}
    env["PYTHONPATH"] = str(REPO)
    if env_file is not None:
        env["SINGULR_ENV_FILE"] = env_file
    code = "from singulr.config import Settings; print(Settings().social_api_key)"

    done = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True,
        text=True, timeout=60, check=True,
    )

    assert done.stdout.strip() == expected


# --- 2: /health tells the truth ---------------------------------------------


def _bot(*, running: bool = True, polling: bool = True) -> MagicMock:
    app = MagicMock()
    app.running = running
    app.updater.running = polling
    return app


def _started(monkeypatch: pytest.MonkeyPatch, bot: MagicMock | None, *, seconds_ago: float):
    from singulr import main

    monkeypatch.setattr(main, "_bot_app", bot)
    monkeypatch.setattr(main, "_app_started_at", time.monotonic() - seconds_ago)


def _healthy_config(settings_env: pytest.MonkeyPatch) -> None:
    settings_env.set_env(
        BOT_TOKEN=TOKEN,
        PUBLIC_BASE_URL="https://verify.example.org",
        ADMIN_API_KEY="a-long-random-operator-key",
    )


async def test_health_is_503_when_the_database_is_unreachable(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from singulr import main

    broken = MagicMock()
    broken.connect.side_effect = OSError("no database")
    monkeypatch.setattr(main, "engine", broken)

    response = await api_client.get("/health")

    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["db_ok"] is False


async def test_health_is_ok_while_the_bot_polls(
    api_client: httpx.AsyncClient, settings_env: pytest.MonkeyPatch
) -> None:
    _healthy_config(settings_env)
    _started(settings_env, _bot(), seconds_ago=3600)

    response = await api_client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["bot_running"] is True


@pytest.mark.parametrize("bot", [None, _bot(running=False), _bot(polling=False)])
async def test_health_is_503_when_the_bot_stays_down(
    api_client: httpx.AsyncClient, settings_env: pytest.MonkeyPatch, bot: MagicMock | None
) -> None:
    _healthy_config(settings_env)
    _started(settings_env, bot, seconds_ago=3600)

    response = await api_client.get("/health")

    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["bot_running"] is False


async def test_health_is_503_when_the_polling_task_has_ended(
    api_client: httpx.AsyncClient, settings_env: pytest.MonkeyPatch
) -> None:
    _healthy_config(settings_env)
    bot = _bot()
    # A token revoked while running ends the task and leaves `updater.running` true.
    bot.updater._Updater__polling_task.done.return_value = True
    _started(settings_env, bot, seconds_ago=3600)

    response = await api_client.get("/health")

    assert response.status_code == 503


async def test_health_allows_a_start_up_grace_period(
    api_client: httpx.AsyncClient, settings_env: pytest.MonkeyPatch
) -> None:
    _healthy_config(settings_env)
    _started(settings_env, None, seconds_ago=1)

    response = await api_client.get("/health")

    assert response.status_code == 200
    assert response.json()["bot_running"] is False


async def test_health_without_a_token_is_healthy(
    api_client: httpx.AsyncClient, settings_env: pytest.MonkeyPatch
) -> None:
    settings_env.set_env(BOT_TOKEN="")
    _started(settings_env, None, seconds_ago=3600)

    response = await api_client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


# --- 3: logs exist and never contain the token ------------------------------


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_bot_api_urls_reach_no_handler_at_info() -> None:
    import singulr.main  # noqa: F401 — start-up configures logging on import

    capture = _Capture()
    logging.getLogger().addHandler(capture)
    try:
        for name in ("httpx", "httpcore.http11"):
            logging.getLogger(name).info(
                "HTTP Request: POST https://api.telegram.org/bot%s/getMe", TOKEN
            )
    finally:
        logging.getLogger().removeHandler(capture)

    assert capture.records == []


def _own_handler() -> logging.Handler:
    from singulr.logging_setup import configure_logging

    configure_logging("INFO")
    [handler] = [h for h in logging.getLogger().handlers if getattr(h, "_singulr", False)]
    return handler


def test_app_info_lines_are_formatted_on_one_line() -> None:
    handler = _own_handler()
    record = logging.LogRecord("singulr.x", logging.INFO, "f", 1, "one\ntwo", None, None)

    line = handler.format(record)

    assert logging.getLogger("singulr.x").isEnabledFor(logging.INFO)
    assert "\n" not in line
    assert "INFO [singulr.x]" in line


def test_log_output_hides_bot_tokens_and_link_tokens() -> None:
    handler = _own_handler()
    try:
        raise RuntimeError(f"The token `{TOKEN}` was rejected")
    except RuntimeError:
        record = logging.LogRecord(
            "telegram", logging.ERROR, "f", 1,
            "sent https://x.example/verify?token=%s", (LINK_SECRET,), sys.exc_info(),
        )

    line = handler.format(record)

    assert TOKEN not in line
    assert LINK_SECRET not in line


def test_access_log_hides_the_client_address_and_the_link_token() -> None:
    import singulr.main  # noqa: F401

    access = logging.getLogger("uvicorn.access")
    capture = _Capture()
    previous = access.level
    access.addHandler(capture)
    access.setLevel(logging.INFO)
    try:
        access.info(
            '%s - "%s %s HTTP/%s" %d',
            "203.0.113.7:5000", "GET", f"/verify?token={LINK_SECRET}", "1.1", 200,
        )
    finally:
        access.removeHandler(capture)
        access.setLevel(previous)

    [record] = capture.records
    assert "203.0.113.7" not in record.getMessage()
    assert LINK_SECRET not in record.getMessage()
    assert "/verify" in record.getMessage()


# --- 4: start-up problems are said once, clearly ----------------------------


@pytest.fixture
def quiet_lifespan(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The real lifespan with the database, retention and Telegram replaced."""
    from singulr import main

    bot_app = MagicMock()
    for name in ("initialize", "start", "stop", "shutdown"):
        setattr(bot_app, name, AsyncMock())
    bot_app.updater.start_polling = AsyncMock()
    bot_app.updater.stop = AsyncMock()
    monkeypatch.setattr(main, "init_db", AsyncMock())
    monkeypatch.setattr(main, "load_chat_roles_into_settings", AsyncMock())
    monkeypatch.setattr(main, "run_retention_loop", AsyncMock())
    monkeypatch.setattr(main, "build_bot_application", lambda: bot_app)
    monkeypatch.setattr(main, "set_application", MagicMock())
    return bot_app


def _lines(caplog: pytest.LogCaptureFixture, variable: str) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if r.levelno >= logging.WARNING and variable in r.getMessage()
    ]


async def test_a_rejected_token_leaves_the_web_side_up_and_says_so_once(
    quiet_lifespan: MagicMock, settings_env: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from singulr import main

    _healthy_config(settings_env)
    quiet_lifespan.initialize.side_effect = InvalidToken(f"The token `{TOKEN}` was rejected")

    async with main.lifespan(main.app):
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            body = (await client.get("/health")).json()

    assert body["status"] == "degraded"
    assert body["bot_running"] is False
    assert len(_lines(caplog, "BOT_TOKEN")) == 1
    assert TOKEN not in caplog.text
    main.set_application.assert_not_called()
    quiet_lifespan.start.assert_not_awaited()


async def test_polling_reports_its_errors_to_the_app(
    quiet_lifespan: MagicMock, settings_env: pytest.MonkeyPatch
) -> None:
    from singulr import main
    from singulr.bot.status import on_polling_error

    _healthy_config(settings_env)

    async with main.lifespan(main.app):
        pass

    kwargs = quiet_lifespan.updater.start_polling.await_args.kwargs
    assert kwargs["error_callback"] is on_polling_error


def test_a_polling_conflict_is_said_once_and_the_bot_counts_as_down(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from singulr.bot import status

    status.reset_polling_status()
    try:
        for _ in range(3):
            status.on_polling_error(Conflict("terminated by other getUpdates request"))

        assert len(_lines(caplog, "BOT_TOKEN")) == 1
        assert status.bot_running(_bot()) is False
    finally:
        status.reset_polling_status()


def test_a_conflict_that_stops_is_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    from singulr.bot import status

    status.reset_polling_status()
    status.on_polling_error(Conflict("x"))
    later = time.monotonic() + status.CONFLICT_CLEAR_SECONDS + 1
    monkeypatch.setattr(status.time, "monotonic", lambda: later)

    assert status.bot_running(_bot()) is True
    status.reset_polling_status()


def test_other_polling_errors_do_not_mark_the_bot_down() -> None:
    from singulr.bot import status

    status.reset_polling_status()
    status.on_polling_error(NetworkError("blip"))

    assert status.bot_running(_bot()) is True


@pytest.mark.parametrize(
    "url",
    ["", "http://verify.example.org", "https://localhost:8000", "https://127.0.0.1", "nonsense"],
)
def test_links_that_would_not_open_are_reported(url: str) -> None:
    from singulr.startup_checks import config_problems

    settings = Settings(bot_token=TOKEN, public_base_url=url, admin_api_key="a-long-random-key")

    [problem] = config_problems(settings)

    assert "PUBLIC_BASE_URL" in problem
    assert "\n" not in problem


@pytest.mark.parametrize("key", ["", "changeme", "CHANGE-ME", "<your-admin-key>"])
def test_a_weak_operator_key_is_reported(key: str) -> None:
    from singulr.startup_checks import config_problems

    settings = Settings(
        bot_token=TOKEN, public_base_url="https://verify.example.org", admin_api_key=key
    )

    [problem] = config_problems(settings)

    assert "ADMIN_API_KEY" in problem


def test_a_staged_host_without_a_token_has_no_problems() -> None:
    from singulr.startup_checks import config_problems

    assert config_problems(Settings(bot_token="", admin_api_key="")) == []


async def test_start_up_logs_each_config_problem_once_and_health_is_degraded(
    quiet_lifespan: MagicMock, settings_env: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from singulr import main

    settings_env.set_env(BOT_TOKEN=TOKEN, PUBLIC_BASE_URL="", ADMIN_API_KEY="changeme")
    quiet_lifespan.running = True
    quiet_lifespan.updater.running = True

    async with main.lifespan(main.app):
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health")
            await client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert len(_lines(caplog, "PUBLIC_BASE_URL")) == 1
    assert len(_lines(caplog, "ADMIN_API_KEY")) == 1


async def test_nobody_is_told_they_are_in_while_the_bot_is_down(
    settings_env: pytest.MonkeyPatch,
) -> None:
    from singulr.api import verify

    settings_env.set_env(BOT_TOKEN=TOKEN)
    settings_env.setattr(verify, "get_application", lambda: None)

    result = await verify._notify_bot(
        {"decision": "approve", "telegram_user_id": 1, "channel_id": 2}
    )

    assert result == "unavailable"


# --- 5: old data is removed -------------------------------------------------


def _token(name: str, *, expired_ago: timedelta, used: bool = False, visitor: str | None = None):
    return VerificationToken(
        token=name, telegram_user_id=1, channel_id=2, used=used,
        expires_at=datetime.now(UTC) - expired_ago, bound_visitor_id=visitor,
    )


def _session_row(user: int, action: str, age: timedelta) -> IPSession:
    return IPSession(
        ip_hash="h", telegram_user_id=user, channel_id=2, action=action,
        timestamp=datetime.now(UTC) - age,
    )


def _message(features: dict, age: timedelta) -> MessageLog:
    return MessageLog(
        telegram_user_id=1, channel_id=2, message_features=features,
        timestamp=datetime.now(UTC) - age,
    )


async def _purge(db_session: AsyncSession) -> None:
    from singulr.services.retention import purge_old_data

    await purge_old_data(async_sessionmaker(db_session.bind, expire_on_commit=False))
    db_session.expire_all()


def test_links_are_kept_longer_than_start_looks_back() -> None:
    from singulr.bot.handlers import VERIFY_RECENT_DAYS
    from singulr.services.retention import TOKEN_RETENTION_DAYS

    assert TOKEN_RETENTION_DAYS > VERIFY_RECENT_DAYS


async def test_old_links_are_deleted_in_batches(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from singulr.services import retention

    monkeypatch.setattr(retention, "RETENTION_BATCH_SIZE", 2)
    db_session.add_all(_token(f"used{i}", expired_ago=LONG_AGO, used=True) for i in range(5))
    db_session.add_all(
        [
            _token("old-unused", expired_ago=LONG_AGO),
            _token("recent", expired_ago=timedelta(days=2), used=True),
            _token("live", expired_ago=-timedelta(minutes=5)),
        ]
    )
    await db_session.commit()

    await _purge(db_session)

    left = set((await db_session.scalars(select(VerificationToken.token))).all())
    assert left == {"recent", "live"}


async def test_fallback_ids_are_kept_while_the_watcher_reads_them(
    db_session: AsyncSession, settings_env: pytest.MonkeyPatch
) -> None:
    settings_env.set_env(CONTRACT_ADDRESS="0x" + "1" * 40, WALLET_PRIVATE_KEY="0x" + "1" * 64)
    db_session.add_all(
        [
            _token("fallback", expired_ago=LONG_AGO, visitor="fb_abc"),
            _token("strong", expired_ago=LONG_AGO, visitor="strong"),
            _token("unbound", expired_ago=LONG_AGO),
        ]
    )
    await db_session.commit()

    await _purge(db_session)

    assert (await db_session.scalars(select(VerificationToken.token))).all() == ["fallback"]


async def test_old_sessions_are_deleted_but_the_last_admission_is_kept(
    db_session: AsyncSession,
) -> None:
    db_session.add_all(
        [
            _session_row(1, "opened", LONG_AGO),
            _session_row(1, "block", LONG_AGO),
            _session_row(1, "approve", LONG_AGO + timedelta(days=1)),
            _session_row(1, "flag", LONG_AGO),
            _session_row(1, "opened", timedelta(days=29)),
        ]
    )
    await db_session.commit()

    await _purge(db_session)

    left = (await db_session.scalars(select(IPSession.action).order_by(IPSession.id))).all()
    assert left == ["flag", "opened"]


async def test_a_longer_attempt_window_keeps_sessions_longer(
    db_session: AsyncSession, settings_env: pytest.MonkeyPatch
) -> None:
    settings_env.set_env(ATTEMPT_INTEL_WINDOW_DAYS="120")
    db_session.add(_session_row(1, "block", LONG_AGO))
    await db_session.commit()

    await _purge(db_session)

    assert (await db_session.scalars(select(IPSession.action))).all() == ["block"]


async def test_old_messages_go_and_alert_marks_and_records_stay(
    db_session: AsyncSession,
) -> None:
    old = datetime.now(UTC) - LONG_AGO
    db_session.add_all(
        [
            _message({"words": 1}, LONG_AGO),
            _message({"words": 2}, timedelta(days=1)),
            _message({"watcher_alert_ban": "7"}, LONG_AGO),
            Ban(telegram_user_id=7, fingerprint_hash="f", banned_at=old),
            Profile(
                telegram_user_id=7, device_type="mobile", fingerprint_hash="f",
                keystroke_profile={}, created_at=old,
            ),
            ChatRole(chat_id=2, role="channel", created_at=old),
        ]
    )
    await db_session.commit()

    await _purge(db_session)

    features = (await db_session.scalars(select(MessageLog.message_features))).all()
    assert features == [{"words": 2}, {"watcher_alert_ban": "7"}]
    for model in (Ban, Profile, ChatRole):
        assert len((await db_session.scalars(select(model))).all()) == 1


async def test_start_up_runs_retention(
    quiet_lifespan: MagicMock, settings_env: pytest.MonkeyPatch
) -> None:
    import asyncio

    from singulr import main

    settings_env.set_env(BOT_TOKEN="")

    async with main.lifespan(main.app):
        await asyncio.sleep(0)

    main.run_retention_loop.assert_awaited_once()


async def test_retention_runs_daily_and_survives_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from singulr.services import retention

    purge = AsyncMock(side_effect=[OSError("db away"), {}])
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
    monkeypatch.setattr(retention, "purge_old_data", purge)
    monkeypatch.setattr(retention.asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await retention.run_retention_loop()

    assert purge.await_count == 2
    sleep.assert_awaited_with(24 * 60 * 60)


# --- 6: the container -------------------------------------------------------


def _chain_without_abi(settings_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from singulr.services import blockchain

    settings_env.setattr(blockchain, "_ARTIFACT_PATH", tmp_path / "BanRegistry.json")


@pytest.mark.parametrize(("chain_on", "expected_lines"), [(False, 0), (True, 1)])
async def test_a_missing_abi_is_said_once_and_only_with_the_chain_on(
    quiet_lifespan: MagicMock, settings_env: pytest.MonkeyPatch, tmp_path: Path,
    caplog: pytest.LogCaptureFixture, chain_on: bool, expected_lines: int,
) -> None:
    from singulr import main

    _chain_without_abi(settings_env, tmp_path)
    settings_env.set_env(
        BOT_TOKEN="",
        CONTRACT_ADDRESS="0x" + "1" * 40 if chain_on else "",
        WALLET_PRIVATE_KEY="0x" + "1" * 64 if chain_on else "",
    )

    async with main.lifespan(main.app):
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            body = (await client.get("/health")).json()
            await client.get("/health")

    assert body["chain_enabled"] is chain_on
    assert body["chain_available"] is False
    assert len(_lines(caplog, "artifacts")) == expected_lines
    if not chain_on:
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_the_watcher_does_not_warn_again_without_the_abi(
    db_session: AsyncSession, settings_env: pytest.MonkeyPatch, tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from singulr.services.blockchain import ChainClient
    from singulr.services.watcher import find_watcher_matches

    _chain_without_abi(settings_env, tmp_path)
    settings_env.set_env(CONTRACT_ADDRESS="0x" + "1" * 40, WALLET_PRIVATE_KEY="0x" + "1" * 64)
    db_session.add(
        Profile(
            telegram_user_id=7, device_type="mobile", fingerprint_hash="0x" + "2" * 64,
            keystroke_profile={},
        )
    )
    await db_session.commit()

    assert await find_watcher_matches(db_session, ChainClient()) == []

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_the_image_runs_as_a_non_root_user_and_carries_the_abi() -> None:
    text = (REPO / "Dockerfile").read_text(encoding="utf-8")
    runtime = text.split("AS runtime", 1)[1]

    assert "\nUSER singulr\n" in runtime
    assert "/ctx/artifacts ./artifacts" in runtime


def test_the_build_context_leaves_out_local_state() -> None:
    lines = (REPO / ".dockerignore").read_text(encoding="utf-8").splitlines()

    for entry in (
        "**/.env", "**/*.db", "cache", ".git", "tests", ".claude", "**/node_modules",
    ):
        assert entry in lines


# --- 7: the env template matches the code -----------------------------------


def test_env_example_lists_every_setting_with_a_comment() -> None:
    lines = (REPO / ".env.example").read_text(encoding="utf-8").splitlines()
    for name in Settings.model_fields:
        key = f"{name.upper()}="
        [index] = [i for i, line in enumerate(lines) if line.removeprefix("# ").startswith(key)]
        assert lines[index - 1].startswith("# "), name


@pytest.mark.parametrize(
    "name",
    [
        "FINGERPRINT_SECRET_KEY", "CHAIN_EXPLORER", "KEYSTROKE_SIMILARITY_THRESHOLD",
        "BAN_EVASION_AUTO_DENY_THRESHOLD", "LOCAL_SIMILARITY_FLAG_THRESHOLD",
        "DEFAULT_AI_PENDING_SCORE_THRESHOLD", "BAN_DECAY_MONTHS",
    ],
)
def test_env_example_marks_settings_that_do_nothing(name: str) -> None:
    lines = (REPO / ".env.example").read_text(encoding="utf-8").splitlines()
    [index] = [i for i, line in enumerate(lines) if line.removeprefix("# ").startswith(f"{name}=")]

    assert "No effect" in lines[index - 1]


# --- 8: evidence is published only for people who got in --------------------


@pytest.mark.parametrize(
    ("outcome", "published"),
    [("approve", True), ("flag", True), ("pending", False), ("block", False),
     ("unavailable", False)],
)
async def test_only_an_admitted_person_is_registered_and_linked(
    api_client: httpx.AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch, outcome: str, published: bool,
) -> None:
    from singulr.services.tokens import create_token
    from tests.test_api_verify import _submit_body
    from tests.verify_helpers import challenge_proof_for

    register = AsyncMock()

    async def notify(_payload) -> str:
        register.assert_not_awaited()
        assert (await db_session.scalars(select(Identity))).all() == []
        return outcome

    monkeypatch.setattr("singulr.api.verify._chain.register_fingerprint", register)
    monkeypatch.setattr("singulr.api.verify._notify_bot", notify)
    token = await create_token(db_session, telegram_user_id=4040, channel_id=42)
    proof = await challenge_proof_for(api_client, token)

    response = await api_client.post(
        "/api/verify/submit", json=_submit_body(token, challenge_proof=proof)
    )

    assert response.json()["decision"] == ("approve" if published else outcome)
    assert register.await_count == int(published)
    assert bool((await db_session.scalars(select(Identity))).all()) is published
