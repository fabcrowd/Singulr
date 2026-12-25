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
