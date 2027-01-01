"""Read-only admin HTTP routes."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram.error import TelegramError

from singulr.services.moderation import account_lock
from singulr.api.security import require_admin_key
from singulr.bot.chat_setup import get_registered_channel_ids
from singulr.bot.appeals import still_banned_note
from singulr.bot.handlers import log_decision, log_identity, log_lifted_refusals
from singulr.bot.runtime import get_application
from singulr.config import get_settings
from singulr.db import get_session
from singulr.models import AppealRecord, Ban
from singulr.services.action_log import Action, person_name, record_action
from singulr.services.bans import lift_derived_refusals, lift_known_ban_refusals
from singulr.services.blockchain import ChainClient
from singulr.services.reinstatement import (
    APPEAL_STATUS_APPROVED,
    APPEAL_STATUS_PENDING,
    BAN_STATUS_ACTIVE,
    create_appeal,
    local_unban,
)
from singulr.services.reverification import STATUS_REVERIFICATION_REQUIRED, require_reverification
from singulr.services.waiting import forget_appeal

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin", tags=["admin"])
_chain = ChainClient()


class ReverifyBody(BaseModel):
    """Request body for admin-triggered reverification."""

    telegram_user_id: int


class UnbanBody(BaseModel):
    """Request body for local unban / overturn."""

    telegram_user_id: int | None = None
    ban_id: int | None = None


class AppealBody(BaseModel):
    """Request body for creating a reinstatement appeal."""

    telegram_user_id: int
    reason: str = ""
    ban_id: int | None = None
    fingerprint_hash: str | None = None


@router.post("/reverify")
async def reverify_user(
    body: ReverifyBody,
    _: None = Depends(require_admin_key),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Flag a member profile for mandatory reverification."""
    profile = await require_reverification(session, body.telegram_user_id)
    if not profile:
        raise HTTPException(status_code=404, detail="profile_not_found")
    return {
        "ok": True,
        "telegram_user_id": body.telegram_user_id,
        "status": STATUS_REVERIFICATION_REQUIRED,
    }


@router.post("/unban")
async def unban_user(
    body: UnbanBody,
    _: None = Depends(require_admin_key),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Locally overturn a ban and emit chain overturn when configured."""
    if body.ban_id is None and body.telegram_user_id is None:
        raise HTTPException(status_code=400, detail="ban_id_or_telegram_user_id_required")
    target = body.telegram_user_id
    if body.ban_id is not None:
        target = await session.scalar(select(Ban.telegram_user_id).where(Ban.id == body.ban_id))
        await session.commit()
    async with account_lock(target or 0):
        return await _unban_locked(body, session)


async def _unban_locked(body: UnbanBody, session: AsyncSession) -> dict[str, Any]:
    # Read first: afterwards these rows cannot be told from older lifted ones.
    lifted_chats = await _chats_of_active_bans(session, body)
    active_ids = await _active_ban_ids(session, body)
    ban = await local_unban(
        session,
        _chain,
        ban_id=body.ban_id,
        telegram_user_id=body.telegram_user_id,
    )
    if ban is None:
        raise HTTPException(status_code=404, detail="active_ban_not_found")
    # Read now: a rolled back session can no longer load the row.
    ban_id, ban_status, user_id = ban.id, ban.status, ban.telegram_user_id
    unbanned, failed = await _lift_telegram_bans(session, user_id, lifted_chats)
    app = get_application()
    lifted: list[tuple[int, int]] = []
    # Read before the refusals are lifted: those get their own action log rows below.
    direct = (
        await session.execute(
            select(Ban.id, Ban.channel_id).where(
                Ban.id.in_(active_ids), Ban.status != BAN_STATUS_ACTIVE
            )
        )
    ).all()
    await session.commit()
    known: dict[int, list[int]] = {}
    known_ids: list[int] = []
    if user_id is not None:
        known = await lift_known_ban_refusals(
            session,
            _chain,
            app.bot if app else None,
            user_id,
            [row.channel_id for row in direct],
            lifted,
            known_ids,
        )
    refused = await lift_derived_refusals(
        session, _chain, app.bot if app else None, [*active_ids, *known_ids], lifted
    )
    await _record_unbanned(session, user_id, [row.id for row in direct])
    await _log_unbanned(session, user_id, lifted_chats, failed, active_ids)
    await log_lifted_refusals(app, lifted)
    closed = await _close_appeals(session, user_id, unbanned)
    not_told = await _tell_unbanned(session, user_id, failed)
    return {
        "ok": True,
        "ban_id": ban_id,
        "status": ban_status,
        "message": f"Ban lifted. The person was {'not ' if not_told else ''}told.",
        "telegram_unban_failed": sorted({*failed, *refused, *known}),
        "appeals_closed": closed,
        "person_told": not_told is None,
        "person_not_told": not_told,
    }


async def _record_unbanned(
    session: AsyncSession, user_id: int | None, ban_ids: list[int]
) -> None:
    """One action log row for each chat in which a ban was really lifted.

    A failure is logged: the ban is already lifted, and the caller still has to finish.
    """
    try:
        lifted = list(
            await session.scalars(
                select(Ban.channel_id).where(
                    Ban.id.in_(ban_ids), Ban.status != BAN_STATUS_ACTIVE
                )
            )
        )
        # No connection is held while the rows are written.
        await session.commit()
        # A record with no chat is the primary chat's; 0 is the operator's, which has none.
        primary = get_settings().channel_id
        for chat_id in {primary if chat is None else chat for chat in lifted}:
            who = (None, None)
            if user_id is not None:
                who = await log_identity(user_id, chat_id or primary)
            await record_action(
                Action.UNBANNED,
                channel_id=chat_id,
                subject_id=user_id,
                subject_name=person_name(*who),
                actor_kind="operator",
            )
    except Exception:  # noqa: BLE001 — the row is a record: the unban goes on without it
        logger.exception("Could not log the unban of user %s", user_id)
        await session.rollback()


async def _log_unbanned(
    session: AsyncSession,
    user_id: int | None,
    chats: set[int],
    failed: list[int],
    ban_ids: list[int],
) -> None:
    """A line for each chat whose records of the account are now all lifted."""
    app = get_application()
    if app is None or user_id is None:
        return
    remaining = set(
        await session.scalars(
            select(Ban.channel_id).where(
                Ban.telegram_user_id == user_id, Ban.status == BAN_STATUS_ACTIVE
            )
        )
    )
    # A record with no chat is the primary chat's.
    primary = get_settings().channel_id
    if None in remaining:
        remaining.add(primary)
    lifted = list(
        await session.scalars(
            select(Ban).where(Ban.id.in_(ban_ids), Ban.status != BAN_STATUS_ACTIVE)
        )
    )
    details: dict[int, str] = {}
    for chat_id in sorted(chats - remaining):
        own = [b for b in lifted if (primary if b.channel_id is None else b.channel_id) == chat_id]
        still = await still_banned_note(session, user_id, chat_id, own)
        untold = "I could not unban them in Telegram yet." if chat_id in failed else ""
        details[chat_id] = " ".join(filter(None, (still, untold)))
    await session.commit()
    for chat_id, detail in details.items():
        await log_decision(
            app, chat_id, user_id, "✅ Unbanned by the person who runs this bot", detail
        )


async def _close_appeals(
    session: AsyncSession, user_id: int | None, unbanned: set[int]
) -> list[int]:
    """Approve the account's undecided appeals about bans that are no longer in force."""
    if user_id is None:
        return []
    active = set(
        await session.scalars(
            select(Ban.id).where(Ban.telegram_user_id == user_id, Ban.status == BAN_STATUS_ACTIVE)
        )
    )
    # The chats whose admins got a card for an appeal.
    protected = {*await get_registered_channel_ids(session), get_settings().channel_id}
    closed: list[int] = []
    for appeal in await session.scalars(
        select(AppealRecord)
        .where(
            AppealRecord.telegram_user_id == user_id,
            AppealRecord.status == APPEAL_STATUS_PENDING,
        )
        .order_by(AppealRecord.id)
    ):
        # One that names no ban may be about any of them.
        if appeal.ban_id in active or (appeal.ban_id is None and active):
            continue
        ban = await session.get(Ban, appeal.ban_id) if appeal.ban_id else None
        chat_id = ban.channel_id if ban else None
        # Unban on the card is what lifts a Telegram ban that this unban did not.
        if chat_id and chat_id in protected and chat_id not in unbanned:
            continue
        appeal.status = APPEAL_STATUS_APPROVED
        closed.append(appeal.id)
        if chat_id:
            await forget_appeal(session, chat_id, user_id)
    await session.commit()
    return closed


async def _tell_unbanned(
    session: AsyncSession, user_id: int | None, failed: list[int]
) -> str | None:
    """Message the unbanned person; returns why they were not told, or None."""
    if user_id is None:
        return "the ban names no Telegram account"
    other = await session.scalar(
        select(Ban.id)
        .where(Ban.telegram_user_id == user_id, Ban.status == BAN_STATUS_ACTIVE)
        .limit(1)
    )
    # No connection is held while Telegram is called.
    await session.commit()
    app = get_application()
    if app is None:
        return "the bot is not running"
    if other:
        text = (
            "A ban on your account was lifted, but another ban still applies, so you may "
            "still be refused."
        )
    elif failed:
        text = (
            "Your ban was lifted, but I could not unban you in every chat yet, so you may "
            "still be refused."
        )
    else:
        text = "Your ban was lifted. Ask to join again to get a new link."
    try:
        await app.bot.send_message(chat_id=user_id, text=text)
    except TelegramError as exc:
        logger.warning("Could not notify user %s: %s", user_id, exc)
        return str(exc)
    return None


async def _active_ban_ids(session: AsyncSession, body: UnbanBody) -> list[int]:
    """The active records of the account this unban is about, to tell which it lifted."""
    account = (
        select(Ban.telegram_user_id).where(Ban.id == body.ban_id).scalar_subquery()
        if body.ban_id is not None
        else body.telegram_user_id
    )
    rows = await session.scalars(
        select(Ban.id).where(
            or_(Ban.id == body.ban_id, Ban.telegram_user_id == account),
            Ban.status == BAN_STATUS_ACTIVE,
        )
    )
    return list(rows)


async def _chats_of_active_bans(session: AsyncSession, body: UnbanBody) -> set[int]:
    """The chats whose records this unban is about to lift."""
    target = (
        Ban.id == body.ban_id
        if body.ban_id is not None
        else Ban.telegram_user_id == body.telegram_user_id
    )
    rows = list(
        await session.scalars(
            select(Ban.channel_id).where(target, Ban.status == BAN_STATUS_ACTIVE)
        )
    )
    primary = get_settings().channel_id
    if body.ban_id is not None and set(rows) & {None, 0}:
        # The operator's records are lifted together, also the one with no chat.
        named = await session.get(Ban, body.ban_id)
        rows += await session.scalars(
            select(Ban.channel_id).where(
                Ban.telegram_user_id == named.telegram_user_id,
                Ban.status == BAN_STATUS_ACTIVE,
                Ban.channel_id.is_(None),
            )
        )
    # No chat is a record from before chats were stored; 0 is the operator, who has none.
    return {chat for row in rows if (chat := primary if row is None else row)}


async def _lift_telegram_bans(
    session: AsyncSession, user_id: int | None, chats: set[int]
) -> tuple[set[int], list[int]]:
    """Unban in each chat no remaining record keeps them out of.

    Returns the chats where that was done and those where it failed.
    """
    if user_id is None or not chats:
        return set(), []
    remaining = set(
        await session.scalars(
            select(Ban.channel_id).where(
                Ban.telegram_user_id == user_id, Ban.status == BAN_STATUS_ACTIVE
            )
        )
    )
    # No connection is held while Telegram is called.
    await session.commit()
    if remaining & {None, 0}:
        return set(), []
    app = get_application()
    unbanned: set[int] = set()
    failed: list[int] = []
    for chat_id in sorted(chats - remaining):
        if app is None:
            failed.append(chat_id)
            continue
        try:
            await app.bot.unban_chat_member(
                chat_id=chat_id, user_id=user_id, only_if_banned=True
            )
            unbanned.add(chat_id)
        except TelegramError as exc:
            logger.warning("Could not unban %s in %s: %s", user_id, chat_id, exc)
            failed.append(chat_id)
    return unbanned, failed


@router.post("/appeals")
async def submit_appeal(
    body: AppealBody,
    _: None = Depends(require_admin_key),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Create a pending reinstatement appeal record."""
    appeal = await create_appeal(
        session,
        telegram_user_id=body.telegram_user_id,
        reason=body.reason,
        ban_id=body.ban_id,
        fingerprint_hash=body.fingerprint_hash,
    )
    return {
        "ok": True,
        "appeal_id": appeal.id,
        "status": appeal.status,
        "telegram_user_id": appeal.telegram_user_id,
    }


@router.get("/appeals")
async def list_appeals(
    _: None = Depends(require_admin_key),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    """Return pending and resolved appeal records."""
    rows = (await session.scalars(select(AppealRecord).order_by(AppealRecord.id.desc()))).all()
    return [
        {
            "id": appeal.id,
            "telegram_user_id": appeal.telegram_user_id,
            "ban_id": appeal.ban_id,
            "fingerprint_hash": appeal.fingerprint_hash,
            "reason": appeal.reason,
            "status": appeal.status,
            "created_at": appeal.created_at.isoformat() if appeal.created_at else None,
        }
        for appeal in rows
    ]


@router.get("/bans")
async def list_bans(
    _: None = Depends(require_admin_key),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    """Return local ban records for operator review."""
    rows = (await session.scalars(select(Ban).order_by(Ban.id.desc()))).all()
    return [
        {
            "id": ban.id,
            "telegram_user_id": ban.telegram_user_id,
            "fingerprint_hash": ban.fingerprint_hash,
            "reason": ban.reason,
            "category": ban.category,
            "severity": ban.severity,
            "status": ban.status,
            "banned_at": ban.banned_at.isoformat() if ban.banned_at else None,
        }
        for ban in rows
    ]
