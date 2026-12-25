"""Round 2, join flow: unprotected chats, leftover held records and requests that are gone."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from telegram.error import BadRequest

from singulr.bot.handlers import apply_verification_decision, on_join_request
from singulr.config import VERIFICATION_SENTENCE, get_settings
from singulr.db import Base, SessionLocal, engine
from singulr.main import app as web
from singulr.models import ChatRole, Profile, VerificationToken
from singulr.services.tokens import create_token
from singulr.services.waiting import waiting_people
from tests.test_join_request_admission import _mock_app
from tests.verify_helpers import challenge_proof_for, drain_alerts

CHAT = -1001234567890
OTHER = -1002222222222
USER = 5001


@pytest_asyncio.fixture
async def file_db(tmp_path: Path) -> AsyncGenerator[None, None]:
    """A file database, so the request's sessions do not share one connection."""
    other = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'j.db').as_posix()}")
    async with other.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SessionLocal.configure(bind=other)
    yield
    SessionLocal.configure(bind=engine)
    await other.dispose()


def _held(chat_id: int, device_type: str, status: str) -> Profile:
    return Profile(
        telegram_user_id=USER,
        channel_id=chat_id,
        device_type=device_type,
        status=status,
        keystroke_profile={},
        fingerprint_hash=f"fp-{device_type}-{chat_id}",
    )


async def _add(*rows) -> None:
    async with SessionLocal() as session:
        session.add_all(rows)
        await session.commit()


async def _statuses() -> list[tuple[str, str]]:
    async with SessionLocal() as session:
        rows = (await session.scalars(select(Profile).order_by(Profile.id))).all()
    return [(row.device_type, row.status) for row in rows]


async def _waiting() -> list[tuple[int, str]]:
    async with SessionLocal() as session:
        return [(w.user_id, w.kind) for w in await waiting_people(session, [CHAT])]


def _sent(app: MagicMock) -> list[tuple[int, str]]:
    return [
        (call.kwargs.get("chat_id"), call.kwargs.get("text") or "")
        for call in app.bot.send_message.await_args_list
    ]


def _bot_app() -> MagicMock:
    app = _mock_app()
    app.bot.send_message = AsyncMock()
    app.bot.get_chat.return_value.title = "Harbor"
    return app


# --- a join request counts only in a protected chat ------------------------------


async def _ask_to_join(app: MagicMock, chat_id: int) -> None:
    request = MagicMock()
    request.chat.id = chat_id
    request.from_user.id = USER
    request.from_user.first_name = "Ann"
    request.from_user.last_name = None
    request.from_user.username = "ann"
    request.from_user.language_code = "en"
    request.date = None
    await on_join_request(MagicMock(chat_join_request=request), MagicMock(application=app))
    await drain_alerts()


async def _tokens() -> int:
    async with SessionLocal() as session:
        return len((await session.scalars(select(VerificationToken))).all())


@pytest.mark.parametrize("role", ["ops", "log", None], ids=["alerts", "log", "unregistered"])
async def test_a_request_for_an_unprotected_chat_is_left_alone(
    file_db: None, monkeypatch: pytest.MonkeyPatch, role: str | None
) -> None:
    monkeypatch.setenv("CHANNEL_ID", str(CHAT))
    get_settings.cache_clear()
    if role:
        await _add(ChatRole(chat_id=OTHER, role=role, title="Staff"))
    app = _bot_app()

    await _ask_to_join(app, OTHER)
    get_settings.cache_clear()

    assert _sent(app) == []
    assert await _tokens() == 0
    app.bot.approve_chat_join_request.assert_not_awaited()
    app.bot.decline_chat_join_request.assert_not_awaited()


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "configured"])
async def test_a_request_for_a_protected_chat_gets_a_link(
    file_db: None, monkeypatch: pytest.MonkeyPatch, registered: bool
) -> None:
    monkeypatch.setenv("CHANNEL_ID", "" if registered else str(CHAT))
    if registered:
        monkeypatch.delenv("CHANNEL_ID")
        await _add(ChatRole(chat_id=CHAT, role="channel", title="Harbor"))
    get_settings.cache_clear()
    app = _bot_app()

    await _ask_to_join(app, CHAT)
    get_settings.cache_clear()

    assert [chat for chat, text in _sent(app) if "/verify?token=" in text] == [USER]


# --- an admission ends the other held records ------------------------------------


async def test_an_admission_ends_the_held_record_of_another_device(file_db: None) -> None:
    await _add(
        _held(CHAT, "desktop", "held"),
        _held(CHAT, "mobile", "approved"),
        _held(OTHER, "desktop", "held"),
    )

    result = await apply_verification_decision(
        _bot_app(), decision="approve", telegram_user_id=USER, channel_id=CHAT
    )
    await drain_alerts()

    assert result == "approve"
    assert await _waiting() == []
    # The held check is not turned into a member's, and another chat's is untouched.
    assert await _statuses() == [
        ("desktop", "left"),
        ("mobile", "approved"),
        ("desktop", "held"),
    ]
