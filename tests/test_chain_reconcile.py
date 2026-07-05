"""Tests for the chain write reconciliation sweep."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.models import Ban
from singulr.services.chain_reconcile import reconcile_chain_writes


def _writing_chain(*, results: list | None = None) -> MagicMock:
    chain = MagicMock()
    chain.writes_available = True
    chain.record_ban = AsyncMock(side_effect=results if results is not None else None)
    return chain


def _ban(suffix: str, **overrides) -> Ban:
    fields = {
        "telegram_user_id": 6000 + int(suffix, 16),
        "fingerprint_hash": "0x" + suffix * 32,
        "reason": "test",
        "channel_id": 42,
        "shared": True,
        "chain_tx": None,
    }
    fields.update(overrides)
    return Ban(**fields)


@pytest.mark.asyncio
async def test_reconcile_pushes_missing_shared_bans(db_session: AsyncSession) -> None:
    """Shared active bans without a chain_tx get re-pushed and stamped."""
    db_session.add(_ban("1a"))
    db_session.add(_ban("2b"))
    await db_session.commit()

    chain = _writing_chain(results=[("0xtx1", 0), ("0xtx2", 1)])
    pushed = await reconcile_chain_writes(db_session, chain)

    assert pushed == 2
    assert chain.record_ban.await_count == 2
    rows = (await db_session.scalars(select(Ban))).all()
    assert {(r.chain_tx, r.chain_ban_index) for r in rows} == {("0xtx1", 0), ("0xtx2", 1)}


@pytest.mark.asyncio
async def test_reconcile_skips_written_unshared_and_overturned(
    db_session: AsyncSession,
) -> None:
    """Only shared, active, chain-missing bans are candidates."""
    db_session.add(_ban("3c", chain_tx="0xalready"))
    db_session.add(_ban("4d", shared=False))
    db_session.add(_ban("5e", status="overturned"))
    await db_session.commit()

    chain = _writing_chain(results=[("0xtx", 0)])
    pushed = await reconcile_chain_writes(db_session, chain)

    assert pushed == 0
    chain.record_ban.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_stops_batch_on_chain_failure(db_session: AsyncSession) -> None:
    """A failed write ends the batch; earlier successes persist for next run."""
    db_session.add(_ban("6f"))
    db_session.add(_ban("7a"))
    await db_session.commit()

    chain = _writing_chain(results=[("0xtx1", 0), None])
    pushed = await reconcile_chain_writes(db_session, chain)

    assert pushed == 1
    stamped = (
        await db_session.scalars(select(Ban).where(Ban.chain_tx.is_not(None)))
    ).all()
    assert len(stamped) == 1


@pytest.mark.asyncio
async def test_reconcile_noop_when_writes_unavailable(db_session: AsyncSession) -> None:
    """Unconfigured chain: sweep does nothing."""
    db_session.add(_ban("8b"))
    await db_session.commit()

    chain = MagicMock()
    chain.writes_available = False
    chain.record_ban = AsyncMock()

    pushed = await reconcile_chain_writes(db_session, chain)

    assert pushed == 0
    chain.record_ban.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_job_runs_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scheduled job wires a session into the reconciliation sweep."""
    from singulr.bot.handlers import run_chain_reconcile_job

    sweep = AsyncMock(return_value=0)
    monkeypatch.setattr("singulr.bot.handlers.reconcile_chain_writes", sweep)

    context = MagicMock()
    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session = AsyncMock()
        session_local.return_value.__aenter__ = AsyncMock(return_value=session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await run_chain_reconcile_job(context)

    sweep.assert_awaited_once()
