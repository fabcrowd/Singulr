"""Round 6 finding: the chain sweep publishes only what a ban would publish when made."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.models import Ban, ChannelSecuritySettings
from singulr.services import bans
from singulr.services.chain_reconcile import reconcile_chain_writes

TRUSTED = -1001
LEFT_OUT = -2002

@pytest.fixture
def trusted_list(monkeypatch):
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", str(TRUSTED))
    get_settings.cache_clear()
    monkeypatch.setattr(bans._chain, "record_ban", AsyncMock(return_value=("0xdirect", 0)))
    yield
    get_settings.cache_clear()


def _chain() -> MagicMock:
    chain = MagicMock()
    chain.writes_available = True
    chain.record_ban = AsyncMock(return_value=("0xswept", 0))
    return chain


def _published(chain: MagicMock) -> list[int]:
    return [call.args[2] for call in chain.record_ban.await_args_list]


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", [LEFT_OUT, 0])
async def test_the_sweep_does_not_publish_a_ban_of_a_chat_left_out(
    channel, db_session: AsyncSession, trusted_list
) -> None:
    await bans.record_ban(
        db_session, telegram_user_id=77, channel_id=channel, reason="admin_ban"
    )
    chain = _chain()

    assert await reconcile_chain_writes(db_session, chain) == 0
    assert _published(chain) == []


@pytest.mark.asyncio
async def test_bans_that_are_not_written_do_not_fill_the_batch(
    db_session: AsyncSession, trusted_list
) -> None:
    for account, channel in ((1, LEFT_OUT), (2, LEFT_OUT), (3, TRUSTED)):
        db_session.add(
            Ban(
                telegram_user_id=account,
                fingerprint_hash=f"0x{account:064x}",
                reason="admin_ban",
                channel_id=channel,
                shared=True,
            )
        )
    await db_session.commit()
    chain = _chain()

    assert await reconcile_chain_writes(db_session, chain, limit=1) == 1
    assert _published(chain) == [TRUSTED]


@pytest.mark.asyncio
async def test_the_sweep_does_not_publish_for_a_chat_that_only_reads(
    db_session: AsyncSession,
) -> None:
    db_session.add(
        ChannelSecuritySettings(
            channel_id=LEFT_OUT, network_registry_mode="read", share_bans_to_network=True
        )
    )
    db_session.add(
        Ban(
            telegram_user_id=1,
            fingerprint_hash="0x" + "ab" * 32,
            reason="admin_ban",
            channel_id=LEFT_OUT,
            shared=True,
        )
    )
    await db_session.commit()
    chain = _chain()

    assert await reconcile_chain_writes(db_session, chain) == 0
    assert _published(chain) == []
