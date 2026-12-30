"""Debug round 1, matching cluster: weak ids, attempts elsewhere, the preset name."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import Settings, get_settings
from singulr.models import Ban, IPSession
from singulr.services.channel_policy import get_effective_channel_policy
from singulr.services.hashing import hash_fingerprint
from singulr.services.matching import Decision, check_known_bad

HERE = -100111
THERE = -100222
JOINER = 6000
FP = "0x" + "a1" * 32
OTHER_FP = "0x" + "88" * 32
IP = "0x" + "e5" * 32


@pytest.fixture(autouse=True)
def fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _chain() -> MagicMock:
    chain = MagicMock()
    chain.is_banned = AsyncMock(return_value=False)
    chain.get_reputation = AsyncMock(return_value={"score": 0, "active_bans": 0})
    chain.get_ban_history = AsyncMock(return_value=[])
    return chain


async def _check(session: AsyncSession, **overrides: object):
    values: dict[str, object] = {
        "telegram_user_id": JOINER,
        "fingerprint_hash": FP,
        "ip_hash": IP,
        "channel_id": HERE,
        "policy": await get_effective_channel_policy(session, HERE),
    }
    values.update(overrides)
    return await check_known_bad(session, _chain(), **values)  # type: ignore[arg-type]


# --- matching:1, the shared fallback id against another community's ban ------


async def test_fallback_id_does_not_match_another_communitys_ban(
    db_session: AsyncSession,
) -> None:
    fallback = hash_fingerprint("fb_12345")
    db_session.add(Ban(telegram_user_id=1, channel_id=THERE, fingerprint_hash=fallback, shared=True))
    await db_session.commit()

    result = await _check(db_session, fingerprint_hash=fallback, fingerprint_weak=True)

    assert result.decision == Decision.APPROVE, result.risk_factors
    assert not any(f.startswith("other_community_ban") for f in result.risk_factors)


@pytest.mark.parametrize(
    "identity",
    [{"telegram_user_id": JOINER}, {"telegram_user_id": 1, "device_token_hash": "0x" + "c3" * 32}],
    ids=["account", "device"],
)
async def test_fallback_id_keeps_the_other_r10_matches(
    db_session: AsyncSession, identity: dict
) -> None:
    db_session.add(Ban(channel_id=THERE, shared=True, fingerprint_hash=OTHER_FP, **identity))
    await db_session.commit()

    result = await _check(
        db_session, fingerprint_weak=True, device_token_hash="0x" + "c3" * 32
    )

    assert result.decision == Decision.PENDING, result.risk_factors


# --- matching:2, attempts elsewhere below the R10 threshold ------------------


def _visit(user_id: int, channel_id: int, action: str, **values: object) -> IPSession:
    row = {"ip_hash": IP, "fingerprint_hash": "0x" + "99" * 32}
    row.update(values)
    return IPSession(
        telegram_user_id=user_id,
        channel_id=channel_id,
        action=action,
        timestamp=datetime.now(UTC),
        **row,
    )


async def _score_of_sixty(session: AsyncSession) -> dict:
    """A recent ban on this address, no username or photo, a second person on the address."""
    session.add(Ban(telegram_user_id=1, channel_id=HERE, ip_hash=IP, fingerprint_hash=OTHER_FP))
    session.add_all([_visit(4, HERE, "approve"), _visit(JOINER, HERE, "opened")])
    await session.commit()
    token = MagicMock(
        join_username=None, join_has_profile_photo=False, social_profile_cache=None
    )
    token.join_display_name = "Ann"
    token.join_language_code = token.join_channel_title = None
    token.token = "t"
    return {"token_row": token}


@pytest.mark.parametrize(
    "channels",
    [[THERE], [THERE] * 3, [THERE, -100333]],
    ids=["one", "three-in-one-community", "two-in-two-communities"],
)
async def test_attempts_below_the_r10_threshold_add_no_score(
    db_session: AsyncSession, channels: list[int]
) -> None:
    joiner = await _score_of_sixty(db_session)
    without = await _check(db_session, **joiner)
    assert without.decision == Decision.FLAG
    assert "evasion_score:60" in without.risk_factors

    db_session.add_all(
        [
            _visit(9 + index, channel, "pending", ip_hash="0x" + "33" * 32,
                   fingerprint_hash=FP, shared=True)
            for index, channel in enumerate(channels)
        ]
    )
    await db_session.commit()
    result = await _check(db_session, **joiner)

    assert result.decision == Decision.FLAG, result.risk_factors
    assert "evasion_score:60" in result.risk_factors
    assert f"prior_blocks:{len(channels)}" in result.risk_factors


async def test_attempts_at_the_r10_threshold_still_score(db_session: AsyncSession) -> None:
    joiner = await _score_of_sixty(db_session)
    db_session.add_all(
        [
            _visit(9 + index, channel, "pending", fingerprint_hash=FP, shared=True,
                   ip_hash="0x" + "33" * 32)
            for index, channel in enumerate([THERE, THERE, -100333])
        ]
    )
    await db_session.commit()

    result = await _check(db_session, **joiner)

    assert result.decision == Decision.PENDING
    assert "evasion_signal:prior_blocks:+20" in result.risk_factors


# --- storage:1, the preset name from the environment -------------------------


@pytest.mark.parametrize("name", ["Strict", "STRICT", " strict "])
async def test_preset_name_is_read_without_regard_to_case(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv("DEFAULT_SECURITY_PRESET", name)
    get_settings.cache_clear()

    result = await _check(db_session, env_flags={"webdriver": True})

    assert (await get_effective_channel_policy(db_session, HERE)).security_preset == "strict"
    assert result.decision == Decision.PENDING, result.risk_factors


def test_unknown_preset_name_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEFAULT_SECURITY_PRESET", "stirct")

    with pytest.raises(ValidationError, match="DEFAULT_SECURITY_PRESET"):
        Settings()


def test_blank_preset_name_is_balanced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEFAULT_SECURITY_PRESET", "  ")

    assert Settings().default_security_preset == "balanced"
