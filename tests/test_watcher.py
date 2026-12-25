"""Integration tests for the in-channel stylometry watcher."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.bot.handlers import run_watcher_job
from singulr.models import Ban, Profile, StylometryProfile
from singulr.services.blockchain import ChainUnavailableError
from singulr.services.stylometry import extract_features, merge_feature_vectors
from singulr.services.watcher import find_watcher_matches

_BANNED_MESSAGES = [
    "lol yeah",
    "nah idk",
    "whatever man",
    "yeah sure lol",
    "lol nah",
    "idk yeah",
]

_MEMBER_MESSAGES = [
    "lol yeah",
    "nah idk",
    "whatever man",
    "yeah sure lol",
    "lol nah",
    "idk yeah",
]


def _profile_vector(messages: list[str]) -> dict[str, float]:
    return merge_feature_vectors([extract_features(message) for message in messages])


def _other_members() -> list[StylometryProfile]:
    """Twenty-five members who write less like the banned user than the member under test."""
    return [
        StylometryProfile(
            telegram_user_id=20_000 + n,
            feature_vector=_profile_vector(["word " * (60 + n)]),
            message_count=6,
        )
        for n in range(25)
    ]


@pytest.mark.asyncio
async def test_find_watcher_matches_returns_stylometry_hit(db_session: AsyncSession) -> None:
    """Watcher flags a member whose writing style matches a banned user."""
    banned_user_id = 9001
    member_user_id = 5000
    fingerprint = "0x" + "aa" * 32

    db_session.add(
        Ban(
            telegram_user_id=banned_user_id,
            fingerprint_hash=fingerprint,
            reason="banned",
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=banned_user_id,
            fingerprint_hash=fingerprint,
            keystroke_profile={},
            device_type="desktop",
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=banned_user_id,
            feature_vector=_profile_vector(_BANNED_MESSAGES),
            message_count=6,
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=member_user_id,
            feature_vector=_profile_vector(_MEMBER_MESSAGES),
            message_count=6,
        )
    )
    db_session.add_all(_other_members())
    await db_session.commit()

    matches = await find_watcher_matches(db_session)

    assert len(matches) >= 1
    assert matches[0]["user_id"] == member_user_id
    assert matches[0]["ban_fingerprint"] == fingerprint
    assert matches[0]["reason"] == "stylometry_match"


@pytest.mark.asyncio
async def test_find_watcher_matches_empty_when_no_bans(db_session: AsyncSession) -> None:
    """Watcher returns no matches when the ban registry is empty."""
    db_session.add(
        StylometryProfile(
            telegram_user_id=5001,
            feature_vector=_profile_vector(_MEMBER_MESSAGES),
            message_count=6,
        )
    )
    await db_session.commit()

    matches = await find_watcher_matches(db_session)

    assert matches == []


@pytest.mark.asyncio
async def test_find_watcher_matches_skips_members_with_few_messages(
    db_session: AsyncSession,
) -> None:
    """Members below the message-count floor are not compared."""
    banned_user_id = 9002
    member_user_id = 5002
    fingerprint = "0x" + "bb" * 32

    db_session.add(
        Ban(
            telegram_user_id=banned_user_id,
            fingerprint_hash=fingerprint,
            reason="banned",
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=banned_user_id,
            fingerprint_hash=fingerprint,
            keystroke_profile={},
            device_type="desktop",
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=banned_user_id,
            feature_vector=_profile_vector(_BANNED_MESSAGES),
            message_count=6,
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=member_user_id,
            feature_vector=_profile_vector(_MEMBER_MESSAGES),
            message_count=2,
        )
    )
    await db_session.commit()

    matches = await find_watcher_matches(db_session)

    assert matches == []


@pytest.mark.asyncio
async def test_find_watcher_matches_ignores_overturned_bans(db_session: AsyncSession) -> None:
    """Overturned bans are excluded from watcher comparisons."""
    banned_user_id = 9003
    member_user_id = 5003
    fingerprint = "0x" + "cc" * 32

    db_session.add(
        Ban(
            telegram_user_id=banned_user_id,
            fingerprint_hash=fingerprint,
            reason="mistake",
            status="overturned",
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=banned_user_id,
            fingerprint_hash=fingerprint,
            keystroke_profile={},
            device_type="desktop",
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=banned_user_id,
            feature_vector=_profile_vector(_BANNED_MESSAGES),
            message_count=6,
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=member_user_id,
            feature_vector=_profile_vector(_MEMBER_MESSAGES),
            message_count=6,
        )
    )
    await db_session.commit()

    matches = await find_watcher_matches(db_session)

    assert matches == []


def _network_chain(*, banned_fingerprints: set[str] | None = None) -> MagicMock:
    """Mock ChainClient whose is_banned answers from a fixed fingerprint set."""
    chain = MagicMock()
    chain.reads_required = True
    banned = banned_fingerprints or set()

    async def _is_banned(fp: str) -> bool:
        return fp in banned

    chain.is_banned = AsyncMock(side_effect=_is_banned)
    return chain


@pytest.mark.asyncio
async def test_watcher_flags_member_banned_on_network_registry(
    db_session: AsyncSession,
) -> None:
    """A current member whose fingerprint is on-chain banned is cross-referenced."""
    fingerprint = "0x" + "dd" * 32
    db_session.add(
        Profile(
            telegram_user_id=5100,
            fingerprint_hash=fingerprint,
            ip_hash="shared-address",
            keystroke_profile={},
            device_type="desktop",
        )
    )
    db_session.add(
        Ban(fingerprint_hash=fingerprint, ip_hash="shared-address", reason="banned")
    )
    await db_session.commit()

    chain = _network_chain(banned_fingerprints={fingerprint})
    matches = await find_watcher_matches(db_session, chain=chain)

    assert len(matches) == 1
    assert matches[0]["user_id"] == 5100
    assert matches[0]["ban_fingerprint"] == fingerprint
    assert matches[0]["reason"] == "network_ban_match"


@pytest.mark.asyncio
async def test_watcher_skips_network_check_for_locally_banned_members(
    db_session: AsyncSession,
) -> None:
    """Members already banned locally are not re-reported from the network."""
    fingerprint = "0x" + "ee" * 32
    db_session.add(
        Profile(
            telegram_user_id=5101,
            fingerprint_hash=fingerprint,
            keystroke_profile={},
            device_type="desktop",
            status="banned",
        )
    )
    await db_session.commit()

    chain = _network_chain(banned_fingerprints={fingerprint})
    matches = await find_watcher_matches(db_session, chain=chain)

    assert matches == []


@pytest.mark.asyncio
async def test_watcher_network_check_skipped_when_chain_not_configured(
    db_session: AsyncSession,
) -> None:
    """No chain configured: watcher runs local-only without touching RPC."""
    db_session.add(
        Profile(
            telegram_user_id=5102,
            fingerprint_hash="0x" + "ff" * 32,
            keystroke_profile={},
            device_type="desktop",
        )
    )
    await db_session.commit()

    chain = MagicMock()
    chain.reads_required = False
    chain.is_banned = AsyncMock()

    matches = await find_watcher_matches(db_session, chain=chain)

    assert matches == []
    chain.is_banned.assert_not_awaited()


@pytest.mark.asyncio
async def test_watcher_survives_chain_outage(db_session: AsyncSession) -> None:
    """RPC outage mid-scan returns partial results instead of crashing the job."""
    db_session.add(
        Profile(
            telegram_user_id=5103,
            fingerprint_hash="0x" + "ab" * 32,
            keystroke_profile={},
            device_type="desktop",
        )
    )
    await db_session.commit()

    chain = MagicMock()
    chain.reads_required = True
    chain.is_banned = AsyncMock(side_effect=ChainUnavailableError("rpc down"))

    matches = await find_watcher_matches(db_session, chain=chain)

    assert matches == []


@pytest.mark.asyncio
async def test_stylometry_sweep_ignores_foreign_private_bans(
    db_session: AsyncSession,
) -> None:
    """An unshared ban from another channel never triggers watcher alerts elsewhere."""
    banned_user_id = 9005
    member_user_id = 5204
    fingerprint = "0x" + "6f" * 32

    db_session.add(
        Ban(
            telegram_user_id=banned_user_id,
            fingerprint_hash=fingerprint,
            reason="private to channel 1",
            channel_id=1,
            shared=False,
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=banned_user_id,
            fingerprint_hash=fingerprint,
            keystroke_profile={},
            device_type="desktop",
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=member_user_id,
            fingerprint_hash="0x" + "7f" * 32,
            keystroke_profile={},
            device_type="desktop",
            channel_id=2,
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=banned_user_id,
            feature_vector=_profile_vector(_BANNED_MESSAGES),
            message_count=6,
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=member_user_id,
            feature_vector=_profile_vector(_MEMBER_MESSAGES),
            message_count=6,
        )
    )
    await db_session.commit()

    matches = await find_watcher_matches(db_session)

    assert [m for m in matches if m["reason"] == "stylometry_match"] == []


@pytest.mark.asyncio
async def test_network_match_carries_profile_channel(db_session: AsyncSession) -> None:
    """Network sweep matches carry the profile's tenant channel for alert routing."""
    fingerprint = "0x" + "1a" * 32
    db_session.add(
        Profile(
            telegram_user_id=5200,
            fingerprint_hash=fingerprint,
            ip_hash="shared-address",
            keystroke_profile={},
            device_type="desktop",
            channel_id=-1002000000123,
        )
    )
    db_session.add(
        Ban(fingerprint_hash=fingerprint, ip_hash="shared-address", reason="banned")
    )
    await db_session.commit()

    chain = _network_chain(banned_fingerprints={fingerprint})
    matches = await find_watcher_matches(db_session, chain=chain)

    assert len(matches) == 1
    assert matches[0]["channel_id"] == -1002000000123


@pytest.mark.asyncio
async def test_legacy_profile_without_channel_yields_none_channel(
    db_session: AsyncSession,
) -> None:
    """Profiles created before channel scoping still match, with no channel attribution."""
    fingerprint = "0x" + "2b" * 32
    db_session.add(
        Profile(
            telegram_user_id=5201,
            fingerprint_hash=fingerprint,
            ip_hash="shared-address",
            keystroke_profile={},
            device_type="desktop",
        )
    )
    db_session.add(
        Ban(fingerprint_hash=fingerprint, ip_hash="shared-address", reason="banned")
    )
    await db_session.commit()

    chain = _network_chain(banned_fingerprints={fingerprint})
    matches = await find_watcher_matches(db_session, chain=chain)

    assert len(matches) == 1
    assert matches[0]["channel_id"] is None


@pytest.mark.asyncio
async def test_stylometry_match_carries_member_channel(db_session: AsyncSession) -> None:
    """Stylometry matches resolve the member's channel from their verified profile."""
    banned_user_id = 9004
    member_user_id = 5202
    fingerprint = "0x" + "3c" * 32

    db_session.add(
        Ban(
            telegram_user_id=banned_user_id,
            fingerprint_hash=fingerprint,
            reason="banned",
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=banned_user_id,
            fingerprint_hash=fingerprint,
            keystroke_profile={},
            device_type="desktop",
        )
    )
    db_session.add(
        Profile(
            telegram_user_id=member_user_id,
            fingerprint_hash="0x" + "4d" * 32,
            keystroke_profile={},
            device_type="desktop",
            channel_id=-1002000000456,
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=banned_user_id,
            feature_vector=_profile_vector(_BANNED_MESSAGES),
            message_count=6,
        )
    )
    db_session.add(
        StylometryProfile(
            telegram_user_id=member_user_id,
            feature_vector=_profile_vector(_MEMBER_MESSAGES),
            message_count=6,
        )
    )
    db_session.add_all(_other_members())
    await db_session.commit()

    matches = await find_watcher_matches(db_session)

    stylometry = [m for m in matches if m["reason"] == "stylometry_match"]
    assert len(stylometry) == 1
    assert stylometry[0]["user_id"] == member_user_id
    assert stylometry[0]["channel_id"] == -1002000000456


@pytest.mark.asyncio
async def test_run_watcher_job_forwards_channel_to_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Watcher job passes the match's channel through to the alert routing."""
    alert = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.log_to_ops_channel", alert)
    monkeypatch.setattr(
        "singulr.bot.handlers.find_watcher_matches",
        AsyncMock(
            return_value=[
                {
                    "user_id": 5203,
                    "reason": "network_ban_match",
                    "score": 1.0,
                    "ban_fingerprint": "0x" + "5e" * 32,
                    "channel_id": -1002000000789,
                }
            ]
        ),
    )

    context = MagicMock()
    context.application = MagicMock()

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session = AsyncMock()
        session_local.return_value.__aenter__ = AsyncMock(return_value=session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await run_watcher_job(context)

    alert.assert_awaited_once()
    assert alert.await_args.kwargs["channel_id"] == -1002000000789


@pytest.mark.asyncio
async def test_run_watcher_job_posts_matches_to_log_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Periodic watcher job sends stylometry hits to the admins, in plain words."""
    alert = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.log_to_ops_channel", alert)
    monkeypatch.setattr(
        "singulr.bot.handlers.find_watcher_matches",
        AsyncMock(
            return_value=[
                {
                    "user_id": 5000,
                    "reason": "stylometry_match",
                    "score": 0.95,
                    "ban_fingerprint": "0x" + "aa" * 32,
                    # With no chat and no primary chat configured there is nobody to tell.
                    "channel_id": -1002000000789,
                }
            ]
        ),
    )

    context = MagicMock()
    context.application = MagicMock()

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session = AsyncMock()
        session_local.return_value.__aenter__ = AsyncMock(return_value=session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await run_watcher_job(context)

    alert.assert_awaited_once()
    call = alert.await_args
    assert call.args[1] == "WATCHER_MATCH"
    assert call.kwargs["user_id"] == 5000
    assert call.kwargs["reason"].startswith("Their writing reads like that of a banned person")
    assert call.kwargs["match_score"] == 0.95
