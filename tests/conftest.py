"""Shared pytest fixtures for async SQLAlchemy tests."""

from __future__ import annotations

import os
import sys
from collections.abc import AsyncGenerator, Callable, Iterator

# Before anything from `singulr` is imported: tests never load the developer's `.env` or database.
os.environ["SINGULR_ENV_FILE"] = ""
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
# Tests post precheck and submit back to back; the ones about the server's clock set it.
os.environ["MIN_VERIFY_ELAPSED_MS"] = "0"

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from singulr.config import get_settings
from singulr.db import Base, get_session
from singulr import models  # noqa: F401
from singulr.services.rate_limit import reset_verify_limiter
from singulr.services.join_velocity import reset_join_velocity_tracker
from singulr.services.telegram_actions import reset_private_alert_limits

# Autouse in every test: it fails one that calls outside during a database write.
from tests.outside_calls import outside_calls  # noqa: F401


@pytest.fixture(autouse=True)
def _clear_private_alert_limits() -> None:
    """Isolate the private alert limit between tests."""
    reset_private_alert_limits()


@pytest.fixture(autouse=True)
def _clear_verify_rate_limiters() -> None:
    """Isolate verify rate limiter state between tests."""
    reset_verify_limiter()
    reset_join_velocity_tracker()
    yield
    reset_verify_limiter()
    reset_join_velocity_tracker()


@pytest.fixture(autouse=True)
def _links_of_unregistered_chats_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most API tests make a link for a chat they never register, which no install does.

    The refusal of such a link is switched off for them; its own tests override this.
    """
    # Imported, not looked up: a test file run alone imports the module only inside its test.
    from singulr.api import verify

    async def protected(*_args: object) -> None:
        return None

    monkeypatch.setattr(verify, "_refuse_unprotected", protected)


def _reset_process_state() -> None:
    """Forget cached settings and what an earlier start of the app left behind."""
    get_settings.cache_clear()
    wizard = sys.modules.get("singulr.bot.security_wizard")
    if wizard is not None:
        wizard.forget_admins()
    # Looked up, not imported: importing the app configures logging.
    main = sys.modules.get("singulr.main")
    if main is not None:
        main._bot_app = None
        main._bot_start_failed = False
        main._app_started_at = None


@pytest.fixture(autouse=True)
def _isolate_process_state() -> Iterator[None]:
    """A test's environment and app start-up must not reach the next test."""
    _reset_process_state()
    yield
    _reset_process_state()


@pytest_asyncio.fixture
async def db_session()-> AsyncGenerator[AsyncSession, None]:
    """In-memory SQLite session with fresh schema per test."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    await engine.dispose()


@pytest_asyncio.fixture
async def app_db() -> AsyncGenerator[None, None]:
    """Fresh schema on the app's own engine, for code that opens its own sessions."""
    from singulr.db import engine

    # The in-memory database is one connection for the whole process, and its lock stays bound to
    # an earlier test's event loop, where a later query that has to wait raises.
    await engine.dispose()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def make_get_session_override(session: AsyncSession) -> Callable[[], AsyncGenerator[AsyncSession, None]]:
    """Build a FastAPI dependency override that yields the given test session."""

    async def override_get_session() -> AsyncGenerator[AsyncSession, None]:
        yield session

    return override_get_session


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession) -> AsyncGenerator[httpx.AsyncClient, None]:
    """httpx client against FastAPI app with in-memory DB session."""
    from singulr.main import app

    app.dependency_overrides[get_session] = make_get_session_override(db_session)
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()
