"""Daily removal of data that no rule reads any more.

Bans, profiles, chat registrations, the watcher's sent-once marks and the mark of an invite
link still owed are never deleted. With the chain on, a link bound to a fallback id stays
too, with everything about the person blanked: the watcher reads only that id.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, null, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import aliased
from telegram.error import TelegramError
from telegram.ext import Application, ContextTypes

from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.models import (
    ActionLog,
    IPSession,
    JoinInbox,
    MessageLog,
    Profile,
    TypingPattern,
    VerificationToken,
    WaitingPerson,
)
from singulr.services.action_log import Action, person_name, record_action
from singulr.services.chat_scope import of_this_chat
from singulr.services.markers import ALERT_MARK, LINK_OWED_MARK, is_logged_message
from singulr.services.pattern_store import PATTERN_WINDOW_DAYS
from singulr.services.reverification import MEMBER_STATUSES, STATUS_HELD, STATUS_LEFT
from singulr.services.telegram_actions import is_in_chat
from singulr.services.waiting import (
    APPEAL,
    LINK_SENT,
    NOT_REMOVED,
    forget_announced,
    forget_waiting,
    utc,
)

logger = logging.getLogger(__name__)

# Counted from expiry. /start looks back 7 days at links (handlers.VERIFY_RECENT_DAYS).
TOKEN_RETENTION_DAYS = 8
# The longest window a rule reads: ATTEMPT_INTEL_WINDOW_DAYS (30 by default, kept longer
# when set higher). The second-account-on-one-IP rule reads 24 hours.
IP_SESSION_MIN_RETENTION_DAYS = 30
# The watcher reads stored writing-style totals. From logged messages it only needs the
# chats a writer wrote in, so the newest one per person and chat stays.
MESSAGE_LOG_RETENTION_DAYS = 30
# Small batches, each its own transaction, so a busy table is never locked for long.
RETENTION_BATCH_SIZE = 500
RETENTION_BATCH_PAUSE_SECONDS = 0.05
RETENTION_INTERVAL_SECONDS = 24 * 60 * 60
_ADMITTED_ACTIONS = ("approve", "flag")
# Waiting longer than this closes the request; the person can ask again.
HELD_EXPIRY_DAYS = 14
ACTION_LOG_RETENTION_DAYS = 365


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
    newer = aliased(MessageLog)
    newer_message = (
        select(newer.id)
        .where(
            newer.telegram_user_id == MessageLog.telegram_user_id,
            newer.channel_id.is_not_distinct_from(MessageLog.channel_id),
            is_logged_message(newer),
            newer.id > MessageLog.id,
        )
        .exists()
    )
    return [
        (
            TypingPattern,
            TypingPattern.id,
            TypingPattern.created_at,
            [TypingPattern.created_at < now - timedelta(days=PATTERN_WINDOW_DAYS)],
        ),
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
                MessageLog.message_features[LINK_OWED_MARK].as_string().is_(None),
                or_(~is_logged_message(), newer_message),
            ],
        ),
        (
            ActionLog,
            ActionLog.id,
            ActionLog.at,
            [ActionLog.at < now - timedelta(days=ACTION_LOG_RETENTION_DAYS)],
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
    async with session_factory() as session:
        await session.execute(delete(JoinInbox).where(
            JoinInbox.finished < datetime.now(UTC) - timedelta(days=7)
        ))
        await session.commit()
    if get_settings().chain_enabled:
        await _blank_fallback_links(session_factory)
    return removed


async def _blank_fallback_links(session_factory: async_sessionmaker) -> None:
    """The expired links kept for their fallback id lose what is about the person."""
    cutoff = datetime.now(UTC) - timedelta(days=TOKEN_RETENTION_DAYS)
    while True:
        async with session_factory() as session:
            keys = (
                await session.scalars(
                    select(VerificationToken.token)
                    .where(
                        VerificationToken.expires_at < cutoff,
                        VerificationToken.bound_visitor_id.startswith("fb_", autoescape=True),
                        # 0 marks a row already blanked.
                        VerificationToken.telegram_user_id != 0,
                    )
                    .limit(RETENTION_BATCH_SIZE)
                )
            ).all()
            if keys:
                await session.execute(
                    update(VerificationToken)
                    .where(VerificationToken.token.in_(keys))
                    .values(
                        telegram_user_id=0,
                        join_username=None,
                        join_display_name=None,
                        join_language_code=None,
                        join_has_profile_photo=None,
                        join_channel_title=None,
                        social_profile_cache=null(),
                        social_analyzed_at=None,
                        verify_challenge_secret=None,
                    )
                )
                await session.commit()
        if len(keys) < RETENTION_BATCH_SIZE:
            return
        await asyncio.sleep(RETENTION_BATCH_PAUSE_SECONDS)


async def _old_waits(session_factory, model, age, conditions):
    """Yield (chat, user) of expired rows, a batch at a time, each row once."""
    after = 0
    while True:
        async with session_factory() as session:
            rows = (
                await session.execute(
                    select(model.id, model.channel_id, model.telegram_user_id)
                    .where(*conditions, age, model.id > after)
                    .order_by(model.id)
                    .limit(RETENTION_BATCH_SIZE)
                )
            ).all()
        for _, channel_id, user_id in rows:
            yield channel_id or get_settings().channel_id, user_id
        if len(rows) < RETENTION_BATCH_SIZE:
            return
        after = rows[-1][0]
        await asyncio.sleep(RETENTION_BATCH_PAUSE_SECONDS)


async def _latest_activity(session, channel_id: int, user_id: int) -> datetime | None:
    """The newest of: held, asked to join and got no link, or was given a link, here."""
    queries = (
        select(func.max(func.coalesce(Profile.held_at, Profile.created_at))).where(
            Profile.telegram_user_id == user_id,
            Profile.status == STATUS_HELD,
            of_this_chat(Profile.channel_id, channel_id),
        ),
        select(func.max(WaitingPerson.created_at)).where(
            WaitingPerson.telegram_user_id == user_id,
            WaitingPerson.channel_id == channel_id,
        ),
        select(func.max(VerificationToken.created_at)).where(
            VerificationToken.telegram_user_id == user_id,
            of_this_chat(VerificationToken.channel_id, channel_id),
        ),
    )
    moments = [await session.scalar(query) for query in queries]
    return max((utc(moment) for moment in moments if moment), default=None)


async def _was_member_when_held(session, channel_id: int, user_id: int) -> bool:
    """True when this chat had approved them before the newest hold here began."""
    here = (Profile.telegram_user_id == user_id, of_this_chat(Profile.channel_id, channel_id))
    held = await session.scalar(
        select(func.max(func.coalesce(Profile.held_at, Profile.created_at))).where(
            *here, Profile.status == STATUS_HELD
        )
    )
    if held is None:
        return False
    since = await session.scalar(
        select(func.min(Profile.created_at)).where(*here, Profile.status.in_(MEMBER_STATUSES))
    )
    return since is not None and utc(since) < utc(held)


async def _record_let_in(
    session_factory: async_sessionmaker, channel_id: int, user_id: int
) -> None:
    """An admin let them in by hand: the same steps as after the Approve button.

    A member's hold is only closed: no admin vouched for the device that was held.

    A banned account is not admitted; only its old wait here ends.
    One who could not be removed keeps the wait: they are still in the chat, and the admins
    must go on being told to remove them.
    """
    from singulr.bot.handlers import (
        _approve_held_profiles,
        _has_active_ban,
        _mark_no_longer_waiting,
    )

    if await _has_active_ban(user_id, channel_id):
        logger.info("%s is in %s but banned: not recorded as admitted", user_id, channel_id)
        async with session_factory() as session:
            kind = await session.scalar(
                select(WaitingPerson.kind).where(
                    WaitingPerson.telegram_user_id == user_id,
                    WaitingPerson.channel_id == channel_id,
                )
            )
        if kind == NOT_REMOVED:
            return
        await _mark_no_longer_waiting(channel_id, user_id)
        return
    async with session_factory() as session:
        member = await _was_member_when_held(session, channel_id, user_id)
    if member:
        logger.info("%s was already a member of %s: hold closed unapproved", user_id, channel_id)
        await _end_wait(session_factory, channel_id, user_id)
        return
    await _approve_held_profiles(channel_id, user_id)


async def _count_again(
    session_factory: async_sessionmaker, channel_id: int, user_id: int
) -> None:
    """A wait that could not be closed goes into the next reminder to the admins."""
    async with session_factory() as session:
        await forget_announced(session, channel_id, user_id)
        await session.commit()


async def _only_had_a_link(session, channel_id: int, user_id: int) -> bool:
    """True when nothing here was ever an admin's to decide: a link and no finished check."""
    held = await session.scalar(
        select(Profile.id)
        .where(
            Profile.telegram_user_id == user_id,
            Profile.status == STATUS_HELD,
            of_this_chat(Profile.channel_id, channel_id),
        )
        .limit(1)
    )
    kinds = await session.scalars(
        select(WaitingPerson.kind).where(
            WaitingPerson.telegram_user_id == user_id,
            WaitingPerson.channel_id == channel_id,
            WaitingPerson.kind != APPEAL,
        )
    )
    return held is None and set(kinds.all()) == {LINK_SENT}


async def _close_one(
    app: Application,
    session_factory: async_sessionmaker,
    channel_id: int,
    user_id: int,
    cutoff: datetime,
) -> bool:
    """End one expired wait; False when it is not closed.

    It is not when they were active here lately, are already in the chat, or Telegram
    cannot say whether they are (the next run asks again).
    """
    async with session_factory() as session:
        latest = await _latest_activity(session, channel_id, user_id)
        link_only = await _only_had_a_link(session, channel_id, user_id)
    if latest is not None and latest >= cutoff:
        return False
    from singulr.bot.handlers import _bot_is_gone, _protected_chats

    if link_only and channel_id not in await _protected_chats():
        # The bot no longer acts there, and the row holds the person's name.
        await _end_wait(session_factory, channel_id, user_id)
        return True
    try:
        member = await is_in_chat(app, channel_id, user_id)
    except TelegramError as exc:
        if await _bot_is_gone(app, channel_id):
            # Nothing can be asked or done there again, so asking tomorrow would not help.
            await _end_wait(session_factory, channel_id, user_id)
            return True
        logger.info("Could not check membership of %s in %s: %s", user_id, channel_id, exc)
        await _count_again(session_factory, channel_id, user_id)
        return False
    if member:
        await _record_let_in(session_factory, channel_id, user_id)
        return False
    try:
        chat = await app.bot.get_chat(channel_id)
        title = chat.title or "your community"
    except TelegramError:
        title = "your community"
    from singulr.bot.handlers import _request_is_gone

    try:
        await app.bot.decline_chat_join_request(chat_id=channel_id, user_id=user_id)
    except TelegramError as exc:
        if not _request_is_gone(exc):
            # The person can be looked up in some chats the bot has left.
            if await _bot_is_gone(app, channel_id):
                await _end_wait(session_factory, channel_id, user_id)
                return True
            # Still pending in Telegram, so they cannot ask again: keep them visible.
            logger.warning(
                "Could not decline %s in %s, will try again: %s", user_id, channel_id, exc
            )
            await _count_again(session_factory, channel_id, user_id)
            return False
        logger.info("No join request declined for %s in %s: %s", user_id, channel_id, exc)
        if link_only:
            # Withdrawn, or declined by an admin: nothing of theirs timed out.
            await _end_wait(session_factory, channel_id, user_id)
            return True
    # Only once the request is closed: a decline that keeps failing is retried every day.
    try:
        await app.bot.send_message(
            chat_id=user_id,
            text=(
                f"Your request to join {title} timed out. Ask to join again to get a new link."
            ),
        )
    except TelegramError as exc:
        logger.info("Could not tell %s that their request timed out: %s", user_id, exc)
    from singulr.bot.handlers import log_decision, log_identity

    # Before the wait ends: its row can hold the only copy of the name.
    who = await log_identity(user_id, channel_id)
    await log_decision(
        app,
        channel_id,
        user_id,
        "⌛ Join request closed",
        f"It waited {HELD_EXPIRY_DAYS} days without a decision.",
        who=who,
    )
    await _end_wait(session_factory, channel_id, user_id)
    await record_action(
        Action.EXPIRED,
        channel_id=channel_id,
        subject_id=user_id,
        subject_name=person_name(*who),
        reason=f"Waited {HELD_EXPIRY_DAYS} days",
    )
    return True


async def _end_wait(
    session_factory: async_sessionmaker, channel_id: int, user_id: int
) -> None:
    """The stored side of closing: nobody is held or waiting here any more."""
    async with session_factory() as session:
        await session.execute(
            update(Profile)
            .where(
                Profile.telegram_user_id == user_id,
                Profile.status == STATUS_HELD,
                of_this_chat(Profile.channel_id, channel_id),
            )
            .values(status=STATUS_LEFT)
        )
        await forget_waiting(session, channel_id, user_id)
        await session.commit()


async def close_old_requests(
    app: Application, session_factory: async_sessionmaker = SessionLocal
) -> int:
    """Close the requests of everyone who has waited too long; returns how many."""
    cutoff = datetime.now(UTC) - timedelta(days=HELD_EXPIRY_DAYS)
    sources = (
        (
            Profile,
            func.coalesce(Profile.held_at, Profile.created_at) < cutoff,
            [Profile.status == STATUS_HELD],
        ),
        # An appeal waits for its decision; there is no join request to close.
        (WaitingPerson, WaitingPerson.created_at < cutoff, [WaitingPerson.kind != APPEAL]),
    )
    closed: set[tuple[int, int]] = set()
    for model, age, conditions in sources:
        async for channel_id, user_id in _old_waits(session_factory, model, age, conditions):
            # A record with no chat belongs to none when no primary chat is configured.
            if not channel_id or (channel_id, user_id) in closed:
                continue
            if await _close_one(app, session_factory, channel_id, user_id, cutoff):
                closed.add((channel_id, user_id))
    return len(closed)


async def run_close_old_requests_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """The daily clean-up of requests; a bot job, because it needs the bot."""
    try:
        logger.info("Closed old join requests: %d", await close_old_requests(context.application))
    except Exception:  # noqa: BLE001 — one bad day must not stop the job
        logger.exception("Could not close old requests; trying again tomorrow")


async def run_retention_loop() -> None:
    """Purge at start-up and then once a day, until cancelled."""
    while True:
        try:
            logger.info("Removed old rows: %s", await purge_old_data())
        except Exception:  # noqa: BLE001 — one bad day must not stop the job
            logger.exception("Could not remove old data; trying again tomorrow")
        await asyncio.sleep(RETENTION_INTERVAL_SECONDS)
