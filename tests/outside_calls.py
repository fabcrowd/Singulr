"""Notice an outside call that starts while the database is being written.

A chain or name-check call can take seconds, and SQLite has one write lock for the whole
app. Violations are recorded, not raised: the code under test catches broad exceptions.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Iterator

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from singulr.services.blockchain import ChainClient
from singulr.services.social_profile import CompositeSocialProfileProvider

CHAIN_CALLS = (
    "is_banned",
    "get_reputation",
    "get_ban_history",
    "has_active_record",
    "register_fingerprint",
    "record_ban",
    "overturn_ban",
)
_WRITE_STATEMENTS = ("INSERT", "UPDATE", "DELETE", "REPLACE")


def _task() -> object:
    """Who is running: another task's write is not held by this caller."""
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


class OutsideCallGuard:
    """What was written and not yet committed, and the calls that started meanwhile."""

    def __init__(self) -> None:
        self.violations: list[str] = []
        self._writes: dict[int, object] = {}
        self._sessions: weakref.WeakKeyDictionary[Session, object] = weakref.WeakKeyDictionary()

    def check(self, call: str) -> None:
        task = _task()
        if task in self._writes.values():
            self.violations.append(f"{call}: a write transaction is open")
        elif any(
            session.new or session.deleted or any(map(session.is_modified, session.dirty))
            for session, owner in list(self._sessions.items())
            if owner is task
        ):
            self.violations.append(f"{call}: the session has pending writes")

    def taken(self) -> list[str]:
        """Hand over the violations, for a test that expects some."""
        found, self.violations = self.violations, []
        return found

    def _wrote(self, conn, cursor, statement, *_args) -> None:
        if statement.lstrip().upper().startswith(_WRITE_STATEMENTS):
            self._writes[id(conn.connection.dbapi_connection)] = _task()

    def _ended(self, conn) -> None:
        self._writes.pop(id(conn.connection.dbapi_connection), None)

    def _began(self, session, *_args) -> None:
        self._sessions[session] = _task()

    def listeners(self) -> list[tuple]:
        return [
            (Engine, "after_cursor_execute", self._wrote),
            (Engine, "commit", self._ended),
            (Engine, "rollback", self._ended),
            (Session, "after_transaction_create", self._began),
            (Session, "after_attach", self._began),
        ]


@pytest.fixture(autouse=True)
def outside_calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[OutsideCallGuard]:
    """Fail a test in which the chain or the name check is called during a database write.

    Covers the real chain client, ``AsyncMock`` stand-ins named like its methods, and the
    name-check providers. A hand-written fake chain is not seen.
    """
    guard = OutsideCallGuard()

    def watched(name: str, original):
        async def call(*args, **kwargs):
            guard.check(name)
            return await original(*args, **kwargs)

        return call

    for name in CHAIN_CALLS:
        monkeypatch.setattr(ChainClient, name, watched(name, getattr(ChainClient, name)))
    monkeypatch.setattr(
        CompositeSocialProfileProvider,
        "analyze",
        watched("name_check", CompositeSocialProfileProvider.analyze),
    )

    # Private to ``unittest.mock``, and the only place every awaited mock passes through.
    from unittest.mock import AsyncMock

    awaited = AsyncMock._execute_mock_call

    async def mocked(mock, /, *args, **kwargs):
        if mock._mock_name in CHAIN_CALLS:
            guard.check(mock._mock_name)
        return await awaited(mock, *args, **kwargs)

    monkeypatch.setattr(AsyncMock, "_execute_mock_call", mocked)

    listeners = guard.listeners()
    for target, identifier, listener in listeners:
        event.listen(target, identifier, listener)
    try:
        yield guard
    finally:
        for target, identifier, listener in listeners:
            event.remove(target, identifier, listener)
    assert not guard.violations, f"Outside calls during a database write: {guard.violations}"
