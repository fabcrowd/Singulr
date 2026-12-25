"""Periodic watcher — cross-reference current members against banned profiles.

Two sweeps per run:
1. Network registry — each member's device fingerprint is checked against the
   on-chain BanRegistry, catching actors banned in *other* channels who are
   already sitting in ours (join-time checks only cover new joiners).
2. Stylometry — writing-style similarity against locally banned profiles.

A match is only ever a note to the admins, sent once per member and ban.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.models import Ban, MessageLog, Profile, StylometryProfile, VerificationToken
from singulr.services.blockchain import ChainClient, ChainUnavailableError
from singulr.services.chat_scope import of_this_chat
from singulr.services.reverification import MEMBER_STATUSES, STATUS_LEFT
from singulr.services.hashing import hash_fingerprint
from singulr.services.markers import ALERT_MARK, is_logged_message
from singulr.services.matching import (
    RHYTHM_MAX_MEMBERS,
    RHYTHM_MIN_MEMBERS,
    _ban_visibility,
    _is_own,
)
from singulr.services.stylometry import stylometry_similarity

logger = logging.getLogger(__name__)

_chain = ChainClient()

_MIN_MESSAGES = 5
_NOT_PRESENT_STATUSES = ("banned", STATUS_LEFT)


def _alert_key(ban: Ban) -> int:
    """One banned person counts once, however many device rows the ban has."""
    return ban.telegram_user_id if ban.telegram_user_id is not None else -ban.id


async def _already_alerted(
    session: AsyncSession, telegram_user_id: int, key: int, channel_id: int | None
) -> bool:
    """True when this member and ban pair was reported to this community before."""
    mark = await session.scalar(
        select(MessageLog.id)
        .where(
            MessageLog.telegram_user_id == telegram_user_id,
            MessageLog.channel_id == channel_id,
            MessageLog.message_features[ALERT_MARK].as_string() == str(key),
        )
        .limit(1)
    )
    return mark is not None


async def mark_watcher_alerted(
    session: AsyncSession, telegram_user_id: int, key: int, channel_id: int | None
) -> None:
    """Remember across restarts that this pair was reported."""
    session.add(
        MessageLog(
            telegram_user_id=telegram_user_id,
            channel_id=channel_id,
            message_features={ALERT_MARK: str(key)},
        )
    )
    await session.commit()


async def fallback_hashes(session: AsyncSession) -> set[str]:
    """Hashes of the fallback ids (fb_), which many unrelated people share."""
    visitor_ids = await session.scalars(
        select(VerificationToken.bound_visitor_id).where(
            VerificationToken.bound_visitor_id.startswith("fb_", autoescape=True)
        )
    )
    return {hash_fingerprint(visitor_id) for visitor_id in visitor_ids}


async def _corroborated_ban(session: AsyncSession, profile: Profile) -> Ban | None:
    """A ban this member matches by more than the fingerprint: its browser or address."""
    chat = profile.channel_id or get_settings().channel_id
    bans = await session.scalars(
        select(Ban).where(Ban.status == "active", *_ban_visibility(chat))
    )
    for ban in bans:
        if profile.device_token_hash and ban.device_token_hash == profile.device_token_hash:
            return ban
        if (
            profile.ip_hash
            and ban.ip_hash == profile.ip_hash
            and ban.fingerprint_hash == profile.fingerprint_hash
        ):
            return ban
    return None


async def _network_ban_matches(session: AsyncSession, chain: ChainClient) -> list[dict]:
    """Members whose fingerprints appear in the shared on-chain ban registry."""
    # Without a contract every lookup fails; start-up has already said why.
    if not chain.reads_required or not chain.reads_available:
        return []
    # One row per chat: each community hears about its own members only.
    profiles = (
        await session.scalars(
            select(Profile).where(Profile.status.not_in(_NOT_PRESENT_STATUSES))
        )
    ).all()
    matches: list[dict] = []
    seen: dict[str, bool] = {}
    fallback = await fallback_hashes(session)
    for profile in profiles:
        fingerprint = profile.fingerprint_hash
        if not fingerprint or fingerprint in fallback:
            continue
        try:
            if fingerprint not in seen:
                seen[fingerprint] = await chain.is_banned(fingerprint)
            banned = seen[fingerprint]
        except ChainUnavailableError:
            logger.warning(
                "Chain unavailable during watcher network sweep — returning partial results"
            )
            break
        if banned:
            ban = await _corroborated_ban(session, profile)
            if ban is None or await _already_alerted(
                session, profile.telegram_user_id, _alert_key(ban), profile.channel_id
            ):
                continue
            matches.append(
                {
                    "user_id": profile.telegram_user_id,
                    "channel_id": profile.channel_id,
                    "ban_fingerprint": fingerprint,
                    "score": 1.0,
                    "reason": "network_ban_match",
                    "alert_key": _alert_key(ban),
                }
            )
    return matches


async def _member_channels(
    session: AsyncSession, telegram_user_id: int, linked_groups: dict[int, int]
) -> list[int | None]:
    """The chats to judge this writer in; [None] when no record names one."""
    rows = (
        await session.execute(
            select(Profile.channel_id, Profile.status)
            .where(Profile.telegram_user_id == telegram_user_id)
            .order_by(Profile.id)
        )
    ).all()
    if rows:
        channels = dict.fromkeys(
            channel_id for channel_id, status in rows if status not in _NOT_PRESENT_STATUSES
        )
    else:
        # Never verified, so only their messages say where they are.
        written_in = await session.scalars(
            select(MessageLog.channel_id)
            .where(MessageLog.telegram_user_id == telegram_user_id, is_logged_message())
            .distinct()
        )
        # Messages stored before an upgrade name the discussion group, not its channel.
        channels = dict.fromkeys(linked_groups.get(c, c) for c in written_in.all() or [None])
    # A row with no chat is the primary's: judge that chat once.
    if get_settings().channel_id in channels:
        channels.pop(None, None)
    return list(channels)


async def _ban_writer(session: AsyncSession, ban: Ban) -> int | None:
    """The banned account. A shared fingerprint alone does not identify it."""
    if ban.telegram_user_id is not None:
        return ban.telegram_user_id
    scope = [of_this_chat(Profile.channel_id, ban.channel_id)] if ban.channel_id else []
    return await session.scalar(
        select(Profile.telegram_user_id)
        .where(
            Profile.fingerprint_hash == ban.fingerprint_hash,
            Profile.status == "banned",
            *scope,
        )
        .limit(1)
    )


def _ban_is_nearest(
    member: StylometryProfile,
    ban_vector: dict,
    score: float,
    others: list[StylometryProfile],
    writer: int,
) -> bool:
    """True when the member writes more like the banned account than like any member.

    A score alone proves little: unrelated writers score close to 1.
    """
    compared = 0
    for other in others:
        # A banned person who is still a member elsewhere is in the pool too.
        if other.telegram_user_id in (member.telegram_user_id, writer):
            continue
        if stylometry_similarity(member.feature_vector, other.feature_vector) >= score:
            return False
        compared += 1
        if compared >= RHYTHM_MAX_MEMBERS:
            break
    return compared >= RHYTHM_MIN_MEMBERS


async def find_watcher_matches(
    session: AsyncSession,
    chain: ChainClient | None = None,
    linked_groups: dict[int, int] | None = None,
) -> list[dict]:
    """Return likely matches between active members and banned actors."""
    settings = get_settings()
    matches = await _network_ban_matches(session, chain if chain is not None else _chain)

    bans = (
        await session.scalars(select(Ban).where(Ban.status == "active"))
    ).all()
    if not bans:
        return matches

    banned_user_ids = {b.telegram_user_id for b in bans if b.telegram_user_id}

    profiles = (
        await session.scalars(
            select(StylometryProfile).order_by(StylometryProfile.last_updated.desc())
        )
    ).all()
    # Banned in one chat changes nothing in another: a banned account that is still a
    # member somewhere is still watched and counted there.
    members_somewhere = set(
        await session.scalars(
            select(Profile.telegram_user_id).where(Profile.status.in_(MEMBER_STATUSES))
        )
    )
    members = [
        row
        for row in profiles
        if (
            row.telegram_user_id not in banned_user_ids
            or row.telegram_user_id in members_somewhere
        )
        and row.message_count >= _MIN_MESSAGES
    ]

    # A row with no chat is the primary's, so both are one chat here.
    member_chats = {
        member.telegram_user_id: [
            (channel, channel or settings.channel_id)
            for channel in await _member_channels(
                session, member.telegram_user_id, linked_groups or {}
            )
        ]
        for member in members
    }
    # Each chat compares with its own writers and sees the bans visible to it.
    writers: dict[int, list[StylometryProfile]] = {}
    visible: dict[int, set[int]] = {}
    for chat in {chat for chats in member_chats.values() for _, chat in chats}:
        # A writer with no record of a chat belongs to none, so it counts in each.
        writers[chat] = [
            member
            for member in members
            if any(
                channel is None or other == chat
                for channel, other in member_chats[member.telegram_user_id]
            )
        ]
        visible[chat] = set(
            await session.scalars(
                select(Ban.id).where(Ban.status == "active", *_ban_visibility(chat))
            )
        )

    for member in members:
        for member_channel, chat in member_chats[member.telegram_user_id]:
            # This chat's own bans first: only those may be named to its admins.
            for ban in sorted(bans, key=lambda b: not _is_own(b, chat)):
                if ban.id not in visible[chat]:
                    continue
                writer = await _ban_writer(session, ban)
                if writer is None or writer == member.telegram_user_id:
                    continue
                ban_stylo = await session.get(StylometryProfile, writer)
                if not ban_stylo or ban_stylo.message_count < _MIN_MESSAGES:
                    continue

                score = stylometry_similarity(member.feature_vector, ban_stylo.feature_vector)
                if score >= settings.stylometry_similarity_threshold and _ban_is_nearest(
                    member, ban_stylo.feature_vector, score, writers[chat], writer
                ):
                    if await _already_alerted(
                        session, member.telegram_user_id, _alert_key(ban), member_channel
                    ):
                        continue
                    own = _is_own(ban, chat)
                    matches.append(
                        {
                            "user_id": member.telegram_user_id,
                            "channel_id": member_channel,
                            "ban_fingerprint": ban.fingerprint_hash,
                            "score": score,
                            "reason": "stylometry_match",
                            "alert_key": _alert_key(ban),
                            "banned_username": ban.username_snapshot if own else None,
                            "banned_display_name": ban.display_name_snapshot if own else None,
                        }
                    )
                    break

    logger.info("Watcher found %d potential matches", len(matches))
    return matches
