"""Telegram bot handlers."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from functools import partial
from math import ceil

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatID, ChatMemberStatus, ChatType
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import Application, CallbackQueryHandler, ChatJoinRequestHandler, ChatMemberHandler, CommandHandler, ContextTypes, MessageHandler, filters
from telegram.request import HTTPXRequest

from singulr.services.moderation import account_lock
from singulr.bot.admin_guide import PROTECTION_EXPLAINED
from singulr.bot.chat_setup import (
    ROLE_CHANNEL,
    ROLE_PENDING,
    ask_pending_setups,
    get_registered_channel_ids,
    on_chat_attach_callback,
    on_chat_setup_callback,
    on_my_chat_member,
    on_setup_link_callback,
    on_setup_mention,
    on_setup_remove_callback,
    send_links_owed_to,
    setup_command,
)
from singulr.bot.callbacks import answer_callback
from singulr.bot.dashboard import dashboard_command, on_dashboard_callback
from singulr.bot.group_gate import build_group_gate
from singulr.bot.install_help import INVITE_RIGHT
from singulr.bot.chat_migration import MigrationBot, on_chat_migrate
from singulr.bot.update_order import PerChatUpdateProcessor
from singulr.bot.tenant_reset import (
    help_command,
    on_readme_callback,
    on_reset_callback,
    readme_command,
    reset_command,
)
from singulr.bot.security_wizard import (
    build_security_wizard_handler,
    is_old_question,
    on_setup_policy_callback,
    remembers_admin,
    security_cancel,
)
from singulr.bot.ban_flow import (
    REASON_PREFIX,
    category_keyboard,
    is_ban_start,
    parse_category_step,
    parse_severity_step,
    severity_keyboard,
)
from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.copy.chat import chat_word_of
from singulr.copy.member import BANNED_DM, BANNED_IN_DM, BANNED_NO_CHAT_DM, CHAT_UNAVAILABLE_DM
from singulr.domain.ban_taxonomy import (
    DEVICE_MATCH_REASONS,
    EXISTING_BAN_REASON,
    BanCategory,
    BanSeverity,
)
from singulr.models import (
    Ban,
    ChatRole,
    IPSession,
    MessageLog,
    Profile,
    StylometryProfile,
    VerificationToken,
    WaitingPerson,
)
from singulr.services.action_log import Action, person_name, record_action
from singulr.services.bans import (
    TELEGRAM_BAN_REASON,
    lift_derived_refusals,
    lift_known_ban_refusals,
)
from singulr.services.bans import record_ban as persist_ban
from singulr.services.ban_history import format_ban_history_list
from singulr.services.stylometry import extract_features, merge_feature_vectors
from singulr.services.retention import RETENTION_INTERVAL_SECONDS, run_close_old_requests_job
from singulr.services.telegram_actions import (
    MAX_MESSAGE_LENGTH,
    alert_failed_unbans,
    alert_link_not_sent,
    ban_member,
    build_alert_card,
    decision_line,
    forget_held_digest,
    format_admin_profile_details,
    get_channel_title,
    grant_access,
    is_in_chat,
    is_in_chat_before_approving,
    log_to_channel,
    log_to_ops_channel,
    named,
    notify_admit_failed,
    notify_request_gone,
    notify_letting_in,
    notify_linked_accounts,
    notify_user_denied,
    notify_user_result,
    publish_ban,
    resolve_admin_ops_chat_id,
    resolve_log_chat_id,
    send_to_admins,
    send_to_chat,
    send_verification_dm,
)
from singulr.services.waiting import (
    APPEAL,
    HELD,
    LATE_REQUEST,
    LINK_NOT_SENT,
    LINK_SENT,
    NOT_REMOVED,
    UNDECIDED,
    Waiting,
    UNCHECKED,
    end_wait_for_link,
    mark_announced,
    mark_refusing,
    record_waiting,
    remove_waiting,
    waiting_people,
)
from singulr.services.channel_policy import get_effective_channel_policy
from singulr.bot.inbox import JoinQueue
from singulr.services.join_velocity import record_join_request
from singulr.services.outbound import retry_seconds, sender
from singulr.services.reverification import (
    MEMBER_STATUSES,
    STATUS_APPROVED,
    STATUS_HELD,
    STATUS_LEFT,
    STATUS_REVERIFICATION_REQUIRED,
    require_reverification,
)
from singulr.services.social_profile import SocialProfileContext, analyze_social_profile
from singulr.services.tokens import TokenRateLimitError, create_token
from sqlalchemy import select
from sqlalchemy import update as sql_update
from sqlalchemy.exc import SQLAlchemyError
from singulr.services.admission import record_admission
from singulr.services.blockchain import ChainClient
from singulr.services.chain_reconcile import reconcile_chain_writes
from singulr.services.chat_scope import of_this_chat
from singulr.services.identity import is_known_in_chat
from singulr.services.matching import Decision, active_account_ban, is_own_ban
from singulr.services.reinstatement import BAN_STATUS_ACTIVE, local_unban
from singulr.services.watcher import fallback_hashes, find_watcher_matches, mark_watcher_alerted

logger = logging.getLogger(__name__)

# How long after asking to join a person can still get a link with /start.
VERIFY_RECENT_DAYS = 7
NOT_ADMIN_TEXT = "Only administrators can use this action."
# Telegram lets a bot message a join requester for 5 minutes (ChatJoinRequest.user_chat_id).
STALE_JOIN_SECONDS = 300
# How long a channel's linked discussion group, or its having none, is trusted.
LINKED_CHAT_CACHE_SECONDS = 300
# Quiet time after the last queued request before the one alert about them goes out.
STALE_ALERT_DELAY_SECONDS = 20
# Left free in the late-request alert for its heading and the private note.
_STALE_HEADING_ROOM = 500
NO_RECORD_TEXT = "I have no record of that person in this chat."
HELD_SHOWN = 10
BAN_HISTORY_SHOWN = 10
# Seconds between the membership reads that follow a failed approval.
ADMIT_CHECK_DELAYS = (1, 3)
# A longer flood wait before one of those reads ends the check.
ADMIT_CHECK_MAX_WAIT_SECONDS = 5
HELD_WRONG_PLACE_TEXT = "Send /held in the alerts chat or in a private chat with me."
_STALE_KEY = "stale_join_requests"
_STALE_JOB_KEY = "stale_join_jobs"
_WATCHER_REASONS = {
    "stylometry_match": "Their writing reads like that of a banned person",
    "network_ban_match": "Their device is on the shared ban list",
}
# A flood wait this short on the link message is waited out, then tried once more.
LINK_DM_MAX_WAIT_SECONDS = 5
_link_sleep = asyncio.sleep
# How often waiting people nobody was told about are looked for.
WAITING_REMINDER_MINUTES = 10
# How long a new wait is left to its own alert before the reminder covers it.
WAITING_GRACE_MINUTES = 2
# After start-up, when the first look covers alerts lost in a restart.
WAITING_STARTUP_DELAY_SECONDS = 30
_REMINDERS_KEY = "waiting_reminders"
_CLOSE_STARTUP_DELAY_SECONDS = 60
_WAITING_REASONS = {
    LINK_NOT_SENT: "I could not send this person a link.",
    LATE_REQUEST: "This person asked to join while I was not running.",
    UNDECIDED: "This person finished the check, but I could not carry out the result.",
    NOT_REMOVED: "This person was refused, but I could not ban them in Telegram.",
}
DECLINED_TEXT = "Declined. They can ask to join again and will get a link."
NOT_WAITING_TEXT = "This person is no longer waiting. They can ask to join again."
# For a person banned here: a new request is turned down, so no link is promised.
_NEW_REQUEST_REFUSED = "They are banned here, so if they ask to join again I will turn the request down."
BANNED_DECLINED_TEXT = f"Declined. {_NEW_REQUEST_REFUSED}"
BANNED_NOT_WAITING_TEXT = f"Their join request is no longer open. {_NEW_REQUEST_REFUSED}"
# Lower-case parts of the BadRequest texts that mean the join request is gone. The Bot API
# documentation lists no error texts, so this one is not checked against Telegram.
NO_JOIN_REQUEST_ERRORS = ("hide_requester_missing",)
NOTHING_WAITING_TEXT = (
    "Hi. I check new members before they join a Telegram chat.\n"
    "To join a chat, open its invite link and tap Request to join. I will then send "
    "you a link.\n"
    f"Are you an admin? Send /help.\n\n{PROTECTION_EXPLAINED}"
)


async def _ban_history_for_fingerprint(
    fingerprint_hash: str | None, channel_id: int
) -> str | None:
    """Ban history for one community's admin cards.

    Its own bans (and the operator's and trusted chats') are listed, the newest
    BAN_HISTORY_SHOWN of them: one Telegram message cannot hold an unlimited list. Other
    communities' shared bans are only counted, by category.
    """
    if not fingerprint_hash:
        return None
    async with SessionLocal() as session:
        rows = (
            await session.scalars(select(Ban).where(Ban.fingerprint_hash == fingerprint_hash))
        ).all()
        chat = await session.get(ChatRole, channel_id)
    title = chat.title if chat else None
    own_ids = {channel_id, None, 0, *get_settings().trusted_channel_id_list}
    own = [ban for ban in rows if ban.channel_id in own_ids]
    others = [
        ban
        for ban in rows
        if ban.channel_id not in own_ids and ban.shared and ban.status == BAN_STATUS_ACTIVE
    ]
    own.sort(key=lambda ban: (ban.banned_at, ban.id))
    lines = []
    if own:
        shown = own[-BAN_HISTORY_SHOWN:]
        lines.append(format_ban_history_list(shown, channel_id=channel_id, title=title))
    if len(own) > BAN_HISTORY_SHOWN:
        lines.append(f"and {len(own) - BAN_HISTORY_SHOWN} more")
    if others:
        count = len({ban.channel_id for ban in others})
        categories = ", ".join(sorted({ban.category.replace("_", " ") for ban in others}))
        noun = "community" if count == 1 else "communities"
        lines.append(f"Banned in {count} other {noun}: {categories}")
    return "\n".join(lines) or None


async def _card_identity(user_id: int, channel_id: int) -> tuple[str | None, str | None]:
    """Display name and username of the person, as their check in this chat stored them.

    A refusal stores no profile, so the names are then on the ban it recorded.
    """
    try:
        async with SessionLocal() as session:
            row = (
                await session.execute(
                    select(Profile.display_name_snapshot, Profile.username_snapshot)
                    .where(
                        Profile.telegram_user_id == user_id,
                        of_this_chat(Profile.channel_id, channel_id),
                    )
                    .order_by(Profile.id.desc())
                    .limit(1)
                )
            ).first()
            if row is None:
                row = (
                    await session.execute(
                        select(Ban.display_name_snapshot, Ban.username_snapshot)
                        .where(Ban.telegram_user_id == user_id, Ban.channel_id == channel_id)
                        .order_by(Ban.id.desc())
                        .limit(1)
                    )
                ).first()
    except SQLAlchemyError:
        # The decision is carried out all the same; the card has the user id.
        logger.exception("Could not read the name of user %s", user_id)
        return None, None
    return (row[0], row[1]) if row else (None, None)


async def log_identity(user_id: int, channel_id: int) -> tuple[str | None, str | None]:
    """Name and username for a log line, as this chat has them stored.

    Read before the action: a decision can remove the row that holds the name.
    """
    name, username = await _card_identity(user_id, channel_id)
    if name or username:
        return name, username
    try:
        async with SessionLocal() as session:
            row = await session.scalar(
                select(WaitingPerson).where(
                    WaitingPerson.telegram_user_id == user_id,
                    WaitingPerson.channel_id == channel_id,
                )
            )
    except SQLAlchemyError:
        logger.exception("Could not read the name of user %s", user_id)
        return None, None
    return (row.name, row.username) if row else (None, None)


def _by(headline: str, admin) -> str:
    """The headline with ``{admin}`` named."""
    return headline.replace("{admin}", named(_full_name(admin), admin.username))


async def log_decision(
    app: Application,
    channel_id: int,
    user_id: int,
    headline: str,
    detail: str = "",
    *,
    admin=None,
    who: tuple[str | None, str | None] | None = None,
    user=None,
) -> None:
    """One line in the chat's log chat; nothing when it has none.

    ``{admin}`` in the headline is the admin who decided.
    """
    if not await resolve_log_chat_id(channel_id):
        return
    if admin is not None:
        headline = _by(headline, admin)
    if user is not None:
        who = (_full_name(user), user.username)
    name, username = who or await log_identity(user_id, channel_id)
    line = decision_line(headline, user_id, name, username, detail)
    await log_to_channel(app, "DECISION", line, channel_id=channel_id)


async def log_lifted_refusals(app: Application | None, lifted: list[tuple[int, int]]) -> None:
    """The lines for refusals that ended with the ban behind them."""
    for channel_id, user_id in lifted:
        who = await log_identity(user_id, channel_id)
        await record_action(
            Action.UNBANNED, channel_id=channel_id, subject_id=user_id,
            subject_name=person_name(*who), reason="Lifted with the ban it came from",
        )
        if not app:
            continue
        await log_decision(
            app,
            channel_id,
            user_id,
            "✅ Unbanned",
            "The ban that had refused them was lifted.",
            who=who,
        )


async def _awaits_decision(channel_id: int, user_id: int) -> bool:
    """True while this chat has the person held, or asking to join."""
    async with SessionLocal() as session:
        held = await session.scalar(
            select(Profile.id)
            .where(
                Profile.telegram_user_id == user_id,
                Profile.status == STATUS_HELD,
                of_this_chat(Profile.channel_id, channel_id),
            )
            .limit(1)
        )
        waits = await session.scalar(
            select(WaitingPerson.id)
            .where(
                WaitingPerson.telegram_user_id == user_id,
                WaitingPerson.channel_id == channel_id,
                WaitingPerson.kind.in_((LINK_SENT, LINK_NOT_SENT, LATE_REQUEST, UNDECIDED)),
            )
            .limit(1)
        )
    return held is not None or waits is not None


def _parse_channel_user_callback(payload: str) -> tuple[int, int]:
    """Parse `{channel_id}_{user_id}` callback payloads."""
    settings = get_settings()
    if "_" in payload:
        channel_part, user_part = payload.rsplit("_", 1)
        return int(channel_part), int(user_part)
    return settings.channel_id, int(payload)


def _rate_limit_text(retry_at: datetime | None, word: str) -> str:
    """Plain-words reply for a user who has used up their verification links."""
    if retry_at is None:
        when = "Please try again later by sending /verify to me in a private chat"
    else:
        minutes = max(1, ceil((retry_at - datetime.now(UTC)).total_seconds() / 60))
        hours, minutes = divmod(minutes, 60)
        parts = []
        if hours:
            parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
        if minutes:
            parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
        # Not "ask again": a join request still open cannot be made a second time.
        when = f"Send /verify to me in a private chat in about {' and '.join(parts)}"
    return (
        "You have requested too many verification links today. "
        f"{when}, or contact the {word} admin."
    )


async def _admit_and_tell(
    app: Application,
    channel_id: int,
    user_id: int,
    *,
    link_in_dm: bool = False,
    by_admin: bool = False,
) -> None:
    """Admit the user and DM them; say they could not be let in if admitting fails.

    A join requester is told before the approval, in words that promise nothing: Telegram
    lets a bot message them only until the request is processed. Someone already in the
    chat has no request, and is told they are in once that is confirmed.
    """
    try:
        present = await is_in_chat_before_approving(app, channel_id, user_id)
    except Exception as exc:  # noqa: BLE001 — unknown membership is treated as not a member
        logger.info("Could not check before approving %s: %s", user_id, exc)
        present = False
    if present:
        await _grant_and_confirm(app, channel_id, user_id)
        link = {"channel_id": channel_id} if link_in_dm else {}
        await notify_user_result(app, user_id, approved=True, **link)
        return
    await notify_letting_in(app, channel_id, user_id, by_admin=by_admin, with_link=link_in_dm)
    try:
        await _grant_and_confirm(app, channel_id, user_id)
    except TelegramError as exc:
        tell = notify_request_gone if _request_is_gone(exc) else notify_admit_failed
        await tell(app, user_id)
        raise


async def _grant_and_confirm(app: Application, channel_id: int, user_id: int) -> None:
    """Admit the user; a failure counts only when the chat does not show them.

    The approval may have taken effect while its reply, or the read after it, was lost.
    Recording that person as held would leave a member unlinked and offered for a ban.
    """
    try:
        await grant_access(app, channel_id, user_id)
    except TelegramError as exc:
        for delay in (*ADMIT_CHECK_DELAYS, None):
            try:
                if await is_in_chat(app, channel_id, user_id):
                    logger.info("User %s is in %s despite: %s", user_id, channel_id, exc)
                    return
                break
            except BadRequest:  # a subclass of NetworkError that a retry does not help
                break
            except RetryAfter as flood:
                wait = retry_seconds(flood.retry_after)
                if delay is None or wait > ADMIT_CHECK_MAX_WAIT_SECONDS:
                    break
                await asyncio.sleep(wait)
            except NetworkError:
                if delay is None:
                    break
                await asyncio.sleep(delay)
            except TelegramError:
                break
        raise exc


async def _approve_held_profiles(channel_id: int, user_id: int) -> None:
    """Mark this chat's stored evidence as a member's, then link and publish it."""
    await remove_waiting(channel_id, user_id)
    try:
        async with SessionLocal() as session:
            profiles = (
                await session.scalars(
                    select(Profile).where(
                        Profile.telegram_user_id == user_id,
                        Profile.status.in_((STATUS_HELD, STATUS_LEFT, "banned")),
                        of_this_chat(Profile.channel_id, channel_id),
                    )
                )
            ).all()
            for profile in profiles:
                profile.status = STATUS_APPROVED
            if profiles:
                await session.commit()
                await _record_admitted_profiles(session, channel_id, profiles)
    except SQLAlchemyError:
        # The user is already in; the admin still gets the confirmation.
        logger.exception("Could not mark held profile approved for user %s", user_id)


async def _record_admitted_profiles(session, channel_id: int, profiles: list[Profile]) -> None:
    """The same after-admission steps as for someone admitted without an admin."""
    policy = await get_effective_channel_policy(session, channel_id)
    shared_ids = await fallback_hashes(session)
    for profile in profiles:
        try:
            await record_admission(
                session,
                ChainClient(),
                telegram_user_id=profile.telegram_user_id,
                channel_id=channel_id,
                policy=policy,
                fingerprint_hash=profile.fingerprint_hash,
                device_token_hash=profile.device_token_hash,
                publishable=profile.fingerprint_hash not in shared_ids,
            )
        except SQLAlchemyError:
            raise
        except Exception:  # noqa: BLE001 — the person is in; publishing is best-effort
            logger.exception("Could not publish admitted user %s", profile.telegram_user_id)


async def _mark_no_longer_waiting(channel_id: int, user_id: int) -> None:
    """A held person whose join request is gone has nothing pending here."""
    await remove_waiting(channel_id, user_id)
    async with SessionLocal() as session:
        profiles = (
            await session.scalars(
                select(Profile).where(
                    Profile.telegram_user_id == user_id,
                    Profile.status == STATUS_HELD,
                    of_this_chat(Profile.channel_id, channel_id),
                )
            )
        ).all()
        for profile in profiles:
            profile.status = STATUS_LEFT
        if profiles:
            await session.commit()


async def _mark_missed_departure(channel_id: int, user_id: int) -> None:
    """Only a non-member can ask to join: a member's row here is a departure not seen.

    Left as a member's, a held result would not be stored and the person would wait unseen.
    """
    async with SessionLocal() as session:
        await session.execute(
            sql_update(Profile)
            .where(
                Profile.telegram_user_id == user_id,
                Profile.status.in_(MEMBER_STATUSES),
                of_this_chat(Profile.channel_id, channel_id),
            )
            .values(status=STATUS_LEFT)
        )
        await session.commit()


async def _join_facts(app: Application, user, channel_id: int) -> dict:
    """What a link records about the account, for the profile check and the admin cards."""
    title = await get_channel_title(app, channel_id)
    display_name = " ".join(part for part in (user.first_name, user.last_name) if part)
    has_profile_photo: bool | None = None
    try:
        photos = await app.bot.get_user_profile_photos(user.id, limit=1)
        has_profile_photo = photos.total_count > 0
    except Exception as exc:  # noqa: BLE001 — enrichment must not block joining
        logger.info("Could not inspect profile photo for %s: %s", user.id, exc)
    return {
        "join_username": user.username,
        "join_display_name": display_name or None,
        "join_language_code": user.language_code,
        "join_has_profile_photo": has_profile_photo,
        "join_channel_title": title,
    }


async def _send_verify_link(app: Application, message, user, channel_id: int) -> None:
    """Create a verification token and reply with the verify URL."""
    if await _has_active_ban(user.id, channel_id):
        await message.reply_text(BANNED_DM)
        return
    settings = get_settings()
    facts = await _join_facts(app, user, channel_id)
    try:
        async with SessionLocal() as session:
            token = await create_token(session, user.id, channel_id, **facts)
    except TokenRateLimitError as exc:
        word = await chat_word_of(app.bot, channel_id)
        await message.reply_text(_rate_limit_text(exc.retry_at, word))
        return
    url = f"{settings.public_base_url.rstrip('/')}/verify?token={token}"
    await message.reply_text(f"Tap to verify:\n{url}")
    # The link got through, so an earlier "no link" wait is over.
    await end_wait_for_link(channel_id, user.id)


async def _banned_from_text(app: Application, user_id: int, protected: list[int]) -> str:
    """Name the protected chats that banned the account, when the others would take it."""
    async with SessionLocal() as session:
        banning = (
            await session.scalars(
                select(Ban.channel_id)
                .where(Ban.telegram_user_id == user_id, Ban.status == BAN_STATUS_ACTIVE)
                .distinct()
            )
        ).all()
    named = [chat_id for chat_id in banning if chat_id in protected]
    # The operator's ban and a trusted chat's are refused elsewhere too: offer no other chat.
    reach = {None, 0, *get_settings().trusted_channel_id_list}
    if not named or reach.intersection(banning):
        return BANNED_NO_CHAT_DM
    names = [await get_channel_title(app, chat_id) for chat_id in named]
    return BANNED_IN_DM.format(chats=" and ".join(names))


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Manual /verify for members; first-contact install guide when nothing is linked."""
    from singulr.bot.chat_setup import admin_install_guide_text

    if not update.effective_user or not update.message:
        return
    settings = get_settings()
    async with SessionLocal() as session:
        rows = (await session.scalars(select(ChatRole).where(ChatRole.role == ROLE_CHANNEL))).all()
        pending = (
            await session.scalars(
                select(ChatRole).where(
                    ChatRole.role == ROLE_PENDING,
                    ChatRole.assigned_by == update.effective_user.id,
                )
            )
        ).all()
    options = [(row.chat_id, row.title or str(row.chat_id)) for row in rows]
    if settings.channel_id and settings.channel_id not in [cid for cid, _ in options]:
        options.insert(0, (settings.channel_id, "your chat"))
    await ask_pending_setups(update.message, pending)
    linked = await send_links_owed_to(context.bot, update.effective_user.id, rows)
    if options:
        own = await _own_verification_chats(update.effective_user.id)
        protected = [chat_id for chat_id, _ in options]
        options = [option for option in options if option[0] in own]
        if not options:
            # A ban removes the waiting record, so a banned account can have nothing here.
            for chat_id in protected:
                if await _has_active_ban(update.effective_user.id, chat_id):
                    await update.message.reply_text(
                        await _banned_from_text(
                            context.application, update.effective_user.id, protected
                        )
                    )
                    return
            if not pending and not linked:
                await update.message.reply_text(NOTHING_WAITING_TEXT)
            return
    if not options:
        if pending:
            return
        bot = await context.bot.get_me()
        await update.message.reply_text(admin_install_guide_text(bot_username=bot.username))
        return
    if len(options) > 1:
        keyboard = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(title, callback_data=f"verifych_{cid}")]
                for cid, title in options
            ]
        )
        await update.message.reply_text(
            "Which chat do you want to verify for?\n\n"
            "Installing Singulr as an admin? Send /help for the install guide.",
            reply_markup=keyboard,
        )
        return
    await _send_verify_link(
        context.application, update.message, update.effective_user, options[0][0]
    )


async def _own_verification_chats(user_id: int) -> set[int]:
    """Chats where this user asked to join recently or has a request still open, is still
    held or is to be checked again."""
    cutoff = datetime.now(UTC) - timedelta(days=VERIFY_RECENT_DAYS)
    async with SessionLocal() as session:
        recent = await session.scalars(
            select(VerificationToken.channel_id).where(
                VerificationToken.telegram_user_id == user_id,
                VerificationToken.created_at >= cutoff,
            )
        )
        chats = set(recent.all())
        waiting = await session.scalars(
            select(Profile.channel_id).where(
                Profile.telegram_user_id == user_id,
                Profile.status.in_((STATUS_HELD, STATUS_REVERIFICATION_REQUIRED)),
            )
        )
        chats.update(channel_id or get_settings().channel_id for channel_id in waiting)
        unchecked = await session.scalars(
            select(WaitingPerson.channel_id).where(
                WaitingPerson.telegram_user_id == user_id,
                WaitingPerson.kind.in_(UNCHECKED),
            )
        )
        chats.update(unchecked.all())
    # A record with no chat belongs to none when no primary chat is configured.
    return {chat for chat in chats if chat}


async def on_verify_channel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle channel pick from /start when several channels are registered."""
    query = update.callback_query
    if not query or not query.data or not query.from_user:
        return
    await answer_callback(query)
    try:
        channel_id = int(query.data.removeprefix("verifych_"))
    except ValueError:
        return
    if not query.message:
        return
    if channel_id not in await _own_verification_chats(query.from_user.id):
        banned = await _has_active_ban(query.from_user.id, channel_id)
        await query.message.reply_text(BANNED_DM if banned else NOTHING_WAITING_TEXT)
        return
    await _send_verify_link(context.application, query.message, query.from_user, channel_id)


def _is_bot_admin(user_id: int) -> bool:
    """True when the Telegram user is the configured Singulr admin."""
    admin_id = get_settings().admin_telegram_id
    return bool(admin_id) and user_id == admin_id


async def reverify_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command to flag a member for mandatory reverification."""
    if not update.effective_user or not update.message:
        return
    if not _is_bot_admin(update.effective_user.id):
        await update.message.reply_text("Only the configured admin may use /reverify.")
        return
    if not context.args:
        await update.message.reply_text("Usage: /reverify <telegram_user_id>")
        return
    try:
        target_user_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Usage: /reverify <telegram_user_id>")
        return

    async with account_lock(target_user_id), SessionLocal() as session:
        profile = await require_reverification(session, target_user_id)
    if not profile:
        await update.message.reply_text(f"No profile found for user {target_user_id}.")
        return
    await update.message.reply_text(
        f"User {target_user_id} flagged for reverification. "
        "I have not messaged them. Ask them to send me /verify to get a link."
    )


async def _protected_chats() -> list[int]:
    """The registered chats and the configured primary one."""
    async with SessionLocal() as session:
        chats = await get_registered_channel_ids(session)
    primary = get_settings().channel_id
    if primary and primary not in chats:
        chats.append(primary)
    return chats


async def _held_chats(
    app: Application, chat, user_id: int, *, as_the_group: bool = False
) -> list[int] | None:
    """Protected chats whose held people this admin may list here; None for a wrong chat."""
    chats = await _protected_chats()
    if chat.type != ChatType.PRIVATE:
        chats = [c for c in chats if await resolve_admin_ops_chat_id(c) == chat.id]
        if not chats:
            return None
        # Writing as the alerts chat itself proves being one of its administrators.
        if as_the_group:
            return chats
    else:
        # Anyone may send it in private: a repeat costs Telegram nothing for a while.
        return [c for c in chats if await remembers_admin(app.bot, c, user_id)]
    return [
        c
        for c in chats
        if await _member_status(app, c, user_id)
        in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
    ]


async def _held_people(chats: list[int]) -> list[Waiting]:
    """Everyone who waits for a decision in these chats, oldest first."""
    async with SessionLocal() as session:
        return await waiting_people(session, chats)


async def _waiting_card(app: Application, person: Waiting) -> tuple[str, InlineKeyboardMarkup]:
    """The card of one waiting person, with the buttons that fit why they wait."""
    where = await get_channel_title(app, person.channel_id)
    if person.kind == APPEAL:
        # Imported here: the appeals module uses this one's admin checks.
        from singulr.bot.appeals import waiting_appeal_card

        return await waiting_appeal_card(person, where)
    if person.kind == HELD:
        display_name, username = await _card_identity(person.user_id, person.channel_id)
        return build_alert_card(
            "PENDING_REVIEW",
            channel_id=person.channel_id,
            user_id=person.user_id,
            reason=f"Held for {where}. Waiting for your decision.",
            include_details_button=True,
            display_name=display_name,
            username=username,
        )
    who = f"{person.name}, waiting for {where}" if person.name else f"Waiting for {where}"
    text = (
        "⏳ WAITING — action required\n\n"
        f"{who}.\nUser ID: {person.user_id}\n{_WAITING_REASONS[person.kind]}"
    )
    target = f"{person.channel_id}_{person.user_id}"
    rows = [[InlineKeyboardButton("Decline", callback_data=f"decline_{target}")]]
    if person.kind != NOT_REMOVED:
        let_in = InlineKeyboardButton("Let in without a check", callback_data=f"letin_{target}")
        rows.insert(0, [let_in])
    else:
        # The denial's ban could not be stored or carried out: offer it again.
        rows.insert(0, [InlineKeyboardButton("Ban", callback_data=f"deny_{target}")])
    return text, InlineKeyboardMarkup(rows)


async def _card_delivered(person: Waiting, sent_to: int | None) -> None:
    if sent_to is not None:
        await mark_announced(person.channel_id, [person.user_id])
        forget_held_digest(person.channel_id, person.user_id)


async def held_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show an admin the oldest waiting people as cards with their buttons."""
    user, chat, message = update.effective_user, update.effective_chat, update.message
    if not user or not chat or not message:
        return
    # "sender_chat: Sender of the message when sent on behalf of a chat. For example, the
    # supergroup itself for messages sent by its anonymous administrators or a linked
    # channel for messages automatically forwarded to the channel's discussion group."
    # (python-telegram-bot, Message.sender_chat)
    as_the_group = bool(message.sender_chat) and message.sender_chat.id == chat.id
    chats = await _held_chats(context.application, chat, user.id, as_the_group=as_the_group)
    if chats is None:
        await message.reply_text(HELD_WRONG_PLACE_TEXT)
        return
    if not chats:
        await message.reply_text(NOT_ADMIN_TEXT)
        return
    # Only a forum topic's thread id can be sent to; elsewhere it names a chain of replies.
    topic = message.message_thread_id if message.is_topic_message else None
    people = await _held_people(chats)
    if not people:
        await message.reply_text("Nobody is held right now.")
        return
    for person in people[:HELD_SHOWN]:
        text, keyboard = await _waiting_card(context.application, person)
        send_to_chat(
            context.application,
            chat.id,
            text,
            reply_markup=keyboard,
            on_done=partial(_card_delivered, person),
            message_thread_id=topic,
        )
    remaining = len(people) - HELD_SHOWN
    if remaining > 0:
        more = "1 more person is" if remaining == 1 else f"{remaining} more people are"
        closing = f"{more} held. Decide these, then send /held again."
    else:
        closing = "That is everyone who is held. Tap a button under each one."
    send_to_chat(context.application, chat.id, closing, message_thread_id=topic)


async def run_waiting_reminder(app: Application) -> None:
    """One digest per chat for the waiting people that no admin has been told about."""
    # Chats whose last digest is still queued are not given another.
    queued = app.bot_data.setdefault(_REMINDERS_KEY, {})
    cutoff = datetime.now(UTC) - timedelta(minutes=WAITING_GRACE_MINUTES)
    for channel_id in await _protected_chats():
        if channel_id in queued and not queued[channel_id].done():
            continue
        users = [
            person.user_id
            for person in await _held_people([channel_id])
            if not person.announced and person.since < cutoff
        ]
        if not users:
            continue
        waits = "1 person is" if len(users) == 1 else f"{len(users)} people are"
        queued[channel_id] = await send_to_admins(
            app,
            channel_id,
            f"{waits} waiting for your decision. Send /held to go through them.",
            droppable=False,
            on_done=partial(_reminder_delivered, channel_id, users),
        )


async def _reminder_delivered(channel_id: int, users: list[int], sent_to: int | None) -> None:
    if sent_to is not None:
        await mark_announced(channel_id, users)


async def run_waiting_reminder_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await run_waiting_reminder(context.application)


def _person(user) -> str:
    """Name and username of a joiner, for admin alerts."""
    who = _full_name(user)
    return f"{who} (@{user.username})" if user.username else who


def _admin_actor(admin) -> dict:
    """Who acted, for the action log row of an admin."""
    name = _full_name(admin) if getattr(admin, "first_name", None) else None
    return {
        "actor_kind": "admin",
        "actor_id": admin.id,
        "actor_name": person_name(name, getattr(admin, "username", None)),
    }


def _full_name(user) -> str:
    return " ".join(str(part) for part in (user.first_name, user.last_name) if part) or "(no name)"


async def _record_joiner(channel_id: int, user, kind: str) -> None:
    await record_waiting(channel_id, user.id, kind, _full_name(user), user.username)


async def _record_held_joiner(channel_id: int, user, reason: str) -> None:
    """The action log row for a join request that now waits for an admin."""
    await record_action(
        Action.HELD, channel_id=channel_id, subject_id=user.id,
        subject_name=person_name(_full_name(user), user.username), reason=reason,
    )


async def _has_active_ban(user_id: int, channel_id: int) -> bool:
    """True when this community has an active ban on the account."""
    async with SessionLocal() as session:
        return await active_account_ban(session, user_id, channel_id) is not None


async def _has_own_ban(user_id: int, channel_id: int) -> bool:
    """True when this chat itself holds an active ban record on the account.

    A ban that applies here from another chat or from the operator does not count.
    """
    async with SessionLocal() as session:
        found = await session.scalar(
            select(Ban.id)
            .where(
                Ban.telegram_user_id == user_id,
                # In the primary chat this includes records with no chat.
                of_this_chat(Ban.channel_id, channel_id),
                # The operator's ban is no chat's own.
                Ban.channel_id.is_distinct_from(0),
                Ban.status == BAN_STATUS_ACTIVE,
            )
            .limit(1)
        )
    return found is not None


async def _queue_stale_request(app: Application, channel_id: int, user) -> None:
    """Collect requests too old to DM into one alert per chat."""
    # Stored at once: the alert waits in memory and can be lost.
    await _record_joiner(channel_id, user, LATE_REQUEST)
    await _record_held_joiner(channel_id, user, "Asked to join while the bot was not running.")
    app.bot_data.setdefault(_STALE_KEY, {}).setdefault(channel_id, {})[user.id] = _person(user)
    if not app.job_queue:
        await _alert_stale_requests(app, channel_id)
        return
    jobs = app.bot_data.setdefault(_STALE_JOB_KEY, {})
    if channel_id in jobs:
        jobs[channel_id].schedule_removal()

    async def _flush(_context) -> None:
        await _alert_stale_requests(app, channel_id)

    jobs[channel_id] = app.job_queue.run_once(_flush, STALE_ALERT_DELAY_SECONDS)


async def _flush_stale_requests(app: Application) -> None:
    """Send the queued late requests now, for every chat."""
    for channel_id in list(app.bot_data.get(_STALE_KEY, {})):
        job = app.bot_data.get(_STALE_JOB_KEY, {}).get(channel_id)
        if job:
            job.schedule_removal()
        await _alert_stale_requests(app, channel_id)


def _telegram_length(text: str) -> int:
    """Length as Telegram counts it, in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


async def _alert_stale_requests(app: Application, channel_id: int) -> None:
    """Tell the admins who is still waiting after the bot was not running."""
    app.bot_data.get(_STALE_JOB_KEY, {}).pop(channel_id, None)
    waiting = app.bot_data.get(_STALE_KEY, {}).pop(channel_id, {})
    if not waiting:
        return
    lines = [
        "These people asked to join while I was not running, so I could not send them "
        "a link:"
    ]
    footer = (
        "They are still waiting in the chat's join requests. Tap Approve there to let "
        "one in by hand, or tap Decline so they can ask again and get a link."
    )
    room = MAX_MESSAGE_LENGTH - _STALE_HEADING_ROOM - _telegram_length(f"{lines[0]}\n{footer}")
    for listed, (user_id, name) in enumerate(waiting.items()):
        line = f"• {name}, user ID {user_id}"
        room -= _telegram_length(line) + 1
        if room < 0:
            lines.append(f"and {len(waiting) - listed} more")
            break
        lines.append(line)
    lines.append(footer)
    await log_to_ops_channel(
        app,
        "STALE_JOIN_REQUESTS",
        channel_id=channel_id,
        body="\n".join(lines),
        # The card counts everyone, listed by name or not.
        on_done=partial(_reminder_delivered, channel_id, list(waiting)),
    )


async def _send_link_dm(app: Application, user_id: int, url: str, title: str) -> None:
    """Send the link; a short flood wait is waited out once."""
    try:
        await send_verification_dm(app, user_id, url, title)
    except RetryAfter as exc:
        wait = retry_seconds(exc.retry_after)
        if wait > LINK_DM_MAX_WAIT_SECONDS:
            raise
        await _link_sleep(wait)
        await send_verification_dm(app, user_id, url, title)


async def on_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send the joiner a verification DM; they stay outside until approved."""
    request = update.chat_join_request
    if not request or not request.from_user:
        return
    settings = get_settings()
    channel_id = request.chat.id
    user = request.from_user
    recipient = getattr(request, "user_chat_id", None)
    if not isinstance(recipient, int):
        recipient = user.id

    # The bot can be an admin of chats nobody asked it to protect: it lets nobody into those.
    if channel_id != settings.channel_id:
        async with SessionLocal() as session:
            if channel_id not in await get_registered_channel_ids(session):
                return

    # The request may be old (the bot was down): an admin can have let them in already.
    membership_known = True
    try:
        if await is_in_chat(context.application, channel_id, user.id):
            await remove_waiting(channel_id, user.id)
            return
    except Exception as exc:  # noqa: BLE001 — unknown membership is treated as not a member
        membership_known = False
        logger.info("Could not check membership of %s: %s", user.id, exc)

    # A departure is recorded only when Telegram shows they are not in the chat.
    if membership_known:
        await _mark_missed_departure(channel_id, user.id)

    if await _has_active_ban(user.id, channel_id):
        logger.debug("Declined the join request of banned user %s in %s", user.id, channel_id)
        await remove_waiting(channel_id, user.id)
        # Before the decline: Telegram refuses a message once the request is processed.
        try:
            await context.application.bot.send_message(chat_id=recipient, text=BANNED_DM)
        except TelegramError as exc:
            logger.info("Could not tell banned user %s: %s", user.id, exc)
        headline = "🛑 Refused"
        outcome = "Their join request was declined because a ban applies to this account."
        try:
            await context.application.bot.decline_chat_join_request(
                chat_id=channel_id, user_id=user.id
            )
        except TelegramError as exc:
            logger.warning("Could not decline banned user %s: %s", user.id, exc)
            # Nothing is listed: a waiting row would later promise a banned person a new link.
            if not _request_is_gone(exc):
                headline = "⚠️ Not declined"
                outcome = (
                    "A ban applies to this account, but Telegram did not confirm that their join "
                    "request was turned down. If it is still open in the chat's join requests, "
                    "decline it there."
                )
        else:
            await record_action(
                Action.DENIED, channel_id=channel_id, subject_id=user.id,
                subject_name=person_name(_full_name(user), user.username),
                reason="Account is banned in this chat",
            )
        await publish_ban(
            context.application, channel_id, user.id, headline, outcome,
            name=_full_name(user), username=user.username,
        )
        return

    sent_at = getattr(request, "date", None)
    if isinstance(sent_at, datetime) and (
        datetime.now(UTC) - sent_at > timedelta(seconds=STALE_JOIN_SECONDS)
    ):
        await _queue_stale_request(context.application, channel_id, user)
        return

    facts = await _join_facts(context.application, user, channel_id)
    title = facts["join_channel_title"]

    velocity = record_join_request(channel_id)
    if velocity.burst_started:
        await log_to_ops_channel(
            context.application,
            "JOIN_BURST",
            channel_id=channel_id,
            body=(
                f"{velocity.join_count} join requests in "
                f"{velocity.window_seconds / 60:g} minutes; "
                "joiners are still verified one by one"
            ),
        )

    try:
        async with SessionLocal() as session:
            token = await create_token(session, user.id, channel_id, **facts)
    except TokenRateLimitError as limit:
        try:
            word = await chat_word_of(context.application.bot, channel_id)
            await context.application.bot.send_message(
                chat_id=recipient,
                text=_rate_limit_text(limit.retry_at, word),
            )
            await _record_joiner(channel_id, user, LINK_SENT)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not DM rate-limited user %s: %s", user.id, exc)
            await _record_joiner(channel_id, user, LINK_NOT_SENT)
            await _record_held_joiner(
                channel_id, user,
                "Asked too many times today. No link was sent and they could not be told.",
            )
            await alert_link_not_sent(
                context.application,
                channel_id,
                user.id,
                (
                    f"{_person(user)}, user ID {user.id}, asked too many times today, "
                    "so I sent no link and could not tell them.\n"
                    "Their join request is waiting. You can approve or decline it in "
                    "the chat's join requests."
                ),
            )
        return

    url = f"{settings.public_base_url.rstrip('/')}/verify?token={token}"
    try:
        await _send_link_dm(context.application, recipient, url, title)
        # An earlier "no link" wait is over. The request is kept so that it is closed
        # if the link is never used.
        await _record_joiner(channel_id, user, LINK_SENT)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not DM user %s: %s", user.id, exc)
        who = _person(user)
        await _record_joiner(channel_id, user, LINK_NOT_SENT)
        await _record_held_joiner(channel_id, user, "The verification link could not be sent.")
        await alert_link_not_sent(
            context.application,
            channel_id,
            user.id,
            (
                f"I could not send the verification link to {who}, user ID {user.id}.\n"
                "Their join request is waiting. You can approve it by hand in the "
                "chat's join requests. Or decline it there and ask them to ask to "
                "join again."
            ),
        )


async def _watched_chats() -> set[int]:
    """The registered and configured protected chats."""
    settings = get_settings()
    async with SessionLocal() as session:
        registered = await get_registered_channel_ids(session)
    watched = set(registered)
    if settings.channel_id:
        watched.add(settings.channel_id)
    return watched


async def _linked_groups(
    watched: set[int], context: ContextTypes.DEFAULT_TYPE
) -> dict[int, int]:
    """{discussion group: its channel}; a group that is protected itself is left out."""
    linked_map = context.application.bot_data.setdefault("watcher_linked_chats", {})
    groups: dict[int, tuple[float, int]] = {}
    for channel_id in watched:
        expires, linked = linked_map.get(channel_id, (0.0, None))
        if time.monotonic() >= expires:
            try:
                channel = await context.bot.get_chat(channel_id)
            except Exception:  # noqa: BLE001 — transient API failure; retry on next message
                logger.warning("get_chat(%s) failed while resolving linked discussion group", channel_id)
                # The last answer, if there is one, still stands.
            else:
                linked = channel.linked_chat_id or 0
                expires = time.monotonic() + LINKED_CHAT_CACHE_SECONDS
                linked_map[channel_id] = (expires, linked)
        # A group moved to another channel: the newer answer counts.
        if linked and linked not in watched and expires >= groups.get(linked, (0.0, 0))[0]:
            groups[linked] = (expires, channel_id)
    return {group: channel_id for group, (_, channel_id) in groups.items()}


async def _is_watched_chat(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """True for any registered/configured channel or one of their linked discussion groups."""
    watched = await _watched_chats()
    if not watched:
        # Nothing configured yet — fail closed so we never profile arbitrary
        # chats the bot happens to sit in before onboarding.
        return False
    if chat_id in watched:
        return True
    return chat_id in await _linked_groups(watched, context)


async def on_channel_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log messages for stylometry profiling (The Watcher)."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user or not message.text:
        return
    if update.effective_chat and not await _is_watched_chat(update.effective_chat.id, context):
        return

    features = extract_features(message.text)
    if not features:
        return

    channel_id = update.effective_chat.id if update.effective_chat else None
    message_id = message.message_id if isinstance(message.message_id, int) else None
    username = user.username
    display_name = " ".join(part for part in (user.first_name, user.last_name) if part) or None
    identity_change_body: str | None = None
    # A linked discussion group's messages belong to its channel.
    watched = await _watched_chats()
    protected = channel_id
    if channel_id not in watched:
        protected = (await _linked_groups(watched, context)).get(channel_id, channel_id)
    async with SessionLocal() as session:
        profiles = (
            await session.scalars(
                select(Profile).where(
                    Profile.telegram_user_id == user.id,
                    of_this_chat(Profile.channel_id, protected),
                )
            )
        ).all()
        if profiles:
            previous_username = profiles[0].username_snapshot
            previous_display_name = profiles[0].display_name_snapshot
            # Legacy rows have no baseline. Seed them silently; subsequent
            # observed changes are logged exactly once.
            has_baseline = any(
                profile.username_snapshot is not None
                or profile.display_name_snapshot is not None
                for profile in profiles
            )
            if has_baseline and (
                previous_username != username
                or previous_display_name != display_name
            ):
                identity_change_body = "\n".join(
                    [
                        f"User ID: {user.id}",
                        f"Username: @{previous_username or '(none)'} → @{username or '(none)'}",
                        f"Display name: {previous_display_name or '(none)'} → {display_name or '(none)'}",
                    ]
                )
            for profile in profiles:
                profile.username_snapshot = username
                profile.display_name_snapshot = display_name
        session.add(
            MessageLog(
                telegram_user_id=user.id,
                channel_id=protected,
                message_id=message_id,
                username_snapshot=username,
                display_name_snapshot=display_name,
                message_features=features,
            )
        )
        row = await session.get(StylometryProfile, user.id)
        if row:
            vectors = [row.feature_vector, features]
            row.feature_vector = merge_feature_vectors(vectors, [row.message_count, 1])
            row.message_count += 1
        else:
            session.add(
                StylometryProfile(
                    telegram_user_id=user.id,
                    feature_vector=features,
                    message_count=1,
                )
            )
        await session.commit()
    if identity_change_body and channel_id is not None:
        await log_to_channel(
            context.application,
            "IDENTITY_CHANGE",
            body=identity_change_body,
            channel_id=protected,
            user_id=user.id,
        )


async def _require_ops_admin(query, channel_id: int) -> bool:
    """Return True when callback sender is an administrator of the target channel."""
    user = query.from_user
    if not user:
        return False
    try:
        member = await query.get_bot().get_chat_member(channel_id, user.id)
    except Exception:  # noqa: BLE001
        return False
    return member.status in {"administrator", "creator"}


async def _member_status(app: Application, channel_id: int, user_id: int) -> str | None:
    """The account's status in the chat, or None when Telegram does not say."""
    try:
        member = await app.bot.get_chat_member(channel_id, user_id)
    except Exception as exc:  # noqa: BLE001 — unknown status never stops an admin
        logger.info("Could not check the status of %s: %s", user_id, exc)
        return None
    return member.status


async def _refuse_unknown(query, channel_id: int, user_id: int) -> bool:
    """Answer "no record" for a person who never came to this chat."""
    async with SessionLocal() as session:
        if await is_known_in_chat(session, user_id, channel_id):
            return False
    if query.message:
        await query.message.reply_text(await no_record_text(channel_id))
    return True


async def no_record_text(channel_id: int) -> str:
    """The "no record" answer; a chat that is not stored may be an upgraded group's old id."""
    async with SessionLocal() as session:
        if await session.get(ChatRole, channel_id) is None:
            return f"{NO_RECORD_TEXT} Send /held to see everyone who is waiting."
    return NO_RECORD_TEXT


NO_REASON_NEEDED_TEXT = (
    "This ban already has a reason, or it was lifted. Nothing was changed."
)


async def _confirm_to_admin(query, text: str) -> None:
    """Answer the admin; a refused or lost answer does not stop the steps after it."""
    if not query.message:
        return
    try:
        await query.message.reply_text(text)
    except TelegramError as exc:
        logger.warning("Could not answer an admin button: %s", exc)


async def _remove_banned(query, app: Application, channel_id: int, user_id: int) -> bool:
    """Remove someone whose ban is recorded; when Telegram refuses, say so to the admin."""
    refused = await _removal_refusal(app, channel_id, user_id, tap_again=True)
    if refused is None:
        await remove_waiting(channel_id, user_id)
    else:
        await _confirm_to_admin(query, refused)
    return refused is None


async def _removal_refusal(
    app: Application, channel_id: int, user_id: int, *, tap_again: bool = False
) -> str | None:
    """Remove a banned person; what to tell an admin when Telegram refused.

    tap_again is True when the admin has a button whose second tap removes the person.
    """
    try:
        await ban_member(app, channel_id, user_id)
        return None
    except TelegramError as exc:
        logger.warning("Could not remove banned user %s from %s: %s", user_id, channel_id, exc)
        if isinstance(exc, BadRequest) and "not enough rights" in str(exc).lower():
            title = await _known_title(app, channel_id)
            where = f'"{title}"' if title else "the chat"
            fix = (
                "Turn it on (open the chat, tap its name, tap Administrators, tap me) and "
                "tap the button again, or remove them by hand."
                if tap_again
                else "Remove them by hand."
            )
            return (
                f"Ban recorded. I could not remove them from {where} because Ban Users is "
                f"turned off for me. {fix}"
            )
        return (
            f"Ban recorded. I could not remove them from the chat: {exc}. Remove them by hand."
        )


async def _known_title(app: Application, channel_id: int) -> str:
    """The chat's name as stored or as Telegram gives it; empty when neither has it."""
    async with SessionLocal() as session:
        row = await session.get(ChatRole, channel_id)
    if row and row.title:
        return row.title
    try:
        return (await app.bot.get_chat(channel_id)).title or ""
    except TelegramError:
        return ""


async def _is_uncategorised_ban(user_id: int, channel_id: int) -> bool:
    """True for a ban learned from Telegram that no admin has categorised."""
    async with SessionLocal() as session:
        found = await session.scalar(
            select(Ban.id)
            .where(
                Ban.telegram_user_id == user_id,
                Ban.channel_id == channel_id,
                Ban.status == BAN_STATUS_ACTIVE,
                Ban.reason == TELEGRAM_BAN_REASON,
            )
            .limit(1)
        )
    return found is not None


async def _is_only_refused(user_id: int, channel_id: int) -> bool:
    """True when every active record of this chat on the account is a refusal for another ban."""
    async with SessionLocal() as session:
        reasons = (
            await session.scalars(
                select(Ban.reason).where(
                    Ban.telegram_user_id == user_id,
                    Ban.channel_id == channel_id,
                    Ban.status == BAN_STATUS_ACTIVE,
                )
            )
        ).all()
    refusals = (EXISTING_BAN_REASON, *DEVICE_MATCH_REASONS)
    return bool(reasons) and all(reason in refusals for reason in reasons)


async def _refuse_second_ban(query, app: Application, channel_id: int, user_id: int) -> bool:
    """Answer "already done" when the ban is both recorded and in force in Telegram."""
    if not await _has_active_ban(user_id, channel_id):
        return False
    # A refusal is no admin's ban yet: the button is how an admin makes it one.
    if await _is_only_refused(user_id, channel_id):
        return False
    if await _member_status(app, channel_id, user_id) != ChatMemberStatus.BANNED:
        return False
    # Banned by hand, perhaps, after the bot could not: nothing is left to decide.
    await remove_waiting(channel_id, user_id)
    if query.message:
        await query.message.reply_text(f"Already done: user {user_id} is already banned.")
    return True


async def _admitted_since_held(
    app: Application, channel_id: int, user_id: int
) -> bool | None:
    """True when a hold's card is out of date: a newer check let the person in.

    None when that check admitted them but Telegram cannot say whether they are there.

    A member whose newest check was held is not one of these, and neither is someone whose
    recorded ban still has to be carried out.
    """
    if await _has_active_ban(user_id, channel_id):
        return False
    async with SessionLocal() as session:
        held = await session.scalar(
            select(Profile.id)
            .where(
                Profile.telegram_user_id == user_id,
                Profile.status == STATUS_HELD,
                of_this_chat(Profile.channel_id, channel_id),
            )
            .limit(1)
        )
        newest = await session.scalar(
            select(IPSession.action)
            .where(
                IPSession.telegram_user_id == user_id,
                of_this_chat(IPSession.channel_id, channel_id),
                # Not "opened": a page that was only looked at decides nothing.
                IPSession.action.in_([decision.value for decision in Decision]),
            )
            .order_by(IPSession.id.desc())
            .limit(1)
        )
    if held or newest not in (Decision.APPROVE.value, Decision.FLAG.value):
        return False
    try:
        return await is_in_chat_before_approving(app, channel_id, user_id)
    except TelegramError as exc:
        logger.info("Could not check %s in %s before a ban: %s", user_id, channel_id, exc)
        return None


async def _banned_here_text(user_id: int, channel_id: int, status: str | None) -> str:
    """What would lift the ban: an unban in this chat's own list lifts only its own bans."""
    settings = get_settings()
    beyond = {0, *settings.trusted_channel_id_list} - {channel_id}
    if channel_id != settings.channel_id:
        beyond.add(None)
    async with SessionLocal() as session:
        banning = (
            await session.scalars(
                select(Ban.channel_id).where(
                    Ban.telegram_user_id == user_id, Ban.status == BAN_STATUS_ACTIVE
                )
            )
        ).all()
    if beyond.intersection(banning):
        return (
            f"User {user_id} is banned by the operator or by another chat that this one "
            "trusts. Unbanning them here does not lift that ban, so I cannot let them in. "
            "The person can send /appeal to me in a private chat to ask for it to be lifted."
        )
    # An unknown status is taken to be on the list: the usual ban is in Telegram too.
    if status is not None and status != ChatMemberStatus.BANNED:
        return (
            f"User {user_id} is banned here, but they are not in the chat's Removed users "
            "list, so there is nothing to unban there. The person can send /appeal to me "
            "in a private chat to ask for the ban to be lifted, then ask to join again."
        )
    # Their old request went with the ban, so a second tap on this card cannot work.
    return (
        f"User {user_id} is banned here. Unban them first in the chat's "
        "Removed users list, then ask them to send a new join request."
    )


async def _is_still_listed(channel_id: int, user_id: int) -> bool:
    """True while this chat has the person waiting, or has its own record of them."""
    if any(person.user_id == user_id for person in await _held_people([channel_id])):
        return True
    async with SessionLocal() as session:
        return await is_known_in_chat(session, user_id, channel_id)


async def _let_in(
    query, app: Application, channel_id: int, user_id: int, status: str | None
) -> None:
    """Admit on an admin's word and answer the admin."""
    if status in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
    ):
        # Someone Telegram let in while a decision was still open here.
        waited = await _awaits_decision(channel_id, user_id)
        # Read before the wait ends: its row can hold the only copy of the name.
        who = await log_identity(user_id, channel_id) if waited else None
        await _approve_held_profiles(channel_id, user_id)
        if waited:
            await record_action(
                Action.APPROVED, channel_id=channel_id, subject_id=user_id,
                subject_name=person_name(*who), **_admin_actor(query.from_user),
            )
            await log_decision(
                app, channel_id, user_id, "✅ Approved by {admin}", "Already in.",
                admin=query.from_user, who=who,
            )
        if query.message:
            await query.message.reply_text(
                f"Already done: user {user_id} is already in the chat."
            )
        return
    who = await log_identity(user_id, channel_id)
    try:
        await _admit_and_tell(app, channel_id, user_id, by_admin=True)
    except TelegramError as exc:
        if _request_is_gone(exc):
            await _mark_no_longer_waiting(channel_id, user_id)
            if query.message:
                await query.message.reply_text(NOT_WAITING_TEXT)
            return
        logger.exception("Could not admit user %s to %s", user_id, channel_id)
        if query.message:
            await query.message.reply_text(
                f"Could not admit user {user_id}: {exc}. Check that I am an admin with "
                f"{INVITE_RIGHT} turned on, then try again."
            )
        return
    await record_action(
        Action.APPROVED, channel_id=channel_id, subject_id=user_id,
        subject_name=person_name(*who), **_admin_actor(query.from_user),
    )
    await _approve_held_profiles(channel_id, user_id)
    await log_decision(
        app, channel_id, user_id, "✅ Approved by {admin}", "Let in.",
        admin=query.from_user, who=who,
    )
    if query.message:
        title = await get_channel_title(app, channel_id)
        await query.message.reply_text(f"Approved. They are in {title}.")


async def _decline(query, app: Application, channel_id: int, user_id: int) -> None:
    """Decline the join request without a ban and answer the admin."""
    who = await log_identity(user_id, channel_id)
    try:
        await app.bot.decline_chat_join_request(chat_id=channel_id, user_id=user_id)
    except TelegramError as exc:
        if _request_is_gone(exc):
            await _mark_no_longer_waiting(channel_id, user_id)
            banned = await _has_active_ban(user_id, channel_id)
            answer = BANNED_NOT_WAITING_TEXT if banned else NOT_WAITING_TEXT
        else:
            logger.warning("Could not decline %s in %s: %s", user_id, channel_id, exc)
            answer = (
                f"Could not decline user {user_id}: {exc}. Check that I am an admin with "
                f"{INVITE_RIGHT} turned on, then try again."
            )
    else:
        await record_action(
            Action.DECLINED, channel_id=channel_id, subject_id=user_id,
            subject_name=person_name(*who), **_admin_actor(query.from_user),
        )
        await _mark_no_longer_waiting(channel_id, user_id)
        banned = await _has_active_ban(user_id, channel_id)
        answer = BANNED_DECLINED_TEXT if banned else DECLINED_TEXT
        await log_decision(
            app, channel_id, user_id, "❌ Declined by {admin}",
            "" if banned else "Not banned.", admin=query.from_user, who=who,
        )
    if query.message:
        await query.message.reply_text(answer)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline approve/ban from log channel."""
    query = update.callback_query
    if not query or not query.data:
        return
    await answer_callback(query)
    data = query.data
    try:
        target = int(data.rsplit("_", 1)[-1])
    except ValueError:
        return await _handle_decision(query, context, data)
    async with account_lock(target):
        await _handle_decision(query, context, data)


async def _list_not_removed(
    channel_id: int, user_id: int, who: tuple[str | None, str | None], recorded: bool
) -> None:
    """List a banned person who is still in the chat; the first ban also gets the row."""
    await record_waiting(channel_id, user_id, NOT_REMOVED, who[0] or "", who[1])
    if not recorded:
        await record_action(
            Action.HELD, channel_id=channel_id, subject_id=user_id,
            subject_name=person_name(*who),
            reason="Banned, but could not be removed from the chat",
        )


async def _ask_ban_reason(app: Application, admin, channel_id: int, banned) -> bool:
    """Ask the admin in private why they banned someone in Telegram; False if not asked.

    Telegram lets the bot write only to people who started a chat with it.
    """
    if admin.is_bot:
        return False
    title = await get_channel_title(app, channel_id)
    try:
        await app.bot.send_message(
            chat_id=admin.id,
            text=(
                f"You banned or removed {named(_full_name(banned), banned.username)} "
                f'(user ID {banned.id}) in "{title}".\n\n'
                "Why? Tap a reason and I will post it for the admins."
            ),
            reply_markup=category_keyboard(channel_id, banned.id, reason_only=True),
        )
    except Exception as exc:  # noqa: BLE001 — the ban stands; the notice asks instead
        logger.info("Could not ask admin %s for a ban reason: %s", admin.id, exc)
        return False
    return True


async def _handle_decision(query, context, data):
    # A reason for a ban made in Telegram. Such a button must never ban: the ban may
    # have been lifted since it was shown.
    reason_only = data.startswith(REASON_PREFIX)
    data = data.removeprefix(REASON_PREFIX)
    if data.startswith(("approve_", "permit_")):
        channel_id, user_id = _parse_channel_user_callback(data.partition("_")[2])
        if not await _require_ops_admin(query, channel_id):
            if query.message:
                await query.message.reply_text(NOT_ADMIN_TEXT)
            return
        if await _refuse_unknown(query, channel_id, user_id):
            return
        status = await _member_status(context.application, channel_id, user_id)
        if status == ChatMemberStatus.BANNED or await _has_active_ban(user_id, channel_id):
            if query.message:
                await query.message.reply_text(await _banned_here_text(user_id, channel_id, status))
            return
        await _let_in(query, context.application, channel_id, user_id, status)
    elif data.startswith("letin_"):
        channel_id, user_id = _parse_channel_user_callback(data.removeprefix("letin_"))
        if not await _require_ops_admin(query, channel_id):
            if query.message:
                await query.message.reply_text(NOT_ADMIN_TEXT)
            return
        if not await _is_still_listed(channel_id, user_id):
            if query.message:
                await query.message.reply_text(NOT_WAITING_TEXT)
            return
        status = await _member_status(context.application, channel_id, user_id)
        if status == ChatMemberStatus.BANNED or await _has_active_ban(user_id, channel_id):
            if query.message:
                await query.message.reply_text(await _banned_here_text(user_id, channel_id, status))
            return
        await _let_in(query, context.application, channel_id, user_id, status)
    elif data.startswith("decline_"):
        channel_id, user_id = _parse_channel_user_callback(data.removeprefix("decline_"))
        if not await _require_ops_admin(query, channel_id):
            if query.message:
                await query.message.reply_text(NOT_ADMIN_TEXT)
            return
        if not await _is_still_listed(channel_id, user_id):
            if query.message:
                await query.message.reply_text(NOT_WAITING_TEXT)
            return
        await _decline(query, context.application, channel_id, user_id)
    elif data.startswith("deny_"):
        channel_id, user_id = _parse_channel_user_callback(data.removeprefix("deny_"))
        if not await _require_ops_admin(query, channel_id):
            if query.message:
                await query.message.reply_text("Only administrators can use this action.")
            return
        if await _refuse_unknown(query, channel_id, user_id):
            return
        if await _refuse_second_ban(query, context.application, channel_id, user_id):
            return
        admitted = await _admitted_since_held(context.application, channel_id, user_id)
        if admitted is None:
            await _confirm_to_admin(
                query,
                f"I could not check whether user {user_id} is in the chat, so I did not ban "
                "them. Tap Deny & Ban again in a moment, or ban them in the chat's member "
                "list.",
            )
            return
        if admitted:
            await _confirm_to_admin(
                query,
                f"User {user_id} was admitted after this card was sent, so I did not ban "
                "them. To ban a member on purpose, ban them in the chat's member list; I "
                "will record it.",
            )
            return
        who = await log_identity(user_id, channel_id)
        # A tap on a ban already recorded tries the removal again: it has its rows.
        recorded = await _has_own_ban(user_id, channel_id)
        async with SessionLocal() as session:
            retried = await _retry_evidence(session, user_id, channel_id)
            # Stored with the ban: a stop before the removal leaves the person listed.
            await mark_refusing(session, channel_id, user_id, *who)
            await persist_ban(
                session,
                telegram_user_id=user_id,
                channel_id=channel_id,
                **(retried or {
                    "reason": "admin_deny",
                    "category": BanCategory.OTHER,
                    "severity": BanSeverity.HIGH,
                    **await _stored_evidence(session, user_id, channel_id),
                }),
            )
        # A ban offered again for a refusal that could not be stored keeps its reason.
        why = _why(retried["reason"]) if retried else "They denied the verification request."
        category = retried.get("category", BanCategory.OTHER) if retried else BanCategory.OTHER
        removed = False
        try:
            if not recorded:
                await record_action(
                    Action.BANNED, channel_id=channel_id, subject_id=user_id,
                    subject_name=person_name(*who), **_admin_actor(query.from_user),
                    reason=f"{why} Category: {category.value.replace('_', ' ')}.",
                )
            await publish_ban(
                context.application, channel_id, user_id,
                _by("🚫 Banned by {admin}", query.from_user),
                f"{why} Category: {category.value.replace('_', ' ')}.",
                name=who[0], username=who[1], actor_id=query.from_user.id,
            )
            # DM first: Telegram lets a bot message a join requester only until the
            # request is processed. Sending is best-effort and never stops the ban.
            await notify_user_denied(
                context.application,
                user_id,
                "Admin review denied your verification.",
            )
            removed = await _remove_banned(query, context.application, channel_id, user_id)
        finally:
            # Refused, or a step failed while the bot runs on: the marker must not stay.
            if not removed:
                await _list_not_removed(channel_id, user_id, who, recorded)
        if removed:
            word = await chat_word_of(context.application.bot, channel_id)
            await _confirm_to_admin(query, f"User {user_id} denied and banned from the {word}.")
        async with SessionLocal() as session:
            await notify_linked_accounts(context.application, session, channel_id, user_id)
    elif data.startswith("details_"):
        channel_id, user_id = _parse_channel_user_callback(data.removeprefix("details_"))
        if not await _require_ops_admin(query, channel_id):
            if query.message:
                await query.message.reply_text("Only administrators can use this action.")
            return
        if await _refuse_unknown(query, channel_id, user_id):
            return
        social_summary = None
        social_signals: list[str] = []
        social_sources: list[str] = []
        async with SessionLocal() as session:
            fingerprint_hash = (await _stored_evidence(session, user_id, channel_id))[
                "fingerprint_hash"
            ]
            policy = await get_effective_channel_policy(session, channel_id)
            # No connection is held while Telegram and the profile service are asked.
            await session.commit()
            ctx = SocialProfileContext(
                telegram_user_id=user_id,
                channel_id=channel_id,
            )
            try:
                member = await context.application.bot.get_chat_member(channel_id, user_id)
                user = member.user
                ctx = SocialProfileContext(
                    telegram_user_id=user_id,
                    channel_id=channel_id,
                    username=user.username,
                    display_name=" ".join(
                        part for part in (user.first_name, user.last_name) if part
                    )
                    or None,
                    language_code=user.language_code,
                    channel_title=await get_channel_title(context.application, channel_id),
                )
            except Exception:  # noqa: BLE001
                pass
            try:
                social = await analyze_social_profile(
                    session,
                    ctx,
                    policy=policy,
                    refresh=False,
                )
                await session.commit()
            except Exception:  # noqa: BLE001
                social = None
            if social:
                social_summary = social.summary or None
                social_signals = list(social.soft_signals)
                social_sources = list(social.sources)
        ban_history = await _ban_history_for_fingerprint(fingerprint_hash, channel_id)
        body = await format_admin_profile_details(
            context.application,
            user_id=user_id,
            channel_id=channel_id,
            ban_history=ban_history,
            social_summary=social_summary,
            social_signals=social_signals,
            social_sources=social_sources,
        )
        if query.message:
            # Telegram counts UTF-16 units and refuses a longer message outright.
            units = body.encode("utf-16-le")[: 2 * MAX_MESSAGE_LENGTH]
            await query.message.reply_text(units.decode("utf-16-le", "ignore"))
    elif data.startswith("ban_sev_"):
        step = parse_severity_step(data)
        if step is None:
            if query.message:
                await query.message.reply_text("Ban flow expired — tap Ban again.")
            return
        severity, category, channel_id, user_id = step
        if not await _require_ops_admin(query, channel_id):
            if query.message:
                await query.message.reply_text(NOT_ADMIN_TEXT)
            return
        if await _refuse_unknown(query, channel_id, user_id):
            return
        # Read before the write below, which gives the ban a category.
        categorising = await _is_uncategorised_ban(user_id, channel_id)
        if reason_only and not categorising:
            await _confirm_to_admin(query, NO_REASON_NEEDED_TEXT)
            return
        if not categorising and await _refuse_second_ban(
            query, context.application, channel_id, user_id
        ):
            return
        who = await log_identity(user_id, channel_id)
        # A tap on a ban already recorded tries the removal again: it has its rows.
        recorded = await _has_own_ban(user_id, channel_id)
        # Recorded first: the refusal of later requests must not depend on the removal.
        async with SessionLocal() as session:
            # Stored with the ban: a stop before the removal leaves the person listed.
            # A ban made in Telegram has taken them out already: nothing to remove.
            if not categorising:
                await mark_refusing(session, channel_id, user_id, *who)
            await persist_ban(
                session,
                telegram_user_id=user_id,
                channel_id=channel_id,
                reason="admin_ban",
                category=category,
                severity=severity,
                **await _stored_evidence(session, user_id, channel_id),
            )
        removed = False
        try:
            # A ban that already exists has its "banned" row.
            if not recorded:
                await record_action(
                    Action.BANNED, channel_id=channel_id, subject_id=user_id,
                    subject_name=person_name(*who), **_admin_actor(query.from_user),
                    reason=f"Category: {category.value.replace('_', ' ')} ({severity.value}).",
                )
            await publish_ban(
                context.application, channel_id, user_id,
                # Another admin than the one who banned may give the reason.
                _by(
                    "📝 Ban reason from {admin}" if reason_only else "🚫 Banned by {admin}",
                    query.from_user,
                ),
                f"Category: {category.value.replace('_', ' ')} ({severity.value}).",
                name=who[0], username=who[1], actor_id=query.from_user.id,
            )
            if reason_only:
                # Telegram's own state is the admins': a removal must not become a ban.
                await _confirm_to_admin(
                    query,
                    f"Reason saved for user {user_id}: "
                    f"{category.value.replace('_', ' ')} ({severity.value}).",
                )
                return
            removed = await _remove_banned(query, context.application, channel_id, user_id)
        finally:
            # Refused, or a step failed while the bot runs on: the marker must not stay.
            if not removed and not categorising:
                await _list_not_removed(channel_id, user_id, who, recorded)
        await notify_user_result(context.application, user_id, approved=False)
        if removed:
            cat_label = category.value.replace("_", " ").title()
            await _confirm_to_admin(
                query,
                f"User {user_id} permanently banned.\n"
                f"Violation: {cat_label} ({severity.value}).",
            )
        async with SessionLocal() as session:
            await notify_linked_accounts(context.application, session, channel_id, user_id)
    elif data.startswith("ban_cat_"):
        step = parse_category_step(data)
        if step is None:
            if query.message:
                await query.message.reply_text("Ban flow expired — tap Ban again.")
            return
        category, channel_id, user_id = step
        if not await _require_ops_admin(query, channel_id):
            if query.message:
                await query.message.reply_text(NOT_ADMIN_TEXT)
            return
        if await _refuse_unknown(query, channel_id, user_id):
            return
        if reason_only and not await _is_uncategorised_ban(user_id, channel_id):
            await _confirm_to_admin(query, NO_REASON_NEEDED_TEXT)
            return
        if query.message:
            await query.message.reply_text(
                f"User {user_id} — how serious was it?"
                if reason_only
                else f"Ban user {user_id} — choose severity:",
                reply_markup=severity_keyboard(
                    category, channel_id, user_id, reason_only=reason_only
                ),
            )
    elif data.startswith("ban_cancel_"):
        try:
            channel_id = int(data.removeprefix("ban_cancel_"))
        except ValueError:
            return
        if not await _require_ops_admin(query, channel_id):
            if query.message:
                await query.message.reply_text(NOT_ADMIN_TEXT)
            return
        if query.message:
            await query.message.reply_text("Ban cancelled.")
    elif is_ban_start(data):
        channel_id, user_id = _parse_channel_user_callback(data.removeprefix("ban_"))
        if not await _require_ops_admin(query, channel_id):
            if query.message:
                await query.message.reply_text("Only administrators can use this action.")
            return
        if await _refuse_unknown(query, channel_id, user_id):
            return
        if not await _is_uncategorised_ban(user_id, channel_id) and await _refuse_second_ban(
            query, context.application, channel_id, user_id
        ):
            return
        identity_hint = ""
        own_profiles = select(Profile).where(
            Profile.telegram_user_id == user_id, of_this_chat(Profile.channel_id, channel_id)
        )
        async with SessionLocal() as session:
            profile = await session.scalar(own_profiles)
            if profile:
                label = profile.username_snapshot or profile.display_name_snapshot
                if label:
                    identity_hint = f" ({label})"
                device_count = len((await session.scalars(own_profiles)).all())
                identity_hint += f" — {device_count} stored device fingerprint(s)"
        if query.message:
            await query.message.reply_text(
                f"Ban user {user_id}{identity_hint} — choose category:",
                reply_markup=category_keyboard(channel_id, user_id),
            )
    elif data.startswith("sec_"):
        # A tap no step takes; "start again" would throw away a newer question still open.
        if not await is_old_question(query, context) and query.message:
            await query.message.reply_text(
                "This setup session expired. Send /security to start again."
            )


async def _retry_evidence(session, user_id: int, channel_id: int) -> dict:
    evidence = await session.scalar(select(WaitingPerson.retry_evidence).where(
        WaitingPerson.telegram_user_id == user_id,
        WaitingPerson.channel_id == channel_id,
        WaitingPerson.kind == NOT_REMOVED,
    ))
    if not isinstance(evidence, dict) or not evidence:
        return {}
    return {**evidence, "category": BanCategory(evidence["category"]),
            "severity": BanSeverity(evidence["severity"])}


async def _stored_evidence(session, user_id: int, channel_id: int) -> dict[str, str | None]:
    """What this chat's own records hold about an account, as arguments for a ban."""
    profile = await session.scalar(
        select(Profile).where(
            Profile.telegram_user_id == user_id, of_this_chat(Profile.channel_id, channel_id)
        )
    )
    fingerprint_hash = profile.fingerprint_hash if profile else None
    ip_hash = profile.ip_hash if profile else None
    device_profile_hash = profile.device_profile_hash if profile else None
    if not fingerprint_hash:
        # PENDING/FLAG verify writes IPSession before Profile upsert.
        session_row = await session.scalar(
            select(IPSession)
            .where(
                IPSession.telegram_user_id == user_id,
                of_this_chat(IPSession.channel_id, channel_id),
            )
            .order_by(IPSession.timestamp.desc())
            .limit(1)
        )
        if session_row:
            fingerprint_hash = session_row.fingerprint_hash
            ip_hash = ip_hash or session_row.ip_hash
            device_profile_hash = device_profile_hash or session_row.device_profile_hash
    return {
        "fingerprint_hash": fingerprint_hash,
        "device_token_hash": profile.device_token_hash if profile else None,
        "ip_hash": ip_hash,
        "device_profile_hash": device_profile_hash,
        "username_snapshot": profile.username_snapshot if profile else None,
        "display_name_snapshot": profile.display_name_snapshot if profile else None,
    }


def _banned_forever(member) -> bool:
    """True for a ban with no end date (ChatMemberBanned.until_date 0)."""
    if member.status != ChatMemberStatus.BANNED:
        return False
    until = getattr(member, "until_date", None)
    return until is None or until.timestamp() == 0


def _request_is_gone(exc: TelegramError) -> bool:
    """True when approving failed because there is no join request any more."""
    text = str(exc).lower()
    return isinstance(exc, BadRequest) and any(error in text for error in NO_JOIN_REQUEST_ERRORS)


def _left_or_removed(old, new) -> bool:
    """True when this change took the person out of the chat or ended their wait."""
    if new.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
        return True
    if new.status != ChatMemberStatus.RESTRICTED or new.is_member:
        return False
    # Restricting a requester who is not in the chat is not a departure.
    if old.status == ChatMemberStatus.RESTRICTED:
        return bool(old.is_member)
    return old.status != ChatMemberStatus.LEFT


def _is_in(member) -> bool:
    """True when this state is of someone who is in the chat."""
    if member.status == ChatMemberStatus.RESTRICTED:
        return bool(member.is_member)
    return member.status in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
    )


async def _mark_member_left(channel_id: int, user_id: int) -> None:
    """Someone who left is no longer a member, or waiting, in this chat."""
    await remove_waiting(channel_id, user_id)
    async with SessionLocal() as session:
        profiles = (
            await session.scalars(
                select(Profile).where(
                    Profile.telegram_user_id == user_id,
                    Profile.status.in_((STATUS_HELD, *MEMBER_STATUSES)),
                    of_this_chat(Profile.channel_id, channel_id),
                )
            )
        ).all()
        for profile in profiles:
            profile.status = STATUS_LEFT
        if profiles:
            await session.commit()


async def on_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Learn bans, unbans, joins and departures made outside the bot."""
    change = update.chat_member
    if not change:
        return
    # A temporary ban is Telegram's to lift, so only a permanent one is a ban record.
    newly_banned = _banned_forever(change.new_chat_member) and not _banned_forever(
        change.old_chat_member
    )
    # A member leaving voluntarily is their own actor. A removal is a ban only when a human
    # admin made it, confirmed by their role here: another bot's kick is no one banning them.
    # An anonymous admin is reported as Telegram's stand-in bot account and is a human.
    if (
        change.new_chat_member.status == ChatMemberStatus.LEFT
        and _is_in(change.old_chat_member)
        and change.from_user.id not in (change.new_chat_member.user.id, context.bot.id)
        and (not change.from_user.is_bot or change.from_user.id == ChatID.ANONYMOUS_ADMIN)
    ):
        try:
            actor = await context.bot.get_chat_member(change.chat.id, change.from_user.id)
            newly_banned = actor.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
        except TelegramError:
            logger.warning("Could not confirm removal actor for chat %s", change.chat.id)
    unbanned = (
        change.old_chat_member.status == ChatMemberStatus.BANNED
        and change.new_chat_member.status != ChatMemberStatus.BANNED
    )
    gone = _left_or_removed(change.old_chat_member, change.new_chat_member)
    joined = _is_in(change.new_chat_member) and not _is_in(change.old_chat_member)
    # The bot records its own bans where it makes them.
    if not (newly_banned or unbanned or gone or joined) or change.from_user.id == context.bot.id:
        return
    user_id = change.new_chat_member.user.id
    async with account_lock(user_id):
        await _member_changed(context, change, newly_banned, unbanned, gone, joined)


async def _member_changed(context, change, newly_banned, unbanned, gone, joined):
    channel_id = change.chat.id
    user_id = change.new_chat_member.user.id
    async with SessionLocal() as session:
        if channel_id != get_settings().channel_id and channel_id not in (
            await get_registered_channel_ids(session)
        ):
            return
        # The steps below open their own sessions and call Telegram.
        await session.commit()
        if gone and not newly_banned:
            await _mark_member_left(channel_id, user_id)
        if newly_banned:
            await persist_ban(
                session,
                telegram_user_id=user_id,
                channel_id=channel_id,
                reason=TELEGRAM_BAN_REASON,
                category=BanCategory.OTHER,
                # No one chose a category, so it stays here: not shared, not on chain.
                share=False,
                **await _stored_evidence(session, user_id, channel_id),
            )
            banned = change.new_chat_member.user
            await record_action(
                Action.BANNED, channel_id=channel_id, subject_id=user_id,
                subject_name=person_name(_full_name(banned), banned.username),
                **_admin_actor(change.from_user),
                reason="An admin banned or removed them in Telegram. No category chosen.",
            )
            # No connection is held while Telegram is called.
            # A ban from a card whose removal failed already has its category.
            try:
                await session.commit()
                unexplained = await _is_uncategorised_ban(user_id, channel_id)
            except SQLAlchemyError:
                logger.exception("Could not read the ban of user %s", user_id)
                unexplained = True
            asked = unexplained and await _ask_ban_reason(
                context.application, change.from_user, channel_id, banned
            )
            await publish_ban(
                context.application, channel_id, user_id,
                _by("🚫 Banned by {admin} in Telegram", change.from_user),
                "An admin banned or removed them in Telegram."
                + (" No category chosen." if unexplained else ""),
                name=_full_name(banned), username=banned.username,
                buttons=category_keyboard(channel_id, user_id, reason_only=True)
                if unexplained and not asked
                else None,
            )
            await notify_linked_accounts(context.application, session, channel_id, user_id)
            return
        ban_ids = (
            await session.scalars(
                select(Ban.id).where(
                    Ban.telegram_user_id == user_id,
                    # In the primary chat this includes bans from before chats were stored.
                    of_this_chat(Ban.channel_id, channel_id),
                    # The operator's ban is not a chat admin's to lift.
                    Ban.channel_id.is_distinct_from(0),
                    Ban.status == BAN_STATUS_ACTIVE,
                )
            )
        ).all()
        if unbanned:
            chain = ChainClient()
            for ban_id in ban_ids:
                await local_unban(session, chain, ban_id=ban_id, by_chat_admin=True)
            lifted: list[tuple[int, int]] = []
            failed: dict[int, list[int]] = {}
            known_ids: list[int] = []
            if ban_ids:
                failed = await lift_known_ban_refusals(
                    session, chain, context.bot, user_id, [channel_id], lifted, known_ids
                )
            derived = await lift_derived_refusals(
                session, chain, context.bot, [*ban_ids, *known_ids], lifted
            )
            for chat_id, user_ids in derived.items():
                failed.setdefault(chat_id, []).extend(user_ids)
            if ban_ids:
                # Imported here: appeals imports this module.
                from singulr.bot.appeals import still_banned_note

                own = list(await session.scalars(select(Ban).where(Ban.id.in_(ban_ids))))
                still = await still_banned_note(session, user_id, channel_id, own)
                await session.commit()
                unbanned_user = change.new_chat_member.user
                await record_action(
                    Action.UNBANNED, channel_id=channel_id, subject_id=user_id,
                    subject_name=person_name(_full_name(unbanned_user), unbanned_user.username),
                    **_admin_actor(change.from_user),
                )
                await log_decision(
                    context.application, channel_id, user_id, "✅ Unbanned by {admin} in Telegram",
                    still, admin=change.from_user, user=change.new_chat_member.user,
                )
            await log_lifted_refusals(context.application, lifted)
            await alert_failed_unbans(context.application, failed)
    # Let in through Telegram itself: a member, unless this community still bans them.
    if joined and not await _has_active_ban(user_id, channel_id):
        # An admin's answer to a waiting person, given in Telegram.
        answered = change.from_user.id != user_id and await _awaits_decision(channel_id, user_id)
        await _approve_held_profiles(channel_id, user_id)
        if answered:
            await log_decision(
                context.application, channel_id, user_id, "✅ Let in by {admin} in Telegram",
                "They were waiting for a decision.",
                admin=change.from_user, user=change.new_chat_member.user,
            )


async def run_watcher_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Periodic job comparing member stylometry to banned profiles."""
    try:
        groups = await _linked_groups(await _watched_chats(), context)
    except Exception:  # noqa: BLE001 — the sweep still runs without the links
        logger.exception("Could not resolve linked discussion groups for the watcher")
        groups = {}
    async with SessionLocal() as session:
        matches = await find_watcher_matches(session, linked_groups=groups)
    for match in matches:
        channel_id = match.get("channel_id") or get_settings().channel_id
        if not channel_id:
            # A record with no chat, and no primary chat configured: nobody's to see.
            continue
        reason = _WATCHER_REASONS.get(match["reason"], match["reason"])
        banned_labels = [
            f"@{match['banned_username']}" if match.get("banned_username") else None,
            match.get("banned_display_name"),
        ]
        known_labels = [label for label in banned_labels if label]
        if known_labels:
            reason = f"{reason}; resembles banned identity {' / '.join(known_labels)}"
        await log_to_ops_channel(
            context.application,
            "WATCHER_MATCH",
            channel_id=channel_id,
            user_id=match["user_id"],
            reason=reason,
            match_score=match["score"],
            ban_fingerprint=match["ban_fingerprint"],
            include_details_button=True,
            count_once=(match["user_id"], match.get("alert_key")),
            on_done=partial(_mark_alerted, match),
        )


async def _mark_alerted(match: dict, sent_to: int | None) -> None:
    """Remember a watcher match only once an admin has really received it."""
    if sent_to and match.get("alert_key") is not None:
        async with SessionLocal() as session:
            await mark_watcher_alerted(
                session, match["user_id"], match["alert_key"], match.get("channel_id")
            )


async def run_chain_reconcile_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Periodic sweep pushing shared bans that never landed on-chain."""
    _ = context
    async with SessionLocal() as session:
        await reconcile_chain_writes(session)


class _BotApplication(Application):
    """Sends what is still queued for the admins before stopping."""

    async def stop(self) -> None:
        await _flush_stale_requests(self)
        await super().stop()
        # The bot can still send until it is shut down.
        await sender.close()


async def _deliver_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await on_join_request(update, context)
    await context.application.update_queue.finish(update.update_id)


def build_bot_application() -> Application:
    """Create configured python-telegram-bot Application."""
    # Imported here: the appeals module uses this one's admin checks.
    from singulr.bot.appeals import appeal_command, on_appeal_callback

    settings = get_settings()
    if not settings.bot_token:
        raise RuntimeError("BOT_TOKEN is required")

    base_url = settings.telegram_api_base_url
    # A call that names a group Telegram has upgraded is repeated with its new id.
    # The pool sizes are those the builder would have used.
    bot = MigrationBot(
        settings.bot_token,
        request=HTTPXRequest(connection_pool_size=256),
        get_updates_request=HTTPXRequest(connection_pool_size=1),
        **({"base_url": base_url} if base_url else {}),
    )
    app = (
        Application.builder()
        .update_queue(JoinQueue(bot))
        .bot(bot)
        .application_class(_BotApplication)
        .concurrent_updates(PerChatUpdateProcessor())
        .build()
    )
    bot.follow_for(app)
    app.add_handler(build_group_gate(), group=-1)
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, on_chat_migrate))
    app.add_handler(build_security_wizard_handler())
    app.add_handler(CommandHandler("cancel", security_cancel))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("readme", readme_command))
    app.add_handler(CommandHandler("dashboard", dashboard_command))
    app.add_handler(CommandHandler("reset", reset_command))
    # Private only: the reply holds the sender's own link, which a group would show to all.
    app.add_handler(CommandHandler("start", start_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("verify", start_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("reverify", reverify_command))
    app.add_handler(CommandHandler("held", held_command))
    app.add_handler(CommandHandler("appeal", appeal_command))
    app.add_handler(CallbackQueryHandler(on_appeal_callback, pattern=r"^apl_"))
    app.add_handler(CommandHandler("setup", setup_command))
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(ChatMemberHandler(on_chat_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(ChatJoinRequestHandler(_deliver_join))
    app.add_handler(CallbackQueryHandler(on_chat_setup_callback, pattern=r"^chatsetup_"))
    app.add_handler(CallbackQueryHandler(on_chat_attach_callback, pattern=r"^chatattach_"))
    app.add_handler(CallbackQueryHandler(on_setup_remove_callback, pattern=r"^setup_rm_"))
    app.add_handler(CallbackQueryHandler(on_setup_link_callback, pattern=r"^setup_link_"))
    app.add_handler(CallbackQueryHandler(on_setup_policy_callback, pattern=r"^setup_(pv|ed|wizard)_"))
    app.add_handler(CallbackQueryHandler(on_verify_channel_callback, pattern=r"^verifych_"))
    app.add_handler(CallbackQueryHandler(on_reset_callback, pattern=r"^reset_"))
    app.add_handler(CallbackQueryHandler(on_readme_callback, pattern=r"^readme_"))
    app.add_handler(CallbackQueryHandler(on_dashboard_callback, pattern=r"^dash_"))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(
        MessageHandler(
            (filters.ChatType.CHANNEL | filters.ChatType.GROUPS)
            & (filters.TEXT | filters.CAPTION)
            & ~filters.COMMAND,
            on_setup_mention,
        ),
        group=0,
    )
    app.add_handler(
        MessageHandler(
            (filters.ChatType.CHANNEL | filters.ChatType.GROUPS)
            & filters.TEXT
            & ~filters.COMMAND
            # An edit is the same message again.
            & (filters.UpdateType.MESSAGE | filters.UpdateType.CHANNEL_POST),
            on_channel_message,
        ),
        group=1,
    )

    if app.job_queue:
        app.job_queue.run_repeating(
            run_watcher_job,
            interval=settings.watcher_interval_minutes * 60,
            first=60,
        )
        app.job_queue.run_repeating(
            run_chain_reconcile_job,
            interval=settings.watcher_interval_minutes * 60,
            first=120,
        )
        app.job_queue.run_repeating(
            run_waiting_reminder_job,
            interval=WAITING_REMINDER_MINUTES * 60,
            first=WAITING_STARTUP_DELAY_SECONDS,
        )
        app.job_queue.run_repeating(
            run_close_old_requests_job,
            interval=RETENTION_INTERVAL_SECONDS,
            first=_CLOSE_STARTUP_DELAY_SECONDS,
        )
    else:
        logger.error(
            "JobQueue unavailable — watcher will NOT run. "
            'Install with: pip install "python-telegram-bot[job-queue]"'
        )

    return app


async def _bot_is_gone(app: Application, channel_id: int) -> bool:
    """True only when Telegram says the bot is no longer in the chat."""
    try:
        member = await app.bot.get_chat_member(channel_id, app.bot.id)
    except Forbidden:
        return True
    except Exception as exc:  # noqa: BLE001 — a passing error must not drop a decision
        logger.info("Could not check my membership of %s: %s", channel_id, exc)
        return False
    return member.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED)


def _why(reason: str) -> str:
    """A check's reason as a sentence; a social category keeps no code spelling."""
    words = reason.replace("_", " ").rstrip(".")
    return f"{words}." if words else ""


async def _alert_admit_failed(
    app: Application,
    channel_id: int,
    user_id: int,
    body: str,
    admin_ops_chat_id: int | None,
) -> None:
    async def _copy_to_log(sent_to: int | None) -> None:
        if sent_to != await resolve_log_chat_id(channel_id):
            await log_to_channel(app, "ADMIT_FAILED", body, channel_id=channel_id)

    await log_to_ops_channel(
        app,
        "ADMIT_FAILED",
        channel_id=channel_id,
        admin_ops_chat_id=admin_ops_chat_id,
        body=body,
        user_id=user_id,
        on_done=_copy_to_log,
    )


async def _list_linked_accounts(
    app: Application, channel_id: int, user_id: int, admin_ops_chat_id: int | None
) -> None:
    async with SessionLocal() as session:
        await notify_linked_accounts(
            app, session, channel_id, user_id, admin_ops_chat_id=admin_ops_chat_id
        )


async def keep_for_admins(
    app: Application | None,
    channel_id: int,
    user_id: int,
    decision: str,
    name: str | None,
    username: str | None,
    *, evidence: dict | None = None,
    write_row: bool = True,
) -> str:
    """After a decision that failed part way: what took effect, with any open request listed.

    Nothing is changed in Telegram. Someone Telegram does not show as dealt with waits for
    an admin. ``write_row=False`` says this hold already has its row in the action log.
    """
    status = await _member_status(app, channel_id, user_id) if app else None
    held_row = partial(
        record_action, Action.HELD, channel_id=channel_id, subject_id=user_id,
        subject_name=person_name(name, username),
        reason="The decision could not be carried out.",
    )
    if decision == "block":
        if status != ChatMemberStatus.BANNED:
            await record_waiting(channel_id, user_id, NOT_REMOVED, name or "", username, evidence=evidence)
            if write_row:
                await held_row()
        return "block"
    if decision != "pending" and status in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
    ):
        return "approve"
    await record_waiting(channel_id, user_id, UNDECIDED, name or "", username)
    if write_row:
        await held_row()
    return "pending"


async def apply_verification_decision(
    app: Application,
    *,
    decision: str,
    telegram_user_id: int,
    channel_id: int,
    reason: str = "",
    risk_factors: list[str] | None = None,
    fingerprint_hash: str | None = None,
    admin_ops_chat_id: int | None = None,
    matched_ban_id: int | None = None,
    display_name: str | None = None,
    username: str | None = None,
) -> str:
    """Execute bot action after verification API returns; return the decision that took effect."""
    if await _bot_is_gone(app, channel_id):
        # Nothing can be done in that chat: tell the joiner and nobody else.
        try:
            await app.bot.send_message(chat_id=telegram_user_id, text=CHAT_UNAVAILABLE_DM)
        except TelegramError as exc:
            logger.warning("Could not notify user %s: %s", telegram_user_id, exc)
        return "unavailable"
    if matched_ban_id is not None:
        # Another community's ban number means nothing here.
        async with SessionLocal() as session:
            if not await is_own_ban(session, matched_ban_id, channel_id):
                matched_ban_id = None
    ban_history = await _ban_history_for_fingerprint(fingerprint_hash, channel_id)
    # The request's own names come first: stored ones may be from before a rename, and a
    # released @username may be someone else's by now.
    if not (display_name or username):
        display_name, username = await _card_identity(telegram_user_id, channel_id)
    # The bot is the actor; called where each outcome has taken effect.
    log_outcome = partial(
        record_action, channel_id=channel_id, subject_id=telegram_user_id,
        subject_name=person_name(display_name, username), reason=_why(reason),
    )
    if decision in ("approve", "flag"):
        gone = False
        try:
            await _admit_and_tell(app, channel_id, telegram_user_id, link_in_dm=True)
        except TelegramError as exc:
            # Withdrawn, declined or expired: no rights to fix and nothing left to decide.
            gone = _request_is_gone(exc)
            if not gone:
                logger.exception(
                    "Could not admit user %s to %s", telegram_user_id, channel_id
                )
                failure_body = (
                    f"User {telegram_user_id} passed the check, but I could not let them in: "
                    f"{exc}\n"
                    f"In the chat's Administrators settings, turn on {INVITE_RIGHT} for me. "
                    "Then tap Approve (retry) under the alert. Or approve "
                    "their join request by hand."
                )
                await record_waiting(channel_id, telegram_user_id, UNDECIDED, "", None)
                await _alert_admit_failed(
                    app, channel_id, telegram_user_id, failure_body, admin_ops_chat_id
                )
                await log_outcome(Action.HELD)
                return "pending"
        if not gone:
            await log_outcome(Action.FLAGGED if decision == "flag" else Action.ADMITTED)
        await remove_waiting(channel_id, telegram_user_id)
        # A check held earlier (another device type) must not stay listed, or a Deny on it
        # would ban a member. Not marked approved: nobody approved what it recorded.
        try:
            await _mark_no_longer_waiting(channel_id, telegram_user_id)
        except SQLAlchemyError:
            logger.exception("Could not close the held check of user %s", telegram_user_id)
        if gone:
            return "request_gone"
        detail = _why(reason) if decision == "flag" else "Passed the check."
        if risk_factors and "chain_unavailable" in risk_factors:
            detail += (
                " The on-chain registry was unreachable, so the network ban check was skipped."
            )
        line = decision_line(
            "⚠️ Let in with a note" if decision == "flag" else "✅ VERIFIED and let in",
            telegram_user_id,
            display_name,
            username,
            detail,
        )
        if decision == "approve":
            await log_to_channel(app, "DECISION", line, channel_id=channel_id)
        if decision == "flag":
            await log_to_ops_channel(
                app,
                "ELEVATED_RISK",
                channel_id=channel_id,
                admin_ops_chat_id=admin_ops_chat_id,
                user_id=telegram_user_id,
                reason=reason,
                risk_factors=risk_factors,
                include_details_button=True,
                ban_history=ban_history,
                display_name=display_name,
                username=username,
                log_line=line,
            )
    elif decision == "pending":
        await remove_waiting(channel_id, telegram_user_id)
        await log_to_ops_channel(
            app,
            "PENDING_REVIEW",
            channel_id=channel_id,
            admin_ops_chat_id=admin_ops_chat_id,
            user_id=telegram_user_id,
            reason=reason,
            risk_factors=risk_factors,
            matched_ban_id=matched_ban_id,
            ban_history=ban_history,
            include_details_button=True,
            display_name=display_name,
            username=username,
            log_line=decision_line(
                "⏳ Held for review", telegram_user_id, display_name, username, _why(reason)
            ),
        )
        await notify_user_result(app, telegram_user_id, approved=False, held=True)
        await log_outcome(Action.HELD)
    else:
        # DM first: Telegram lets a bot message a join requester only until the
        # request is processed. Sending is best-effort and never stops the ban.
        await notify_user_result(app, telegram_user_id, approved=False)
        try:
            refused = await _removal_refusal(app, channel_id, telegram_user_id)
            if refused:
                await record_waiting(channel_id, telegram_user_id, NOT_REMOVED, "", None)
                await send_to_admins(
                    app,
                    channel_id,
                    f"User {telegram_user_id}. {refused}",
                    admin_ops_chat_id=admin_ops_chat_id,
                    droppable=False,
                )
            else:
                await remove_waiting(channel_id, telegram_user_id)
        finally:
            # The ban is already stored and nothing retries this: tell the admins even
            # when a step above failed.
            event_type = "BAN_EVASION" if "evasion" in reason.lower() else "BLOCKED"
            await log_to_ops_channel(
                app,
                event_type,
                channel_id=channel_id,
                admin_ops_chat_id=admin_ops_chat_id,
                user_id=telegram_user_id,
                reason=reason,
                risk_factors=risk_factors,
                fingerprint_hash=fingerprint_hash,
                ban_history=ban_history,
                include_details_button=True,
                display_name=display_name,
                username=username,
                log_line=decision_line(
                    "🛑 Refused", telegram_user_id, display_name, username, _why(reason)
                ),
            )
        if refused:
            # Still in the chat and listed for the admins: nothing was denied yet.
            await log_outcome(Action.HELD, reason=f"Could not be removed: {_why(reason)}")
        else:
            await log_outcome(Action.DENIED)
        await _list_linked_accounts(app, channel_id, telegram_user_id, admin_ops_chat_id)
    return decision
