"""Daily removal of data that no rule reads any more.

Bans, profiles, chat registrations and the watcher's sent-once marks are never deleted.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, or_, select, tuple_
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import aliased

from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.models import IPSession, MessageLog, VerificationToken
from singulr.services.watcher import ALERT_MARK

logger = logging.getLogger(__name__)

# Counted from expiry. /start looks back 7 days at links (handlers.VERIFY_RECENT_DAYS).
TOKEN_RETENTION_DAYS = 8
# The longest window a rule reads: ATTEMPT_INTEL_WINDOW_DAYS (30 by default, kept longer
# when set higher). The second-account-on-one-IP rule reads 24 hours.
IP_SESSION_MIN_RETENTION_DAYS = 30
# The watcher reads stored writing-style totals, not logged messages.
MESSAGE_LOG_RETENTION_DAYS = 30
# Small batches, each its own transaction, so a busy table is never locked for long.
RETENTION_BATCH_SIZE = 500
RETENTION_BATCH_PAUSE_SECONDS = 0.05
RETENTION_INTERVAL_SECONDS = 24 * 60 * 60
_ADMITTED_ACTIONS = ("approve", "flag")


def _expired_rules() -> list[tuple]:
    """(model, primary key, indexed time column, conditions) for every trimmed table."""
    settings = get_settings()
    now = datetime.now(UTC)
    token_rules = [VerificationToken.expires_at < now - timedelta(days=TOKEN_RETENTION_DAYS)]
    if settings.chain_enabled:
        # The watcher's chain sweep reads these to leave shared fallback ids alone.
        visitor = VerificationToken.bound_visitor_id
        token_rules.append(
            or_(visitor.is_(None), ~visitor.startswith("fb_", autoescape=True))
        )
    session_days = max(IP_SESSION_MIN_RETENTION_DAYS, settings.attempt_intel_window_days)
    # The last admission per person and chat stays: linked-account alerts read it at any age.
    # Looked up per row through the user index, so a batch never reads the whole table.
    later = aliased(IPSession)
    later_admission = (
        select(later.id)
        .where(
            later.telegram_user_id == IPSession.telegram_user_id,
            later.channel_id.is_not_distinct_from(IPSession.channel_id),
            later.action.in_(_ADMITTED_ACTIONS),
            later.id > IPSession.id,
        )
        .exists()
    )
    return [
        (VerificationToken, VerificationToken.token, VerificationToken.expires_at, token_rules),
        (
            IPSession,
            IPSession.id,
            IPSession.timestamp,
            [
                IPSession.timestamp < now - timedelta(days=session_days),
                or_(IPSession.action.not_in(_ADMITTED_ACTIONS), later_admission),
            ],
        ),
        (
            MessageLog,
            MessageLog.id,
            MessageLog.timestamp,
            [
                MessageLog.timestamp < now - timedelta(days=MESSAGE_LOG_RETENTION_DAYS),
                MessageLog.message_features[ALERT_MARK].as_string().is_(None),
            ],
        ),
    ]


async def purge_old_data(session_factory: async_sessionmaker = SessionLocal) -> dict[str, int]:
    """Delete expired rows; returns how many went from each table."""
    removed: dict[str, int] = {}
    for model, key, age, conditions in _expired_rules():
        total = 0
        # Where the last batch ended: rows that are kept are not read again.
        after: list = []
        while True:
            async with session_factory() as session:
                rows = (
                    await session.execute(
                        select(age, key)
                        .where(*conditions, *after)
                        .order_by(age, key)
                        .limit(RETENTION_BATCH_SIZE)
                    )
                ).all()
                keys = [row[1] for row in rows]
                if keys:
                    await session.execute(delete(model).where(key.in_(keys)))
                    await session.commit()
            total += len(keys)
            if len(keys) < RETENTION_BATCH_SIZE:
                break
            last_age, last_key = rows[-1]
            after = [age >= last_age, tuple_(age, key) > tuple_(last_age, last_key)]
            await asyncio.sleep(RETENTION_BATCH_PAUSE_SECONDS)
        removed[model.__tablename__] = total
    return removed


async def run_retention_loop() -> None:
    """Purge at start-up and then once a day, until cancelled."""
    while True:
        try:
            logger.info("Removed old rows: %s", await purge_old_data())
        except Exception:  # noqa: BLE001 — one bad day must not stop the job
            logger.exception("Could not remove old data; trying again tomorrow")
        await asyncio.sleep(RETENTION_INTERVAL_SECONDS)
