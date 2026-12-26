"""Round 4, verify flow: banned accounts and links, repeated alerts, an early channel owner."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from sqlalchemy import select
from telegram.error import Forbidden

from singulr.bot.handlers import on_verify_channel_callback, start_command
from singulr.config import get_settings
from singulr.copy.member import BANNED_DM, BANNED_IN_DM
from singulr.db import SessionLocal
from singulr.main import app as web
from singulr.models import Ban, ChatRole
from singulr.services.bans import record_ban
from singulr.services.tokens import create_token, validate_token
from singulr.services.waiting import waiting_people
from tests import test_dbg_r2_joinflow
from tests.test_dbg_r2_joinflow import (
    CHAT,
    OTHER,
    USER,
    _add,
    _ask_to_join,
    _bot_app,
    _sent,
    _tokens,
)
from tests.verify_helpers import drain_alerts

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


@pytest.mark.parametrize("command", ["start", "verify"])
async def test_a_banned_account_with_no_earlier_link_is_told(file_db: None, command: str) -> None:
    await _ban()
    app = _bot_app()
    update = _command()

    await start_command(update, SimpleNamespace(application=app, bot=app.bot))

    assert _replies(update) == [BANNED_IN_DM.format(chats="Harbor")]
    assert await _tokens() == 0


async def test_a_banned_account_tapping_an_old_chat_button_is_told(file_db: None) -> None:
    await _ban()
    app = _bot_app()
    query = SimpleNamespace(
        data=f"verifych_{CHAT}",
        from_user=_command().effective_user,
        message=_command().message,
        answer=AsyncMock(),
    )

    await on_verify_channel_callback(
        SimpleNamespace(callback_query=query), SimpleNamespace(application=app, bot=app.bot)
    )

    query.message.reply_text.assert_awaited_once_with(BANNED_DM)
    assert await _tokens() == 0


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


# --- one alert about a link that could not be sent -------------------------------


@pytest_asyncio.fixture
async def installed(file_db: None) -> None:
    await _add(ChatRole(chat_id=CHAT, role="channel", title="Harbor", assigned_by=INSTALLER))


def _blocked_app() -> MagicMock:
    """The joiner has blocked the bot; admins can be messaged."""
    app = _bot_app()

    async def send(*args, **kwargs):
        if kwargs.get("chat_id", args[0] if args else None) == USER:
            raise Forbidden("bot was blocked by the user")
        return MagicMock()

    app.bot.send_message = AsyncMock(side_effect=send)
    member = app.bot.get_chat_member.side_effect
    app.bot.get_chat_member.side_effect = lambda chat_id, user_id: (
        MagicMock(status="administrator")
        if user_id == INSTALLER
        else member(chat_id, user_id)
    )
    return app


def _cards(app: MagicMock) -> list[str]:
    return [text for chat, text in _sent(app) if chat == INSTALLER]


async def test_repeat_requests_raise_one_alert(installed: None) -> None:
    app = _blocked_app()

    # Five links, then the refusal for too many, which cannot be delivered either.
    for _ in range(8):
        await _ask_to_join(app, CHAT)

    assert len(_cards(app)) == 1
    async with SessionLocal() as session:
        (person,) = await waiting_people(session, [CHAT])
    assert person.announced  # so the reminder does not send it again


async def test_the_next_alert_counts_the_repeats(
    installed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from singulr.services import telegram_actions

    app = _blocked_app()
    for _ in range(3):
        await _ask_to_join(app, CHAT)
    real = telegram_actions.time.monotonic
    later = telegram_actions.LINK_NOT_SENT_ALERT_SECONDS + 1
    monkeypatch.setattr(telegram_actions.time, "monotonic", lambda: real() + later)

    await _ask_to_join(app, CHAT)

    first, second = _cards(app)
    assert "since the last alert" not in first
    assert "Requests since the last alert about them: 2" in second


async def test_an_alert_that_reached_nobody_is_tried_again(installed: None) -> None:
    app = _blocked_app()
    admins_can_be_messaged = app.bot.send_message
    app.bot.send_message = AsyncMock(side_effect=Forbidden("nobody can be messaged"))

    await _ask_to_join(app, CHAT)
    await drain_alerts()
    app.bot.send_message = admins_can_be_messaged
    await _ask_to_join(app, CHAT)

    assert len(_cards(app)) == 1


# --- an owner who added the bot before pressing Start ----------------------------


@pytest.mark.parametrize("other_community", [False, True], ids=["first", "shared"])
async def test_start_asks_the_pending_setup_question(
    file_db: None, monkeypatch: pytest.MonkeyPatch, other_community: bool
) -> None:
    monkeypatch.delenv("CHANNEL_ID")
    get_settings.cache_clear()
    await _add(
        ChatRole(
            chat_id=OTHER, role="pending", title="News", chat_type="channel", assigned_by=USER
        )
    )
    if other_community:
        await _add(ChatRole(chat_id=CHAT, role="channel", title="Harbor", assigned_by=1234))
    app = _bot_app()
    app.bot.get_me = AsyncMock(return_value=MagicMock(username="singulr_bot"))
    update = _command()

    await start_command(update, SimpleNamespace(application=app, bot=app.bot))
    await drain_alerts()

    (call,) = update.message.reply_text.await_args_list
    assert "News" in call.args[0]
    buttons = [
        button.callback_data
        for row in call.kwargs["reply_markup"].inline_keyboard
        for button in row
    ]
    assert f"chatsetup_channel_{OTHER}" in buttons


async def test_a_pending_owner_who_is_also_a_joiner_gets_both(file_db: None) -> None:
    await _add(
        ChatRole(
            chat_id=OTHER, role="pending", title="News", chat_type="channel", assigned_by=USER
        )
    )
    await _link()
    app = _bot_app()
    update = _command()

    await start_command(update, SimpleNamespace(application=app, bot=app.bot))

    question, link = _replies(update)
    assert "News" in question
    assert "token=" in link
