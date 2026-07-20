"""Tests for admin ban persistence."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import Ban, Profile, StylometryProfile
from singulr.services.bans import record_ban


@pytest.mark.asyncio
async def test_ban_stamped_with_channel_and_shared(db_session: AsyncSession) -> None:
    """Bans record their origin channel and the sharing decision at ban time."""
    from singulr.models import ChannelSecuritySettings

    db_session.add(
        ChannelSecuritySettings(
            channel_id=71,
            network_registry_mode="read_write",
            share_bans_to_network=True,
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=7101,
            fingerprint_hash="0x" + "71" * 32,
            keystroke_profile={},
            device_type="desktop",
            username_snapshot="remember_me",
            display_name_snapshot="Remember Me",
        )
    )
    await db_session.commit()

    await record_ban(db_session, telegram_user_id=7101, channel_id=71)

    ban = await db_session.scalar(select(Ban).where(Ban.telegram_user_id == 7101))
    assert ban is not None
    assert ban.channel_id == 71
    assert ban.shared is True
    assert ban.username_snapshot == "remember_me"
    assert ban.display_name_snapshot == "Remember Me"


@pytest.mark.asyncio
async def test_opted_out_channel_ban_stamped_unshared(db_session: AsyncSession) -> None:
    """A channel that opted out of sharing produces channel-private bans."""
    from singulr.models import ChannelSecuritySettings

    db_session.add(
        ChannelSecuritySettings(
            channel_id=72,
            network_registry_mode="read",
            share_bans_to_network=False,
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=7201,
            fingerprint_hash="0x" + "72" * 32,
            keystroke_profile={},
            device_type="desktop",
        )
    )
    await db_session.commit()

    await record_ban(db_session, telegram_user_id=7201, channel_id=72)

    ban = await db_session.scalar(select(Ban).where(Ban.telegram_user_id == 7201))
    assert ban is not None
    assert ban.channel_id == 72
    assert ban.shared is False


@pytest.mark.asyncio
async def test_reactivated_ban_restamps_channel_and_shared(db_session: AsyncSession) -> None:
    """Re-banning an overturned fingerprint updates channel and sharing stamps."""
    from singulr.models import ChannelSecuritySettings

    fingerprint = "0x" + "73" * 32
    db_session.add(
        ChannelSecuritySettings(
            channel_id=73,
            network_registry_mode="read",
            share_bans_to_network=False,
        )
    )
    db_session.add(
        Ban(
            telegram_user_id=7301,
            fingerprint_hash=fingerprint,
            reason="old",
            status="overturned",
            channel_id=99,
            shared=True,
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=7301,
            fingerprint_hash=fingerprint,
            keystroke_profile={},
            device_type="desktop",
        )
    )
    await db_session.commit()

    await record_ban(db_session, telegram_user_id=7301, channel_id=73)

    ban = await db_session.scalar(select(Ban).where(Ban.fingerprint_hash == fingerprint))
    assert ban is not None
    assert ban.status == "active"
    assert ban.channel_id == 73
    assert ban.shared is False


@pytest.mark.asyncio
async def test_record_ban_covers_linked_identity_accounts(db_session: AsyncSession) -> None:
    """Banning one account bans every device/account on the same identity."""
    from singulr.services.identity import resolve_identity

    shared_fp = "0x" + "74" * 32
    other_fp = "0x" + "75" * 32
    db_session.add(
        Profile(
            telegram_user_id=7401,
            fingerprint_hash=shared_fp,
            keystroke_profile={},
            device_type="desktop",
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=7402,
            fingerprint_hash=shared_fp,
            keystroke_profile={},
            device_type="mobile",
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=7402,
            fingerprint_hash=other_fp,
            keystroke_profile={},
            device_type="desktop",
        )
    )
    await db_session.commit()
    await resolve_identity(db_session, telegram_user_id=7401, fingerprint_hash=shared_fp)
    await resolve_identity(db_session, telegram_user_id=7402, fingerprint_hash=shared_fp)

    await record_ban(db_session, telegram_user_id=7401, channel_id=1)

    banned_fps = {
        b.fingerprint_hash
        for b in (await db_session.scalars(select(Ban))).all()
    }
    assert {shared_fp, other_fp} <= banned_fps
    linked_ban = await db_session.scalar(select(Ban).where(Ban.fingerprint_hash == other_fp))
    assert linked_ban is not None
    assert linked_ban.telegram_user_id == 7402
    profiles = (await db_session.scalars(select(Profile))).all()
    assert all(p.status == "banned" for p in profiles)


@pytest.mark.asyncio
async def test_persist_ban_stores_stylometry_hash(db_session: AsyncSession) -> None:
    """Admin ban records stylometry_hash when profile exists."""
    user_id = 7001
    db_session.add(
        Profile(
            telegram_user_id=user_id,
            fingerprint_hash="0x" + "7" * 64,
            keystroke_profile={"rhythm": [1.0, 1.1]},
            device_type="desktop",
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=user_id,
            feature_vector={"avg_word_len": 4.2, "msg_len": 42.0},
            message_count=10,
        )
    )
    await db_session.commit()

    await record_ban(
        db_session,
        telegram_user_id=user_id,
        channel_id=1,
        reason="admin_test",
    )

    ban = await db_session.scalar(select(Ban).where(Ban.telegram_user_id == user_id))
    assert ban is not None
    assert ban.stylometry_hash is not None
    assert ban.stylometry_hash.startswith("0x")
