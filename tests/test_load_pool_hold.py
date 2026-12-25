"""Found by scripts/stress.py: a denied joiner needs two database connections at once.

The request keeps its own connection while the bot action opens another. With the default
pool (5 and 10 overflow) enough denials at the same moment leave every connection held by
a request that waits for a second one: all of them, and every other request, fail after
30 seconds with sqlalchemy.exc.TimeoutError. A pool of one shows it with one joiner.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from singulr.db import Base, SessionLocal, engine
from singulr.models import Ban
from singulr.services.hashing import hash_device_token, hash_fingerprint
from singulr.services.tokens import create_token

CHAT = -1001000000042
TOKEN = "a-banned-browser-token-0001"


async def _denied_precheck(tmp_path, monkeypatch, connections: int) -> dict:
    small = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'pool.db').as_posix()}",
        poolclass=AsyncAdaptedQueuePool, pool_size=connections, max_overflow=0, pool_timeout=1,
    )
    bot_app = MagicMock()
    bot_app.bot = AsyncMock()
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: bot_app)
    async with small.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SessionLocal.configure(bind=small)
    try:
        async with SessionLocal() as session:
            session.add(Ban(
                telegram_user_id=1, channel_id=CHAT, device_token_hash=hash_device_token(TOKEN),
                fingerprint_hash=hash_fingerprint("banned-visitor"),
            ))
            await session.commit()
            link = await create_token(session, 2, CHAT)
        from singulr.main import app

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/verify/precheck",
                json={"token": link, "visitor_id": "new-visitor", "device_token": TOKEN},
            )
        return response.json()
    finally:
        SessionLocal.configure(bind=engine)
        await small.dispose()


async def test_a_denial_works_with_two_connections(tmp_path, monkeypatch) -> None:
    body = await _denied_precheck(tmp_path, monkeypatch, connections=2)

    assert body == {"allowed": False, "reason": "unavailable"}


@pytest.mark.xfail(
    raises=PoolTimeoutError, strict=True,
    reason="the deny path holds the request's connection while the bot action takes another",
)
async def test_a_denial_holds_one_connection_at_a_time(tmp_path, monkeypatch) -> None:
    body = await _denied_precheck(tmp_path, monkeypatch, connections=1)

    assert body == {"allowed": False, "reason": "unavailable"}
