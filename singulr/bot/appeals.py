"""/appeal: a banned person asks the admins of that chat to look again."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from singulr import db
from singulr.services.moderation import account_lock
from singulr.bot.callbacks import answer_callback
from singulr.bot.chat_setup import get_registered_channel_ids
from singulr.bot.handlers import (
    NOT_ADMIN_TEXT,
    _admin_actor,
    _full_name,
    _person,
    _require_ops_admin,
    log_decision,
    log_identity,
    log_lifted_refusals,
    no_record_text,
)
from singulr.config import get_settings
from singulr.domain.ban_taxonomy import EXISTING_BAN_REASON
from singulr.models import AppealRecord, Ban, ChatRole
from singulr.services.action_log import Action, person_name, record_action
from singulr.services.bans import lift_derived_refusals
from singulr.services.blockchain import ChainClient
from singulr.services.matching import (
    active_account_ban,
    ban_beyond_this_chat,
    record_clearance,
)
from singulr.services.reinstatement import (
    APPEAL_STATUS_APPROVED,
    APPEAL_STATUS_DENIED,
    APPEAL_STATUS_PENDING,
    BAN_STATUS_ACTIVE,
    create_appeal,
    current_ban_since,
    local_unban,
    pending_appeals,
    predates,
)
from singulr.services.telegram_actions import (
    alert_failed_unbans,
    build_alert_card,
    decision_line,
    get_channel_title,
    log_to_ops_channel,
    resolve_admin_ops_chat_id,
    send_to_chat,
)
from singulr.services.waiting import APPEAL, Waiting, forget_appeal, record_waiting, utc
from singulr.services.watcher import fallback_hashes

logger = logging.getLogger(__name__)

APPEAL_COOLDOWN_DAYS = 7
NO_BAN_TEXT = "I have no ban on record for you."
ALREADY_DECIDED_TEXT = "Already done: this request was already decided."
KEPT_TEXT = "The admins looked again and the ban stays."
OUT_OF_DATE_TEXT = "This request is out of date."
ALREADY_LIFTED_TEXT = "This ban was already lifted."
REFUSED_TEXT = "The admins already answered your request: the ban stays."
_APPEAL_REASON = "Sent with /appeal"
_DEPARTED_WHY = (
    "This ban was set by a community that no longer uses this bot, so no chat admin can "
    "lift it. The person who runs this bot can."
)


def _card_body(who: str, user_id: int, title: str, ban: Ban) -> str:
    return (
        f"{who}, user ID {user_id}, asks you to lift their ban in {title}.\n"
        f"Category: {ban.category.replace('_', ' ')}\n"
        f"Banned on: {ban.banned_at:%Y-%m-%d}"
    )


async def waiting_appeal_card(
    person: Waiting, title: str
) -> tuple[str, InlineKeyboardMarkup | None]:
    """The card of an undecided appeal, for /held."""
    async with db.SessionLocal() as session:
        appeal = await session.get(AppealRecord, person.appeal_id)
        ban = await session.get(Ban, appeal.ban_id)
    return build_alert_card(
        "APPEAL",
        channel_id=person.channel_id,
        user_id=person.user_id,
        appeal_id=appeal.id,
        body=_card_body(person.name or "(no name)", person.user_id, title, ban),
    )


def _date(when: datetime) -> str:
    return f"{when.day} {when:%B %Y}"


async def _asked_until(
    session: AsyncSession, bans: list[Ban]
) -> tuple[datetime, bool] | None:
    """When the person may ask again about these bans, and whether the last request was
    refused; None when they may ask now."""
    latest = await session.scalar(
        select(AppealRecord)
        .where(
            AppealRecord.ban_id.in_([ban.id for ban in bans]),
            # A lifted ban that is in force again is a new ban.
            AppealRecord.status != APPEAL_STATUS_APPROVED,
        )
        .order_by(AppealRecord.id.desc())
        .limit(1)
    )
    # A ban holds one row per device: the oldest is when it began.
    if latest is None or predates(latest, min(utc(ban.banned_at) for ban in bans)):
        return None
    # SQLite returns naive UTC timestamps.
    asked = latest.created_at.replace(tzinfo=latest.created_at.tzinfo or UTC)
    until = asked + timedelta(days=APPEAL_COOLDOWN_DAYS)
    if until <= datetime.now(UTC):
        return None
    return until, latest.status == APPEAL_STATUS_DENIED


def _wait_text(asked: tuple[datetime, bool], pending: str) -> str:
    until, refused = asked
    return f"{REFUSED_TEXT if refused else pending} You can ask again after {_date(until)}."


async def _active_bans(session: AsyncSession, user_id: int, *where) -> list[Ban]:
    rows = await session.scalars(
        select(Ban)
        .where(Ban.telegram_user_id == user_id, Ban.status == BAN_STATUS_ACTIVE, *where)
        .order_by(Ban.id)
    )
    return list(rows.all())


async def _banning_chats(session: AsyncSession, user_id: int) -> list[int]:
    """The chats whose bans keep this account out of a protected chat."""
    protected = await get_registered_channel_ids(session)
    primary = get_settings().channel_id
    if primary and primary not in protected:
        protected.append(primary)
    trusted = [c for c in get_settings().trusted_channel_id_list if c in protected]
    owners: list[int] = []
    for channel_id in protected:
        ban = await active_account_ban(session, user_id, channel_id)
        # A departed trusted chat's ban still holds, but it has no admin to ask; another
        # chat's ban can be behind it.
        if ban and ban.channel_id and ban.channel_id not in protected:
            here = Ban.channel_id.in_([channel_id, *trusted])
            ban = next(iter(await _active_bans(session, user_id, here)), None)
        if ban and ban.channel_id and ban.channel_id not in owners:
            owners.append(ban.channel_id)
    return owners


async def _departed_bans(session: AsyncSession, user_id: int) -> list[Ban]:
    """Bans of chats no longer protected that still hold: no chat admin can lift them."""
    protected = await get_registered_channel_ids(session)
    protected.append(get_settings().channel_id)
    return await _active_bans(
        session,
        user_id,
        # A trusted chat's ban holds elsewhere also when it is not shared.
        or_(Ban.shared.is_(True), Ban.channel_id.in_(get_settings().trusted_channel_id_list)),
        Ban.channel_id.not_in([chat_id for chat_id in protected if chat_id]),
    )


async def _tell_operator(app, appeal: AppealRecord) -> None:
    """No card goes out for these, so without this nobody learns that one is waiting."""
    logger.warning(
        "Appeal %s is waiting for the operator: list it with GET /api/admin/appeals",
        appeal.id,
    )
    primary = get_settings().channel_id
    alerts = await resolve_admin_ops_chat_id(primary) if primary else None
    if alerts:
        send_to_chat(
            app,
            alerts,
            f"Appeal {appeal.id} is waiting for the person who runs this bot. They can read "
            "it with GET /api/admin/appeals and lift the ban with POST /api/admin/unban, "
            f"ban_id {appeal.ban_id} (see docs/DEPLOY.md).",
        )


async def _appeal_to_operator(
    session: AsyncSession,
    app,
    message,
    user_id: int,
    bans: list[Ban],
    why: str = "This ban was set by the person who runs this bot, so chat admins cannot lift it.",
) -> None:
    """For a ban no chat admin can lift: saved for the operator's appeals list, no card."""
    asked = await _asked_until(session, bans)
    # No connection is held while Telegram is called, here and in the handlers below.
    await session.commit()
    if asked:
        await message.reply_text(_wait_text(asked, "The operator already has your request."))
        return
    appeal = await create_appeal(
        session, telegram_user_id=user_id, reason=_APPEAL_REASON, ban_id=bans[0].id
    )
    await _tell_operator(app, appeal)
    again = datetime.now(UTC) + timedelta(days=APPEAL_COOLDOWN_DAYS)
    await message.reply_text(
        f"{why} I saved your request for them. You can ask again after {_date(again)}."
    )


async def appeal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """One card per banning chat to its admins, at most once per cooldown."""
    user, chat, message = update.effective_user, update.effective_chat, update.message
    if not user or not chat or not message or chat.type != ChatType.PRIVATE:
        return
    app = context.application
    async with db.SessionLocal() as session:
        operator = await _active_bans(
            session, user.id, or_(Ban.channel_id.is_(None), Ban.channel_id == 0)
        )
        if operator:
            await _appeal_to_operator(session, app, message, user.id, operator)
            return
        owners = await _banning_chats(session, user.id)
        await session.commit()
        if not owners:
            departed = await _departed_bans(session, user.id)
            if departed:
                await _appeal_to_operator(
                    session, app, message, user.id, departed, _DEPARTED_WHY
                )
                return
            await session.commit()
            await message.reply_text(NO_BAN_TEXT)
            return
        for channel_id in owners:
            bans = await _active_bans(session, user.id, Ban.channel_id == channel_id)
            asked = await _asked_until(session, bans)
            await session.commit()
            if asked:
                await message.reply_text(
                    _wait_text(asked, "The admins already have your request.")
                )
                continue
            row = await session.get(ChatRole, channel_id)
            await session.commit()
            title = (row.title if row else "") or await get_channel_title(app, channel_id)
            appeal = await create_appeal(
                session, telegram_user_id=user.id, reason=_APPEAL_REASON, ban_id=bans[0].id
            )
            # Stored before the card: the card waits in memory and can be lost.
            await record_waiting(channel_id, user.id, APPEAL, _full_name(user), user.username)
            name = person_name(_full_name(user), user.username)
            await record_action(
                Action.APPEAL_FILED, channel_id=channel_id, subject_id=user.id,
                subject_name=name, actor_kind="member", actor_id=user.id, actor_name=name,
                reason=appeal.reason,
            )
            await log_to_ops_channel(
                app,
                "APPEAL",
                channel_id=channel_id,
                user_id=user.id,
                appeal_id=appeal.id,
                body=_card_body(_person(user), user.id, title, bans[0]),
                log_line=decision_line(
                    "✋ Appeal opened",
                    user.id,
                    _full_name(user),
                    user.username,
                    "They ask for their ban to be lifted.",
                ),
            )
            await message.reply_text(
                f"Your request was sent to the admins of {title}. You will hear from me "
                "when they decide."
            )


async def _tell(app, user_id: int, text: str) -> None:
    try:
        await app.bot.send_message(chat_id=user_id, text=text)
    except TelegramError as exc:
        logger.warning("Could not notify user %s: %s", user_id, exc)


async def _close_card(query, verdict: str) -> None:
    """Say on the card who decided; editing the text also removes the buttons."""
    try:
        await query.edit_message_text(f"{query.message.text}\n\n{verdict}")
    except TelegramError as exc:
        logger.info("Could not edit an appeal card: %s", exc)


async def _decide_all(
    session: AsyncSession, user_id: int, channel_id: int, status: str
) -> None:
    """One decision settles every card of this person in this chat; the caller commits."""
    for appeal in await pending_appeals(session, user_id, channel_id):
        appeal.status = status
    await forget_appeal(session, channel_id, user_id)


async def _lift_refusals(
    app,
    session: AsyncSession,
    chain: ChainClient,
    user_id: int,
    lifted_in: int,
    lifted: list[tuple[int, int]],
) -> None:
    """Lift what other chats recorded only because they refused the account for a trusted ban."""
    trusted = get_settings().trusted_channel_id_list
    if lifted_in not in trusted:
        return
    bans = await _active_bans(session, user_id)
    await session.commit()
    # Chats, and 0 for the operator, with a ban of their own.
    own = {ban.channel_id or 0 for ban in bans if ban.reason != EXISTING_BAN_REASON}
    if own & {0, *trusted}:
        return
    for channel_id in {ban.channel_id for ban in bans if ban.channel_id} - own:
        try:
            await app.bot.unban_chat_member(
                chat_id=channel_id, user_id=user_id, only_if_banned=True
            )
        except TelegramError as exc:
            # The record stays: it is what sends the next /appeal to these admins.
            logger.warning("Could not unban %s in %s: %s", user_id, channel_id, exc)
            continue
        for ban in bans:
            if ban.channel_id == channel_id:
                await local_unban(session, chain, ban_id=ban.id)
        await _decide_all(session, user_id, channel_id, APPEAL_STATUS_APPROVED)
        await session.commit()
        lifted.append((channel_id, user_id))


async def _who_still_bans(session: AsyncSession, ban: Ban) -> tuple[str, str]:
    """How to name a ban this chat cannot lift, and who can lift it."""
    if not ban.channel_id:
        return "a ban by the person who runs this bot", "the person who runs this bot"
    protected = await get_registered_channel_ids(session)
    if ban.channel_id in (*protected, get_settings().channel_id):
        return "a ban by another community", "the admins of the community that made it"
    return "a ban by a community that no longer uses this bot", "the person who runs this bot"


async def still_banned_note(
    session: AsyncSession, user_id: int, channel_id: int, lifted: list[Ban]
) -> str:
    """What an unban's log line adds when a ban this chat cannot lift still refuses them."""
    other = await ban_beyond_this_chat(
        session,
        telegram_user_id=user_id,
        channel_id=channel_id,
        lifted=lifted,
        fallback=await fallback_hashes(session),
    )
    if other is None:
        return ""
    what, _ = await _who_still_bans(session, other)
    return f"This chat's record was removed, but {what} still applies."


async def on_appeal_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The Unban and Keep ban buttons: apl_ok_<chat>_<appeal> and apl_no_<chat>_<appeal>."""
    query = update.callback_query
    if not query or not query.data:
        return
    await answer_callback(query)
    try:
        _, action, chat_part, appeal_part = query.data.split("_")
        channel_id, appeal_id = int(chat_part), int(appeal_part)
    except ValueError:
        return
    if not await _require_ops_admin(query, channel_id):
        if query.message:
            await query.message.reply_text(NOT_ADMIN_TEXT)
        return
    async with db.SessionLocal() as session:
        target = await session.scalar(
            select(AppealRecord.telegram_user_id).where(AppealRecord.id == appeal_id)
        )
    async with account_lock(target or 0):
        await _decide_appeal(query, context.application, channel_id, appeal_id, action)


async def _decide_appeal(query, app, channel_id, appeal_id, action):
    async with db.SessionLocal() as session:
        appeal = await session.get(AppealRecord, appeal_id)
        ban = await session.get(Ban, appeal.ban_id) if appeal and appeal.ban_id else None
        await session.commit()
        if ban is None or ban.channel_id != channel_id:
            if query.message:
                await query.message.reply_text(await no_record_text(channel_id))
            return
        user_id = appeal.telegram_user_id
        since = await current_ban_since(session, user_id, channel_id)
        await session.commit()
        # Lifting the ban another way closes the appeal; Keep ban on its card says so below.
        lifted_elsewhere = (
            action != "ok" and since is None and appeal.status == APPEAL_STATUS_APPROVED
        )
        if appeal.status != APPEAL_STATUS_PENDING and not lifted_elsewhere:
            if query.message:
                await query.message.reply_text(ALREADY_DECIDED_TEXT)
            return
        if predates(appeal, since):
            if query.message:
                await query.message.reply_text(OUT_OF_DATE_TEXT)
            return
        row = await session.get(ChatRole, channel_id)
        await session.commit()
        title = (row.title if row else "") or await get_channel_title(app, channel_id)
        # Read before the decision, which drops the appeal's waiting row and its name.
        who = await log_identity(user_id, channel_id)
        if action != "ok":
            # Lifted elsewhere (Telegram, the API): "the ban stays" would be untrue.
            if since is None:
                await _decide_all(session, user_id, channel_id, APPEAL_STATUS_APPROVED)
                await session.commit()
                if query.message:
                    await query.message.reply_text(ALREADY_LIFTED_TEXT)
                await _close_card(query, ALREADY_LIFTED_TEXT)
                return
            await _decide_all(session, user_id, channel_id, APPEAL_STATUS_DENIED)
            await session.commit()
            await record_action(
                Action.APPEAL_REFUSED, channel_id=channel_id, subject_id=user_id,
                subject_name=person_name(*who), **_admin_actor(query.from_user),
            )
            await log_decision(
                app, channel_id, user_id, "✋ Ban kept by {admin} on appeal",
                admin=query.from_user, who=who,
            )
            await _tell(app, user_id, KEPT_TEXT)
            await _close_card(query, f"Ban kept by {_person(query.from_user)}.")
            return
        try:
            # Bot API, unbanChatMember: by default "if the user is a member of the chat they
            # will also be removed from the chat. If you don't want this, use the parameter
            # only_if_banned." That parameter: "Do nothing if the user is not banned".
            await app.bot.unban_chat_member(
                chat_id=channel_id, user_id=user_id, only_if_banned=True
            )
        except TelegramError as exc:
            logger.warning("Could not unban %s in %s: %s", user_id, channel_id, exc)
            if query.message:
                await query.message.reply_text(
                    f"Could not unban user {user_id}: {exc}. Check that I am an admin with "
                    "the Ban Users right, then tap Unban again."
                )
            return
        chain = ChainClient()
        lifted = await _active_bans(session, user_id, Ban.channel_id == channel_id)
        for row_ban in lifted:
            await local_unban(session, chain, ban_id=row_ban.id)
        # Without it the next join is refused again by the ban that refused this person.
        await record_clearance(
            session, telegram_user_id=user_id, channel_id=channel_id, lifted=lifted or [ban]
        )
        await _decide_all(session, user_id, channel_id, APPEAL_STATUS_APPROVED)
        await session.commit()
        await record_action(
            Action.UNBANNED, channel_id=channel_id, subject_id=user_id,
            subject_name=person_name(*who), **_admin_actor(query.from_user),
            reason="Appeal accepted",
        )
        refusals: list[tuple[int, int]] = []
        await _lift_refusals(app, session, chain, user_id, channel_id, refusals)
        failed = await lift_derived_refusals(
            session, chain, app.bot, [row_ban.id for row_ban in lifted or [ban]], refusals
        )
        other = await ban_beyond_this_chat(
            session,
            telegram_user_id=user_id,
            channel_id=channel_id,
            lifted=lifted or [ban],
            fallback=await fallback_hashes(session),
        )
        still = await _who_still_bans(session, other) if other else None
        await session.commit()
    await log_decision(
        app,
        channel_id,
        user_id,
        "✅ Unbanned by {admin} on appeal",
        f"This chat's record was removed, but {still[0]} still applies." if still else "",
        admin=query.from_user,
        who=who,
    )
    await log_lifted_refusals(app, refusals)
    await alert_failed_unbans(app, failed)
    admin = _person(query.from_user)
    if still is None:
        await _tell(
            app,
            user_id,
            f"The admins lifted your ban in {title}. Ask to join again to get a new link.",
        )
        await _close_card(query, f"Unbanned by {admin}.")
        return
    what, who = still
    await _tell(
        app,
        user_id,
        f"The admins of {title} removed their record of your ban, but {what} still applies, "
        f"so asking to join again would be refused. It can be lifted by {who}.",
    )
    if query.message:
        await query.message.reply_text(
            f"This chat's record of user {user_id} was removed, but {what} still applies, so "
            f"they are still refused here. It can be lifted by {who}."
        )
    await _close_card(
        query,
        f"This chat's record was removed by {admin}. {what[0].upper()}{what[1:]} still "
        f"applies; it can be lifted by {who}.",
    )
