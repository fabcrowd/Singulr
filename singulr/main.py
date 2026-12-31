"""FastAPI application and verification page."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from telegram import Update
from telegram.error import InvalidToken, TelegramError

from singulr.api.admin import router as admin_router
from singulr.api.verify import router as verify_router
from singulr.bot.chat_setup import load_chat_roles_into_settings
from singulr.bot.handlers import build_bot_application
from singulr.bot.runtime import set_application
from singulr.bot.status import bot_running, on_polling_error, reset_polling_status
from singulr.config import get_settings
from singulr.db import init_db, engine
from singulr.logging_setup import configure_logging, redact_all_handlers
from singulr.middleware.body_limit import VerifyBodyLimitMiddleware
from singulr.middleware.logging import RequestLoggingMiddleware, configure_access_logging
from singulr.services.blockchain import ChainClient
from singulr.services.retention import run_retention_loop
from singulr.startup_checks import config_problems

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parents[1] / "static"
# How long after start-up a configured bot may still be coming up before /health fails.
BOT_STARTUP_GRACE_SECONDS = 60
# Between tries to reach Telegram at start-up: doubled each time, up to the cap.
BOT_RETRY_FIRST_SECONDS = 5
BOT_RETRY_MAX_SECONDS = 300
_retry_sleep = asyncio.sleep
_bot_app = None
_bot_start_failed = False
_bot_task: asyncio.Task | None = None
_app_started_at: float | None = None

# Every update type a handler needs. Telegram sends chat_member only when it is named.
ALLOWED_UPDATES = [
    Update.MESSAGE,
    Update.EDITED_MESSAGE,
    Update.CHANNEL_POST,
    Update.EDITED_CHANNEL_POST,
    Update.CALLBACK_QUERY,
    Update.MY_CHAT_MEMBER,
    Update.CHAT_MEMBER,
    Update.CHAT_JOIN_REQUEST,
]


async def _start_bot() -> None:
    """Start polling. A rejected token leaves the web side up and the bot reported down.

    Raises TelegramError when Telegram cannot be reached, with nothing left running.
    """
    global _bot_app, _bot_start_failed
    bot_app = None
    try:
        bot_app = build_bot_application()
        await bot_app.initialize()
        from singulr.bot.inbox import JoinQueue

        if isinstance(getattr(bot_app, "update_queue", None), JoinQueue):
            await bot_app.update_queue.restore()
        await bot_app.start()
        if bot_app.updater:
            # Updates queued while the app was down are handled, not dropped.
            await bot_app.updater.start_polling(
                drop_pending_updates=False,
                allowed_updates=ALLOWED_UPDATES,
                error_callback=on_polling_error,
            )
    except InvalidToken:
        # The library's message quotes the token, so it is not logged.
        _bot_start_failed = True
        logger.error(
            "BOT_TOKEN is malformed or was rejected by Telegram. Copy the token from "
            "@BotFather into BOT_TOKEN and restart."
        )
        if bot_app is not None:
            await _discard(bot_app)
        return
    except Exception:
        if bot_app is not None:
            await _discard(bot_app)
        raise
    _bot_app = bot_app
    set_application(_bot_app)
    logger.info("Telegram bot started")


async def _discard(bot_app) -> None:
    """Stop whatever part of a failed start did come up."""
    steps = [bot_app.updater.stop] if bot_app.updater else []
    for step in (*steps, bot_app.stop, bot_app.shutdown, bot_app.bot.shutdown):
        with contextlib.suppress(Exception):
            await step()


def _next_delay(delay: float) -> float:
    return min(delay * 2, BOT_RETRY_MAX_SECONDS)


async def _try_start_bot(attempt: int, delay: float) -> bool:
    """One attempt; False, with one log line, when the bot could not be started."""
    try:
        await _start_bot()
    except Exception as exc:  # noqa: BLE001 — any error is retried, never the end of the bot
        # The message of a network error can quote the request URL, so only its kind is said.
        logger.log(
            logging.WARNING if isinstance(exc, TelegramError) else logging.ERROR,
            "Could not %s (attempt %d, %s); trying again in %g seconds",
            "reach Telegram" if isinstance(exc, TelegramError) else "start the bot",
            attempt,
            type(exc).__name__,
            delay,
        )
        return False
    return True


async def _keep_starting_bot() -> None:
    """Try again, further apart each time, until the bot starts."""
    attempt, delay = 1, BOT_RETRY_FIRST_SECONDS
    while True:
        await _retry_sleep(delay)
        attempt, delay = attempt + 1, _next_delay(delay)
        if await _try_start_bot(attempt, delay):
            return


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize DB and start Telegram bot polling."""
    global _bot_app, _bot_start_failed, _bot_task, _app_started_at
    _app_started_at = time.monotonic()
    _bot_app, _bot_start_failed = None, False
    reset_polling_status()
    # uvicorn may have set up its handlers after this module was imported.
    redact_all_handlers()
    await init_db()
    await load_chat_roles_into_settings()
    settings = get_settings()
    for problem in config_problems(settings):
        logger.error(problem)
    missing = ChainClient().missing_artifact
    if missing:
        logger.error(
            "The chain is on (CONTRACT_ADDRESS, WALLET_PRIVATE_KEY) but %s is missing, so "
            "the chain registry is unavailable. Run `npm run compile` to create artifacts/, "
            "then restart or rebuild.",
            missing,
        )
    retention = asyncio.create_task(run_retention_loop())
    _bot_task = None
    if settings.bot_configured and not await _try_start_bot(1, BOT_RETRY_FIRST_SECONDS):
        _bot_task = asyncio.create_task(_keep_starting_bot())
    yield
    for task in (retention, _bot_task):
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    if _bot_app:
        if _bot_app.updater:
            await _bot_app.updater.stop()
        await _bot_app.stop()
        await _bot_app.shutdown()


_settings = get_settings()
configure_logging(_settings.log_level, secrets=(_settings.bot_token,))
configure_access_logging(log_json=_settings.log_json)
redact_all_handlers()

app = FastAPI(title="Singulr", version="0.1.0", lifespan=lifespan)
# Added first, so it runs inside the logging and a refusal is logged.
app.add_middleware(VerifyBodyLimitMiddleware)
app.add_middleware(RequestLoggingMiddleware, log_json=_settings.log_json)
app.include_router(verify_router)
app.include_router(admin_router)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/health")
async def health() -> JSONResponse:
    """Health check with component status.

    503 when the database is unreachable or a configured bot stays down. A configuration
    mistake is reported as degraded with 200: the start-up log names it.
    """
    settings = get_settings()
    db_ok = True
    try:
        async with engine.connect() as conn:
            # A pooled connection opens without touching the server, so ask it something.
            await conn.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001
        db_ok = False
    chain = ChainClient()
    uptime_seconds = round(time.monotonic() - _app_started_at, 2) if _app_started_at else 0.0
    polling = bot_running(_bot_app)
    bot_down = (
        settings.bot_configured and not polling and uptime_seconds >= BOT_STARTUP_GRACE_SECONDS
    )
    failed = not db_ok or bot_down
    degraded = failed or _bot_start_failed or bool(config_problems(settings))
    return JSONResponse(
        {
            "status": "degraded" if degraded else "ok",
            "version": app.version,
            "uptime_seconds": uptime_seconds,
            "db_ok": db_ok,
            "bot_configured": settings.bot_configured,
            "bot_running": polling,
            "chain_enabled": chain.enabled,
            "chain_available": chain.reads_available,
        },
        status_code=503 if failed else 200,
    )


@app.get("/verify", response_model=None)
async def verify_page(token: str = "") -> FileResponse | HTMLResponse:
    """Serve verification webpage."""
    index = STATIC_DIR / "verify.html"
    if index.exists():
        return FileResponse(
            index,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
            },
        )
    return HTMLResponse("<h1>verify.html missing</h1>", status_code=500)


@app.get("/terms", response_model=None)
async def terms_page() -> FileResponse | HTMLResponse:
    """Serve terms of service page."""
    page = STATIC_DIR / "terms.html"
    if page.exists():
        return FileResponse(page)
    return HTMLResponse("<h1>terms.html missing</h1>", status_code=500)


@app.get("/privacy", response_model=None)
async def privacy_page() -> FileResponse | HTMLResponse:
    """Serve privacy policy page."""
    page = STATIC_DIR / "privacy.html"
    if page.exists():
        return FileResponse(page)
    return HTMLResponse(
        """<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Privacy Policy — Singulr</title>
<link rel="stylesheet" href="/static/verify.css?v=20260719c" />
<style>.card{width:min(700px,100%);line-height:1.6}a{color:var(--accent)}</style>
</head>
<body>
<main class="card">
<h1>Privacy Policy</h1>
<p>Singulr collects the following data during the join verification process:</p>
<ul>
  <li><strong>Device fingerprint</strong> — a hash derived from browser characteristics. The raw value is never stored; only the hash is kept.</li>
  <li><strong>Device values</strong> — screen size, pixel ratio, color depth, time zone, platform and touch points. Only one combined hash is stored. Used, together with the IP address hash, to recognise a banned person who returns in another browser.</li>
  <li><strong>Legacy verification</strong> &mdash; The current page collects no keystrokes. Older pages may send key timings used for a numerical profile. To detect repeated samples we keep at most two timing patterns per account and community for 7 days, without keys or text. Daily cleanup removes these patterns after about 8 days at most.</li>
  <li><strong>IP address hash</strong> — a one-way hash of your IP address. The raw IP is never stored.</li>
  <li><strong>Telegram user ID and display name</strong> — provided by Telegram when you request to join.</li>
  <li><strong>Action record</strong> — each action the bot or an admin took about your request or membership in a community (for example admitted, held, declined, banned), with your name at that time and the reason. It is removed after 365 days. For an admin, it also holds the admin's name and account id beside each action they took, for the same time.</li>
  <li><strong>Browser identifier</strong> — a random identifier that the verify page keeps in your browser's storage and sends with each check. Only its hash is stored on the server. It is used to recognise a banned device that returns and a second account in the same browser. It stays on your device until you clear the site's data; on the server the hash is kept with your profile and any ban record, which are not deleted automatically.</li>
</ul>
<p>Logged messages (writing-style summaries, never the text) are removed after 30 days, except the newest logged message of each person in each chat, which is kept longer with the username and display name of that time. When an admin approves your appeal, the record that clears your account of those bans is kept until your account is banned again. A request to join whose link you never use is closed after 14 days.</p>
<p>This data is used solely to enforce community safety rules and prevent ban evasion. It is not sold to third parties. Raw messages are never stored; only statistical writing-style summaries are kept for returning-user detection.</p>
<p>Your verification profile is shared across communities protected by this deployment, and accounts or devices shown to belong to the same person are linked internally. Ban records (fingerprint hash, category, severity, and community id only — no personal details) may be published to a public blockchain registry and cannot be deleted, only marked overturned. When you are let into a community that shares its bans, the hash of your device fingerprint and that community's id (its Telegram chat ID) may be published to the same registry, also if you were never banned. It is public and cannot be deleted. Nothing is published about the members of a community that keeps its bans private. See the <a href="/terms">terms of service</a>.</p>
<p>To request deletion of your locally stored data, contact the chat administrator.</p>
</main>
</body>
</html>""",
        media_type="text/html",
    )
