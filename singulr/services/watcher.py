"""Periodic watcher — cross-reference current members against banned profiles.

Two sweeps per run:
1. Network registry — each member's device fingerprint is checked against the
   on-chain BanRegistry, catching actors banned in *other* channels who are
   already sitting in ours (join-time checks only cover new joiners).
2. Stylometry — writing-style similarity against locally banned profiles.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.models import Ban, Profile, StylometryProfile
from singulr.services.blockchain import ChainClient, ChainUnavailableError
from singulr.services.stylometry import stylometry_similarity

logger = logging.getLogger(__name__)

_chain = ChainClient()


async def _network_ban_matches(session: AsyncSession, chain: ChainClient) -> list[dict]:
    """Members whose fingerprints appear in the shared on-chain ban registry."""
    if not chain.reads_required:
        return []
    profiles = (
        await session.scalars(select(Profile).where(Profile.status != "banned"))
    ).all()
    matches: list[dict] = []
    seen: set[str] = set()
    for profile in profiles:
        fingerprint = profile.fingerprint_hash
        if not fingerprint or fingerprint in seen:
            continue
        seen.add(fingerprint)
        try:
            banned = await chain.is_banned(fingerprint)
        except ChainUnavailableError:
            logger.warning(
                "Chain unavailable during watcher network sweep — returning partial results"
            )
            break
        if banned:
            matches.append(
                {
                    "user_id": profile.telegram_user_id,
                    "channel_id": profile.channel_id,
                    "ban_fingerprint": fingerprint,
                    "score": 1.0,
                    "reason": "network_ban_match",
                }
            )
    return matches


async def _member_channel_id(session: AsyncSession, telegram_user_id: int) -> int | None:
    """Tenant channel the member verified for, if their profile is channel-scoped."""
    return await session.scalar(
        select(Profile.channel_id)
        .where(
            Profile.telegram_user_id == telegram_user_id,
            Profile.channel_id.is_not(None),
        )
        .limit(1)
    )


async def find_watcher_matches(
    session: AsyncSession, chain: ChainClient | None = None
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

    profiles = (await session.scalars(select(StylometryProfile))).all()

    for member in profiles:
        if member.telegram_user_id in banned_user_ids:
            continue
        if member.message_count < 5:
            continue

        member_channel = await _member_channel_id(session, member.telegram_user_id)
        for ban in bans:
            if not ban.shared and ban.channel_id is not None and ban.channel_id != member_channel:
                continue
            ban_profile = await session.scalar(
                select(Profile).where(Profile.fingerprint_hash == ban.fingerprint_hash)
            )
            if not ban_profile:
                continue
            ban_stylo = await session.get(StylometryProfile, ban_profile.telegram_user_id)
            if not ban_stylo or ban_stylo.message_count < 5:
                continue

            score = stylometry_similarity(member.feature_vector, ban_stylo.feature_vector)
            if score >= settings.stylometry_similarity_threshold:
                matches.append(
                    {
                        "user_id": member.telegram_user_id,
                        "channel_id": member_channel,
                        "ban_fingerprint": ban.fingerprint_hash,
                        "score": score,
                        "reason": "stylometry_match",
                        "banned_username": ban.username_snapshot,
                        "banned_display_name": ban.display_name_snapshot,
                    }
                )
                break

    logger.info("Watcher found %d potential matches", len(matches))
    return matches
