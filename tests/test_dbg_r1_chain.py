"""Chain registry: lost overturns, guessed record indexes, and the database lock during reads."""

from __future__ import annotations

import random
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from singulr.config import VERIFICATION_SENTENCE
from singulr.db import Base, get_session
from singulr.domain.chain_mapping import channel_id_to_chain
from singulr.models import Ban, IPSession
from singulr.services import bans as bans_mod
from singulr.services.blockchain import ChainClient, ChainUnavailableError
from singulr.services.chain_reconcile import RECONCILE_BATCH_LIMIT, reconcile_chain_writes
from singulr.services.reinstatement import local_unban
from singulr.services.tokens import create_token, lookup_token
from singulr.services.verify_session import compute_challenge_proof

FP = "0x" + "cd" * 32
CHAT_A, CHAT_B = -100111, -100222
ACTIVE, OVERTURNED = 0, 1


class _Call:
    def __init__(self, value):
        self.call = lambda: value


class _Registry:
    """BanRegistry's history: a sent transaction changes nothing until ``mine``."""

    def __init__(self) -> None:
        self.records: list[list[int]] = []  # [channelId, status]
        self.pool: list = []
        self.down = False
        self.functions = self

    def banHistoryLength(self, fp):
        return _Call(len(self.records))

    def getBanRecord(self, fp, index):
        channel, status = self.records[index]
        return _Call((fp, 0, 0, status, channel, 0))

    def recordBan(self, fp, category, severity, channel):
        return lambda: self.records.append([channel, ACTIVE])

    def overturnBan(self, fp, index):
        def apply() -> None:
            self.records[index][1] = OVERTURNED

        def check() -> None:
            # The node refuses a call that would revert, such as one for a record not mined yet.
            if index >= len(self.records) or self.records[index][1] != ACTIVE:
                raise ValueError("execution reverted")

        apply.check = check
        return apply

    def send(self, fn) -> str:
        if self.down:
            raise ConnectionError("rpc down")
        getattr(fn, "check", lambda: None)()
        self.pool.append(fn)
        return f"0x{len(self.pool):064x}"

    def mine(self) -> None:
        for fn in self.pool:
            fn()
        self.pool = []

    def status_of(self, chat: int) -> list[int]:
        return [status for channel, status in self.records if channel == channel_id_to_chain(chat)]


def _client(registry: _Registry) -> ChainClient:
    client = ChainClient()
    client._contract, client._w3, client._account = registry, MagicMock(), MagicMock()
    client._send_transaction_sync = registry.send
    return client


async def _shared_bans(session: AsyncSession, *chats: int) -> list[Ban]:
    for chat in chats:
        session.add(Ban(telegram_user_id=5, fingerprint_hash=FP, channel_id=chat, shared=True))
    await session.commit()
    return list(await session.scalars(select(Ban).order_by(Ban.id)))


@pytest.mark.asyncio
async def test_failed_overturn_is_sent_again_by_the_sweep(db_session: AsyncSession) -> None:
    registry = _Registry()
    client = _client(registry)
    (ban,) = await _shared_bans(db_session, CHAT_A)
    await reconcile_chain_writes(db_session, client)
    registry.mine()

    registry.down = True
    await local_unban(db_session, client, ban_id=ban.id)
    registry.down = False
    await reconcile_chain_writes(db_session, client)
    registry.mine()

    assert registry.status_of(CHAT_A) == [OVERTURNED]
    # Once it has gone out it is not sent again.
    await reconcile_chain_writes(db_session, client)
    assert registry.pool == []


@pytest.mark.asyncio
async def test_ban_again_while_the_overturn_is_owed_keeps_the_chain_entry(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _Registry()
    client = _client(registry)
    monkeypatch.setattr(bans_mod, "_chain", client)
    monkeypatch.setattr(bans_mod, "should_contribute_to_network", lambda *a: True)
    (ban,) = await _shared_bans(db_session, CHAT_A)
    await reconcile_chain_writes(db_session, client)
    registry.mine()
    registry.down = True
    await local_unban(db_session, client, ban_id=ban.id)
    registry.down = False

    policy = MagicMock(share_bans_to_network=True)
    monkeypatch.setattr(
        bans_mod, "get_effective_channel_policy", AsyncMock(return_value=policy)
    )
    await bans_mod.record_ban(
        db_session, telegram_user_id=5, channel_id=CHAT_A, fingerprint_hash=FP, reason="again"
    )
    await reconcile_chain_writes(db_session, client)
    registry.mine()

    assert registry.status_of(CHAT_A) == [ACTIVE]


@pytest.mark.asyncio
async def test_unban_overturns_the_record_of_its_own_community(db_session: AsyncSession) -> None:
    """Both records go out before either is mined, so both were stored as index 0."""
    registry = _Registry()
    client = _client(registry)
    _, ban_b = await _shared_bans(db_session, CHAT_A, CHAT_B)
    await reconcile_chain_writes(db_session, client)
    registry.mine()

    await local_unban(db_session, client, ban_id=ban_b.id)
    registry.mine()

    assert registry.status_of(CHAT_A) == [ACTIVE]
    assert registry.status_of(CHAT_B) == [OVERTURNED]


@pytest.mark.asyncio
async def test_unban_before_the_record_is_mined_is_finished_later(
    db_session: AsyncSession,
) -> None:
    registry = _Registry()
    client = _client(registry)
    (ban,) = await _shared_bans(db_session, CHAT_A)
    await reconcile_chain_writes(db_session, client)

    await local_unban(db_session, client, ban_id=ban.id)
    registry.mine()
    await reconcile_chain_writes(db_session, client)
    registry.mine()

    assert registry.status_of(CHAT_A) == [OVERTURNED]


def _share_bans_through(client: ChainClient, monkeypatch: pytest.MonkeyPatch) -> None:
    policy = MagicMock(share_bans_to_network=True)
    monkeypatch.setattr(bans_mod, "_chain", client)
    monkeypatch.setattr(bans_mod, "should_contribute_to_network", lambda *a: True)
    monkeypatch.setattr(bans_mod, "get_effective_channel_policy", AsyncMock(return_value=policy))


async def _ban_again(session: AsyncSession) -> None:
    await bans_mod.record_ban(
        session, telegram_user_id=5, channel_id=CHAT_A, fingerprint_hash=FP, reason="again"
    )


@pytest.mark.asyncio
async def test_overturns_that_cannot_be_sent_do_not_hold_back_the_others(
    db_session: AsyncSession,
) -> None:
    class _PerDevice(_Registry):
        """Only FP has records: the other owed rows find none, however often they are tried."""

        def banHistoryLength(self, fp):
            return _Call(len(self.records) if fp == bytes.fromhex(FP[2:]) else 0)

    registry = _PerDevice()
    client = _client(registry)
    for n in range(RECONCILE_BATCH_LIMIT):
        db_session.add(
            Ban(
                telegram_user_id=100 + n,
                fingerprint_hash=f"0x{n + 1:064x}",
                channel_id=CHAT_A,
                shared=True,
                status="overturned",
                chain_tx="0xdead",
                chain_overturn_pending=True,
            )
        )
    await db_session.commit()
    ban = (await _shared_bans(db_session, CHAT_A))[-1]
    await reconcile_chain_writes(db_session, client)
    registry.mine()
    registry.down = True
    await local_unban(db_session, client, ban_id=ban.id)
    registry.down = False

    for _ in range(2):
        await reconcile_chain_writes(db_session, client)
        registry.mine()

    assert registry.status_of(CHAT_A) == [OVERTURNED]


@pytest.mark.asyncio
async def test_ban_again_after_an_overturn_that_only_seemed_to_fail_is_recorded_again(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The node took the transaction, then the reply was lost."""
    registry = _Registry()
    client = _client(registry)
    _share_bans_through(client, monkeypatch)
    (ban,) = await _shared_bans(db_session, CHAT_A)
    await reconcile_chain_writes(db_session, client)
    registry.mine()

    def send_then_time_out(fn) -> str:
        registry.send(fn)
        raise TimeoutError("no reply")

    client._send_transaction_sync = send_then_time_out
    await local_unban(db_session, client, ban_id=ban.id)
    registry.mine()
    client._send_transaction_sync = registry.send

    await _ban_again(db_session)
    await reconcile_chain_writes(db_session, client)
    registry.mine()

    assert registry.status_of(CHAT_A) == [OVERTURNED, ACTIVE]


@pytest.mark.asyncio
async def test_ban_again_is_not_settled_while_the_registry_cannot_be_read(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable registry is not an empty one: no second record for a standing one."""
    registry = _Registry()
    client = _client(registry)
    _share_bans_through(client, monkeypatch)
    (ban,) = await _shared_bans(db_session, CHAT_A)
    await reconcile_chain_writes(db_session, client)
    registry.mine()
    registry.down = True
    await local_unban(db_session, client, ban_id=ban.id)
    registry.down = False
    await _ban_again(db_session)

    readable = registry.banHistoryLength
    registry.banHistoryLength = MagicMock(side_effect=ConnectionError("rpc down"))
    await reconcile_chain_writes(db_session, client)
    registry.mine()
    registry.banHistoryLength = readable
    await reconcile_chain_writes(db_session, client)
    registry.mine()

    assert registry.status_of(CHAT_A) == [ACTIVE]


@pytest.mark.asyncio
async def test_unban_after_ban_again_leaves_nothing_owed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _Registry()
    client = _client(registry)
    _share_bans_through(client, monkeypatch)
    (ban,) = await _shared_bans(db_session, CHAT_A)
    await reconcile_chain_writes(db_session, client)
    registry.mine()
    registry.down = True
    await local_unban(db_session, client, ban_id=ban.id)
    registry.down = False
    await _ban_again(db_session)

    await local_unban(db_session, client, ban_id=ban.id)
    registry.mine()

    assert registry.status_of(CHAT_A) == [OVERTURNED]
    assert not (await db_session.get(Ban, ban.id)).chain_overturn_pending


@pytest.mark.asyncio
async def test_ban_again_while_the_sweep_sends_the_overturn_is_recorded_again(
    file_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _Registry()
    client = _client(registry)
    _share_bans_through(client, monkeypatch)
    async with file_db() as session:
        (ban,) = await _shared_bans(session, CHAT_A)
        await reconcile_chain_writes(session, client)
        registry.mine()
        registry.down = True
        await local_unban(session, client, ban_id=ban.id)
        registry.down = False

    send = client.overturn_ban

    async def ban_again_meanwhile(*args):
        tx = await send(*args)
        async with file_db() as other:
            await _ban_again(other)
        return tx

    client.overturn_ban = ban_again_meanwhile
    async with file_db() as session:
        await reconcile_chain_writes(session, client)
    registry.mine()
    client.overturn_ban = send
    async with file_db() as session:
        await reconcile_chain_writes(session, client)
    registry.mine()

    assert registry.status_of(CHAT_A) == [OVERTURNED, ACTIVE]


class _WritingChain:
    """A chain whose every read lets another request try to write to the database."""

    def __init__(self, sessions, *, down: bool = False) -> None:
        self._sessions = sessions
        self._down = down
        self.reads = 0
        self.locked = 0

    async def _other_write(self) -> None:
        self.reads += 1
        async with self._sessions() as other:
            other.add(IPSession(ip_hash="other", telegram_user_id=1, channel_id=1, action="opened"))
            try:
                await other.commit()
            except OperationalError:
                self.locked += 1
        if self._down:
            raise ChainUnavailableError("down")

    async def is_banned(self, fingerprint_hash):
        await self._other_write()
        return False

    async def get_reputation(self, fingerprint_hash):
        await self._other_write()
        return {"score": 0, "active_bans": 0}

    async def get_ban_history(self, fingerprint_hash):
        return []

    async def register_fingerprint(self, fingerprint_hash, channel_id):
        return None


@pytest.fixture
async def file_db(tmp_path) -> AsyncGenerator[async_sessionmaker, None]:
    """A SQLite file, so that a second connection meets the first one's write lock."""
    url = "sqlite+aiosqlite:///" + (tmp_path / "lock.db").as_posix()
    engine = create_async_engine(url, connect_args={"timeout": 0.2})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


def _keystrokes() -> list[dict]:
    rng = random.Random(1)
    at, events = 0.0, []
    for char in VERIFICATION_SENTENCE:
        gap = rng.uniform(60, 320)
        at += gap
        events.append({"key": char, "down": at, "up": at + rng.uniform(40, 120), "flight": gap})
    return events


async def _submit(file_db, chain, monkeypatch) -> tuple[dict, str]:
    from singulr.api import verify
    from singulr.main import app

    async def sessions():
        async with file_db() as session:
            yield session

    monkeypatch.setattr(verify, "_chain", chain)
    monkeypatch.setattr(verify, "_hand_off", AsyncMock(side_effect=lambda p, t: p["decision"]))
    app.dependency_overrides[get_session] = sessions
    try:
        async with file_db() as session:
            token = await create_token(session, 42, -1001)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            start = await client.post(
                "/api/verify/precheck", json={"token": token, "visitor_id": "visitor42"}
            )
            chain.reads = chain.locked = 0
            response = await client.post(
                "/api/verify/submit",
                json={
                    "token": token,
                    "visitor_id": "visitor42",
                    "device_type": "desktop",
                    "typed_text": VERIFICATION_SENTENCE,
                    "keystrokes": _keystrokes(),
                    "privacy_accepted": True,
                    "env_flags": {},
                    "challenge_proof": compute_challenge_proof(
                        start.json()["challenge_secret"], token=token, visitor_id="visitor42"
                    ),
                },
            )
    finally:
        app.dependency_overrides.clear()
    return response.json(), token


@pytest.mark.asyncio
async def test_submit_reads_the_chain_without_holding_the_database(
    file_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain = _WritingChain(file_db)

    body, token = await _submit(file_db, chain, monkeypatch)

    assert chain.reads == 2
    assert chain.locked == 0
    assert body == {"decision": "approve"}
    async with file_db() as session:
        assert (await lookup_token(session, token)).used


@pytest.mark.asyncio
async def test_submit_with_the_chain_down_still_holds_for_an_admin(
    file_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failed read is remembered, not repeated inside the write, and decides as before."""
    chain = _WritingChain(file_db, down=True)

    body, _ = await _submit(file_db, chain, monkeypatch)

    assert chain.reads == 1
    assert chain.locked == 0
    async with file_db() as session:
        actions = list(await session.scalars(select(IPSession.action)))
    assert body["decision"] in actions
