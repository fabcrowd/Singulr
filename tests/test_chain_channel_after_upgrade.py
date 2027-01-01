"""Registry records after a group upgrade, and bans whose fingerprint is only the account id."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from singulr import db as db_module
from singulr.db import SessionLocal
from singulr.domain.chain_mapping import channel_id_to_chain
from singulr.models import Ban
from singulr.services import bans as bans_mod
from singulr.services.chain_reconcile import RECONCILE_BATCH_LIMIT, reconcile_chain_writes
from singulr.services.chat_migration import forget_moves, move_chat
from singulr.services.hashing import hash_fingerprint
from singulr.services.matching import (
    _only_cleared_chain_entries,
    _own_registry_ids,
    check_known_bad,
)
from singulr.services.reinstatement import local_unban
from tests.test_dbg_r1_chain import (
    ACTIVE,
    FP,
    OVERTURNED,
    _client,
    _Registry,
    _share_bans_through,
)
from tests.test_registry_history import LIFTED_REASON, _policy

OLD = -5413716702
NEW = -1005900901301
NEWER = -1006000000001


@pytest_asyncio.fixture
async def session(app_db) -> AsyncGenerator[AsyncSession, None]:
    """A session on the app's own database, which `move_chat` writes to."""
    forget_moves()
    async with SessionLocal() as opened:
        yield opened
    forget_moves()


async def _ban(session: AsyncSession, chat: int, user: int = 5, fp: str = FP) -> Ban:
    ban = Ban(telegram_user_id=user, fingerprint_hash=fp, channel_id=chat, shared=True)
    session.add(ban)
    await session.commit()
    return ban


async def _written(session: AsyncSession, registry: _Registry, chat: int, **ban) -> Ban:
    row = await _ban(session, chat, **ban)
    await reconcile_chain_writes(session, _client(registry))
    registry.mine()
    return row


async def _upgrade(session: AsyncSession, old: int, new: int) -> None:
    await session.commit()
    await move_chat(old, new)
    session.expire_all()
    for row in await session.scalars(select(Ban)):
        await session.refresh(row)


async def test_unban_after_an_upgrade_overturns_the_old_record(session: AsyncSession) -> None:
    registry = _Registry()
    ban = await _written(session, registry, OLD)
    await _upgrade(session, OLD, NEW)

    await local_unban(session, _client(registry), ban_id=ban.id)
    registry.mine()

    assert registry.status_of(OLD) == [OVERTURNED]
    await session.refresh(ban)
    assert ban.channel_id == NEW
    assert not ban.chain_overturn_pending


async def test_the_sweep_sends_an_owed_overturn_for_the_old_record(
    session: AsyncSession,
) -> None:
    registry = _Registry()
    ban = await _written(session, registry, OLD)
    await _upgrade(session, OLD, NEW)
    registry.down = True
    await local_unban(session, _client(registry), ban_id=ban.id)
    registry.down = False

    await reconcile_chain_writes(session, _client(registry))
    registry.mine()

    assert registry.status_of(OLD) == [OVERTURNED]
    await session.refresh(ban)
    assert not ban.chain_overturn_pending


async def test_ban_again_while_owed_keeps_the_old_record(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _Registry()
    client = _client(registry)
    _share_bans_through(client, monkeypatch)
    ban = await _written(session, registry, OLD)
    await _upgrade(session, OLD, NEW)
    registry.down = True
    await local_unban(session, client, ban_id=ban.id)
    registry.down = False
    await bans_mod.record_ban(
        session, telegram_user_id=5, channel_id=NEW, fingerprint_hash=FP, reason="again"
    )

    await reconcile_chain_writes(session, client)
    registry.mine()

    assert registry.status_of(OLD) == [ACTIVE]
    assert registry.status_of(NEW) == []
    await session.refresh(ban)
    assert (ban.chain_channel_id, ban.chain_overturn_pending) == (OLD, False)


async def test_a_ban_written_after_the_upgrade_is_overturned_under_the_new_id(
    session: AsyncSession,
) -> None:
    registry = _Registry()
    await _written(session, registry, OLD, user=6, fp="0x" + "ee" * 32)
    await _upgrade(session, OLD, NEW)
    ban = await _written(session, registry, NEW)

    await local_unban(session, _client(registry), ban_id=ban.id)
    registry.mine()

    assert registry.status_of(NEW) == [OVERTURNED]
    await session.refresh(ban)
    assert ban.chain_channel_id is None


async def test_two_upgrades_keep_the_first_id(session: AsyncSession) -> None:
    registry = _Registry()
    ban = await _written(session, registry, OLD)
    await _upgrade(session, OLD, NEW)
    await _upgrade(session, NEW, NEWER)
    assert ban.chain_channel_id == OLD

    await local_unban(session, _client(registry), ban_id=ban.id)
    registry.mine()

    assert registry.status_of(OLD) == [OVERTURNED]


async def test_a_record_moved_to_a_sibling_keeps_its_id(session: AsyncSession) -> None:
    registry = _Registry()
    first = await _written(session, registry, OLD)
    second = await _ban(session, OLD, user=6)
    await _upgrade(session, OLD, NEW)

    await local_unban(session, _client(registry), ban_id=first.id)
    await session.refresh(second)
    await session.refresh(first)
    assert (second.chain_channel_id, first.chain_channel_id) == (OLD, None)

    await local_unban(session, _client(registry), ban_id=second.id)
    registry.mine()
    assert registry.status_of(OLD) == [OVERTURNED]


@pytest.mark.parametrize("by_sweep", [False, True])
async def test_ban_again_after_an_overturn_writes_under_the_current_id(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, by_sweep: bool
) -> None:
    registry = _Registry()
    client = _client(registry)
    _share_bans_through(client, monkeypatch)
    ban = await _written(session, registry, OLD)
    await _upgrade(session, OLD, NEW)
    await local_unban(session, client, ban_id=ban.id)
    registry.mine()
    await session.refresh(ban)
    assert ban.chain_channel_id == OLD

    if by_sweep:
        ban.status, ban.chain_tx = "active", None
        await session.commit()
        await reconcile_chain_writes(session, client)
    else:
        await bans_mod.record_ban(
            session, telegram_user_id=5, channel_id=NEW, fingerprint_hash=FP, reason="again"
        )
    registry.mine()

    assert registry.status_of(NEW) == [ACTIVE]
    await session.refresh(ban)
    assert ban.chain_channel_id is None


async def test_a_cleared_record_under_the_old_id_counts_as_this_chats(
    session: AsyncSession,
) -> None:
    ban = await _written(session, _Registry(), OLD)
    await _upgrade(session, OLD, NEW)

    class _Chain:
        async def get_reputation(self, fingerprint_hash):
            return {"score": 1, "active_bans": 1}

        async def get_ban_history(self, fingerprint_hash):
            return [{"status": "active", "channel_id": channel_id_to_chain(OLD)}]

    assert await _only_cleared_chain_entries(session, _Chain(), FP, [ban.id])


async def test_the_migration_adds_the_column(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    current = db_module.engine
    old = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'old.db').as_posix()}")
    async with old.begin() as conn:
        await conn.run_sync(db_module.Base.metadata.create_all)
        await conn.execute(text("ALTER TABLE bans DROP COLUMN chain_channel_id"))
    monkeypatch.setattr(db_module, "engine", old)
    db_module.SessionLocal.configure(bind=old)
    try:
        await db_module.init_db()
        await db_module.init_db()
        async with old.connect() as conn:
            rows = (await conn.execute(text("PRAGMA table_info(bans)"))).fetchall()
        assert "chain_channel_id" in {row[1] for row in rows}
    finally:
        db_module.SessionLocal.configure(bind=current)
        await old.dispose()


async def _former_ids(session: AsyncSession) -> list[tuple[int, int]]:
    rows = await session.execute(
        text("SELECT former_id, channel_id FROM chat_former_ids ORDER BY former_id DESC")
    )
    return [tuple(row) for row in rows]


@pytest.mark.parametrize("written_again", [True, False], ids=["written_again", "not_written"])
async def test_a_chats_old_entry_stays_its_own_after_a_new_ban(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, written_again: bool
) -> None:
    registry = _Registry()
    client = _client(registry)
    client._configured = True  # or `get_ban_history` answers nothing
    client.is_banned = AsyncMock(return_value=False)
    client.get_reputation = AsyncMock(return_value={"score": 0, "active_bans": 0})
    _share_bans_through(client, monkeypatch)

    async def ban_in(chat: int) -> Ban:
        await bans_mod.record_ban(
            session, telegram_user_id=5, channel_id=chat, fingerprint_hash=FP
        )
        registry.mine()
        return await session.scalar(select(Ban))

    async def lift(ban: Ban) -> None:
        await local_unban(session, client, ban_id=ban.id)
        registry.mine()

    async def joined():
        return await check_known_bad(
            session,
            client,
            telegram_user_id=555,
            fingerprint_hash=FP,
            ip_hash=None,
            channel_id=NEW,
            policy=_policy(),
        )

    ban = await ban_in(OLD)
    await _upgrade(session, OLD, NEW)
    await lift(ban)
    if not written_again:
        monkeypatch.setattr(bans_mod, "should_contribute_to_network", lambda *a: False)
    ban = await ban_in(NEW)

    assert registry.status_of(OLD) == [OVERTURNED]
    assert registry.status_of(NEW) == ([ACTIVE] if written_again else [])
    assert channel_id_to_chain(OLD) in await _own_registry_ids(session, NEW)

    for _ in ("banned again", "lifted again"):
        result = await joined()
        assert not [f for f in result.risk_factors if f.startswith("registry_history:")]
        assert result.reason != LIFTED_REASON
        await lift(ban)


async def test_two_upgrades_keep_both_former_ids(session: AsyncSession) -> None:
    await _upgrade(session, OLD, NEW)
    await _upgrade(session, NEW, NEWER)

    assert await _former_ids(session) == [(OLD, NEWER), (NEW, NEWER)]
    assert await _own_registry_ids(session, NEWER) == {
        channel_id_to_chain(chat) for chat in (OLD, NEW, NEWER)
    }


async def test_a_move_reported_twice_stores_one_former_id(session: AsyncSession) -> None:
    await _upgrade(session, OLD, NEW)
    await _upgrade(session, OLD, NEW)

    assert await _former_ids(session) == [(OLD, NEW)]


async def test_an_existing_database_gets_the_former_ids_table(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = db_module.engine
    old = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'old.db').as_posix()}")
    async with old.begin() as conn:
        await conn.run_sync(db_module.Base.metadata.create_all)
        await conn.execute(text("DROP TABLE chat_former_ids"))
    monkeypatch.setattr(db_module, "engine", old)
    db_module.SessionLocal.configure(bind=old)
    try:
        await db_module.init_db()
        await db_module.init_db()
        async with old.connect() as conn:
            rows = (await conn.execute(text("PRAGMA table_info(chat_former_ids)"))).fetchall()
        assert {row[1] for row in rows} == {"former_id", "channel_id"}
    finally:
        db_module.SessionLocal.configure(bind=current)
        await old.dispose()


def _upgrade_during_the_write(client) -> None:
    write = client.record_ban

    async def record_ban(*args, **kwargs):
        result = await write(*args, **kwargs)
        await move_chat(OLD, NEW)
        return result

    client.record_ban = record_ban


async def _assert_lifting_overturns_the_old_record(
    session: AsyncSession, registry: _Registry
) -> None:
    registry.mine()
    ban = await session.scalar(select(Ban))
    await session.refresh(ban)
    assert (ban.channel_id, ban.chain_channel_id) == (NEW, OLD)

    await local_unban(session, _client(registry), ban_id=ban.id)
    registry.mine()

    assert registry.status_of(OLD) == [OVERTURNED]


async def test_an_upgrade_during_the_write_of_a_new_ban_keeps_the_old_id(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _Registry()
    client = _client(registry)
    _upgrade_during_the_write(client)
    _share_bans_through(client, monkeypatch)

    await bans_mod.record_ban(session, telegram_user_id=5, channel_id=OLD, fingerprint_hash=FP)

    await _assert_lifting_overturns_the_old_record(session, registry)


async def test_an_upgrade_during_the_sweeps_write_keeps_the_old_id(
    session: AsyncSession,
) -> None:
    registry = _Registry()
    client = _client(registry)
    _upgrade_during_the_write(client)
    await _ban(session, OLD)

    assert await reconcile_chain_writes(session, client) == 1

    await _assert_lifting_overturns_the_old_record(session, registry)


def _stand_in(user: int) -> str:
    return hash_fingerprint(str(user))


async def test_a_stand_in_ban_is_not_written_when_made(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _Registry()
    _share_bans_through(_client(registry), monkeypatch)

    await bans_mod.record_ban(session, telegram_user_id=7, channel_id=OLD)
    await bans_mod.record_ban(session, telegram_user_id=5, channel_id=OLD, fingerprint_hash=FP)
    registry.mine()

    assert len(registry.records) == 1
    rows = {b.telegram_user_id: b for b in await session.scalars(select(Ban))}
    assert rows[7].fingerprint_hash == _stand_in(7)
    assert (rows[7].chain_tx, rows[7].shared) == (None, True)
    assert rows[5].chain_tx


async def test_the_sweep_skips_stand_ins_and_they_do_not_fill_the_batch(
    session: AsyncSession,
) -> None:
    registry = _Registry()
    users = range(100, 100 + RECONCILE_BATCH_LIMIT + 5)
    for user in users:
        await _ban(session, OLD, user=user, fp=_stand_in(user))
    real = await _ban(session, OLD)

    assert await reconcile_chain_writes(session, _client(registry)) == 1
    registry.mine()

    assert len(registry.records) == 1
    await session.refresh(real)
    assert real.chain_tx
