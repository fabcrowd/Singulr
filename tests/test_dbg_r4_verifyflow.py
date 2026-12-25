"""Round 4, verify flow: banned accounts and links, repeated alerts, an early channel owner."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import select

from singulr.bot.handlers import start_command
from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.main import app as web
from singulr.models import Ban
from singulr.services.bans import record_ban
from singulr.services.tokens import create_token, validate_token
from tests import test_dbg_r2_joinflow
from tests.test_dbg_r2_joinflow import (
    CHAT,
    OTHER,
    USER,
    _ask_to_join,
    _bot_app,
    _sent,
    _tokens,
)

INSTALLER = 42
VICTIM_DEVICE = "victim-device-token-0001"
file_db = test_dbg_r2_joinflow.file_db


@pytest.fixture(autouse=True)
def _protected_chat(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_ID", str(CHAT))
    monkeypatch.setenv("ADMIN_TELEGRAM_ID", str(INSTALLER))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _command(user_id: int = USER) -> SimpleNamespace:
    message = MagicMock()
    message.reply_text = AsyncMock()
    user = SimpleNamespace(
        id=user_id, username="ann", first_name="Ann", last_name=None, language_code="en"
    )
    return SimpleNamespace(effective_user=user, message=message)


def _replies(update: SimpleNamespace) -> list[str]:
    return [call.args[0] for call in update.message.reply_text.await_args_list]


async def _ban(user_id: int = USER, channel_id: int = CHAT) -> None:
    async with SessionLocal() as session:
        await record_ban(session, telegram_user_id=user_id, channel_id=channel_id)


async def _link(user_id: int = USER, chat_id: int = CHAT) -> str:
    async with SessionLocal() as session:
        return await create_token(session, user_id, chat_id)


async def _usable(token: str) -> bool:
    async with SessionLocal() as session:
        return await validate_token(session, token) is not None


# --- a banned account gets no link, and holds none -------------------------------


@pytest.mark.parametrize("command", ["start", "verify"])
async def test_a_banned_account_gets_no_link(file_db: None, command: str) -> None:
    await _link()
    await _ban()
    app = _bot_app()
    update = _command()

    await start_command(update, SimpleNamespace(application=app, bot=app.bot))

    (reply,) = _replies(update)
    assert "token=" not in reply
    assert "banned" in reply and "/appeal" in reply
    assert await _tokens() == 1


async def test_a_banned_account_asking_to_join_is_told(file_db: None) -> None:
    await _ban()
    app = _bot_app()

    await _ask_to_join(app, CHAT)

    ((chat, text),) = _sent(app)
    assert chat == USER
    assert "banned" in text and "/appeal" in text
    assert await _tokens() == 0
    app.bot.decline_chat_join_request.assert_awaited_once()


async def test_a_ban_stops_the_links_already_sent(
    file_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _bot_app()
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: app)
    token = await _link()
    await _ban()

    transport = ASGITransport(app=web, client=("203.0.113.50", 1000))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/verify/precheck",
            json={"token": token, "visitor_id": "victim", "device_token": VICTIM_DEVICE},
        )

    assert response.status_code == 410
    async with SessionLocal() as session:
        assert len((await session.scalars(select(Ban))).all()) == 1


async def test_a_chat_ban_leaves_the_link_of_another_chat(file_db: None) -> None:
    here, there = await _link(), await _link(chat_id=OTHER)

    await _ban()

    assert not await _usable(here)
    assert await _usable(there)


async def test_an_operator_ban_stops_every_link(file_db: None) -> None:
    here, there = await _link(), await _link(chat_id=OTHER)
    someone_else = await _link(user_id=USER + 1)

    await _ban(channel_id=0)

    assert not await _usable(here)
    assert not await _usable(there)
    assert await _usable(someone_else)
