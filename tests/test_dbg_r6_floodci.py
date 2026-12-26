"""The app's database must be usable in a test whatever an earlier test's event loop did to it.

pytest gives each test its own loop, while the app's in-memory database is one connection for the
whole process. Its lock stays bound to the first loop in which a query had to wait for it, and in
any later loop a query that has to wait raises. A join request then gets no link, which looked
like one chat's flood delaying another. Whether two queries meet depends on thread timing.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from singulr import db


async def _a_query_waits_for_the_connection() -> object:
    """Hold the connection's lock while a query arrives, so that the meeting is certain.

    Returns the connection the queries ran on.
    """
    async with db.engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
        connection = (await conn.get_raw_connection()).dbapi_connection
        # SQLAlchemy 2.1 has this lock; 2.0 has none on SQLite.
        lock = getattr(connection, "_execute_mutex", None)
        if lock is not None:
            async with lock:
                query = asyncio.create_task(conn.execute(text("SELECT 1")))
                while not lock._waiters and not query.done():
                    await asyncio.sleep(0)
            await query
    return connection


@pytest.fixture
def used_by_another_loop() -> object:
    """What an earlier test leaves behind, made here so the order of tests does not matter."""

    async def earlier_test() -> object:
        await db.engine.dispose()  # whatever ran before this test must not fail it here
        return await _a_query_waits_for_the_connection()

    with ThreadPoolExecutor(max_workers=1) as thread:
        return thread.submit(asyncio.run, earlier_test()).result()


# The order of the two fixtures matters: the database is used before `app_db` is set up.
async def test_app_db_is_usable_after_another_loop_used_it(used_by_another_loop, app_db) -> None:
    assert await _a_query_waits_for_the_connection() is not used_by_another_loop
