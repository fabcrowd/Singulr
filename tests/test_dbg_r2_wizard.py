"""Round 2 findings in the /security wizard, driven through the real application."""

from __future__ import annotations

import json
import time

import pytest
import pytest_asyncio
from telegram import Update
from telegram.request import HTTPXRequest

from singulr.bot import handlers
from singulr.bot.security_wizard import on_setup_policy_callback
from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.models import ChannelSecuritySettings, ChatRole
from singulr.services.channel_policy import upsert_channel_security_settings

ADMIN = 11
OTHER_ADMIN = 12
ALPHA = -1001111111111
BRAVO = -1002222222222


class _Bot:
    """The real application; every chat administrator check passes."""

    def __init__(self) -> None:
        self.app = None
        self.sent: list[tuple[int, str]] = []  # (message_id, text) of new messages
        self.edited: list[tuple[int, str]] = []
        self._next = 100

    async def request(self, url, request_data) -> tuple[int, bytes]:
        name = url.rsplit("/", 1)[1]
        params = request_data.parameters if request_data else {}
        if name == "getMe":
            result = {"id": 123456, "is_bot": True, "first_name": "b", "username": "bot"}
        elif name == "getChatMember":
            user = {"id": int(params["user_id"]), "is_bot": False, "first_name": "a"}
            result = {"status": "creator", "user": user, "is_anonymous": False}
        elif name == "sendMessage":
            self._next += 1
            self.sent.append((self._next, params["text"]))
            chat = {"id": params["chat_id"], "type": "private"}
            result = {"message_id": self._next, "date": 0, "chat": chat}
        else:
            if name == "editMessageText":
                self.edited.append((int(params["message_id"]), params["text"]))
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()

    async def tap(self, data: str, message_id: int = 1, user_id: int = ADMIN) -> None:
        query = {
            "id": "q",
            "from": {"id": user_id, "is_bot": False, "first_name": "a"},
            "chat_instance": "c",
            "data": data,
            "message": {
                "message_id": message_id,
                "date": int(time.time()),
                "chat": {"id": user_id, "type": "private"},
            },
        }
        update = Update.de_json({"update_id": 1, "callback_query": query}, self.app.bot)
        await self.app.process_update(update)

    async def command(self, text: str, user_id: int = ADMIN) -> None:
        message = {
            "message_id": 1,
            "date": int(time.time()),
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "is_bot": False, "first_name": "a"},
            "text": text,
            "entities": [{"type": "bot_command", "offset": 0, "length": len(text)}],
        }
        update = Update.de_json({"update_id": 1, "message": message}, self.app.bot)
        await self.app.process_update(update)

    async def security(self, channel_id: int, user_id: int = ADMIN) -> int:
        """/security for one chat; the id of the first question."""
        await self.command("/security", user_id)
        await self.tap(f"sec_chan_{channel_id}", user_id=user_id)
        return self.sent[-1][0]

    async def change_from_setup(self, step: int, channel_id: int) -> int:
        """A change button of /setup, handed to its handler; the id of the question."""
        query = {
            "id": "q",
            "from": {"id": ADMIN, "is_bot": False, "first_name": "a"},
            "chat_instance": "c",
            "data": f"setup_ed_{step}_{channel_id}",
            "message": {"message_id": 1, "date": 0, "chat": {"id": ADMIN, "type": "private"}},
        }
        update = Update.de_json({"update_id": 1, "callback_query": query}, self.app.bot)
        context = self.app.context_types.context.from_update(update, self.app)
        await on_setup_policy_callback(update, context)
        return self.sent[-1][0]


@pytest_asyncio.fixture
async def bot(app_db, monkeypatch: pytest.MonkeyPatch):
    fake = _Bot()

    async def do_request(_self, url, method, request_data=None, **_kwargs):
        return await fake.request(url, request_data)

    monkeypatch.setattr(HTTPXRequest, "do_request", do_request)
    monkeypatch.setenv("BOT_TOKEN", "123456:" + "A" * 35)
    get_settings.cache_clear()
    async with SessionLocal() as session:
        for channel_id, title in ((ALPHA, "Alpha"), (BRAVO, "Bravo")):
            session.add(ChatRole(chat_id=channel_id, role="channel", title=title))
            await upsert_channel_security_settings(
                session,
                channel_id=channel_id,
                preset="balanced",
                evasion_mode="high_only",
                admin_ops_chat_id=None,
            )
        await session.commit()
    fake.app = handlers.build_bot_application()
    await fake.app.initialize()
    yield fake
    await fake.app.shutdown()
    get_settings.cache_clear()


async def _row(channel_id: int) -> ChannelSecuritySettings:
    async with SessionLocal() as session:
        return await session.get(ChannelSecuritySettings, channel_id)


# flow-install:0


@pytest.mark.asyncio
@pytest.mark.parametrize("opened_by", ["security", "setup"])
async def test_a_tap_under_one_chats_question_never_changes_another_chat(
    bot: _Bot, opened_by: str
) -> None:
    async def open_level(channel_id: int) -> int:
        if opened_by == "security":
            return await bot.security(channel_id)
        return await bot.change_from_setup(1, channel_id)

    alpha = await open_level(ALPHA)
    bravo = await open_level(BRAVO)

    await bot.tap("sec_preset_open", alpha)

    assert "out of date" in bot.sent[-1][1]
    assert not [m for m, _ in bot.edited if m == alpha]

    # The newest question still works, and the last step says which chat it saves.
    await bot.tap("sec_preset_open", bravo)
    if opened_by == "security":
        for data in ("sec_net_read_write", "sec_soc_done", "sec_auto_pending"):
            await bot.tap(data, bravo)
    assert "Bravo" in bot.edited[-1][1]
    await bot.tap("sec_confirm_yes", bravo)
    assert (await _row(BRAVO)).security_preset == "open"
    assert (await _row(ALPHA)).security_preset == "balanced"


@pytest.mark.asyncio
async def test_start_over_keeps_the_same_question_live(bot: _Bot) -> None:
    question = await bot.security(ALPHA)
    for data in ("sec_preset_open", "sec_net_read", "sec_soc_done", "sec_auto_pending",
                 "sec_confirm_restart", "sec_preset_strict", "sec_net_read", "sec_soc_done",
                 "sec_confirm_yes"):
        await bot.tap(data, question)

    assert (await _row(ALPHA)).security_preset == "strict"


@pytest.mark.asyncio
@pytest.mark.parametrize("newest_is_at", ["another_change", "a_later_step"])
async def test_an_old_tap_is_out_of_date_at_whatever_step_the_newest_is(
    bot: _Bot, newest_is_at: str
) -> None:
    if newest_is_at == "another_change":
        alpha = await bot.change_from_setup(1, ALPHA)
        bravo = await bot.change_from_setup(2, BRAVO)
    else:
        alpha = await bot.security(ALPHA)
        bravo = await bot.security(BRAVO)
        await bot.tap("sec_preset_open", bravo)
    edits = len(bot.edited)

    await bot.tap("sec_preset_open", alpha)

    assert "out of date" in bot.sent[-1][1]
    assert len(bot.edited) == edits
    # The newest question is still where it was.
    await bot.tap("sec_net_read", bravo)
    if newest_is_at == "a_later_step":
        await bot.tap("sec_soc_done", bravo)
        await bot.tap("sec_auto_pending", bravo)
    await bot.tap("sec_confirm_yes", bravo)
    assert (await _row(BRAVO)).share_bans_to_network is False
    assert (await _row(ALPHA)).share_bans_to_network is True


@pytest.mark.asyncio
async def test_an_old_tap_after_the_newest_was_saved_says_the_session_expired(bot: _Bot) -> None:
    alpha = await bot.security(ALPHA)
    bravo = await bot.security(BRAVO)
    await _finish(bot, bravo, ("sec_preset_balanced", "sec_net_read"), ADMIN)

    await bot.tap("sec_preset_open", alpha)

    assert "session expired" in bot.sent[-1][1]
    assert (await _row(ALPHA)).security_preset == "balanced"


# memory-state:2


async def _finish(bot: _Bot, question: int, answers: tuple[str, ...], user_id: int) -> None:
    for data in (*answers, "sec_soc_done", "sec_auto_pending", "sec_confirm_yes"):
        await bot.tap(data, question, user_id)


@pytest.mark.asyncio
async def test_an_open_wizard_does_not_undo_a_newer_save(bot: _Bot) -> None:
    first = await bot.security(ALPHA)
    second = await bot.security(ALPHA, OTHER_ADMIN)
    await _finish(bot, second, ("sec_preset_balanced", "sec_net_read"), OTHER_ADMIN)
    assert (await _row(ALPHA)).share_bans_to_network is False

    await _finish(bot, first, ("sec_preset_strict", "sec_net_read_write"), ADMIN)

    row = await _row(ALPHA)
    assert row.share_bans_to_network is False
    assert row.security_preset == "balanced"
    assert "Nothing was saved" in bot.edited[-1][1]


@pytest.mark.asyncio
async def test_start_over_does_not_let_an_open_wizard_undo_a_newer_save(bot: _Bot) -> None:
    first = await bot.security(ALPHA)
    second = await bot.security(ALPHA, OTHER_ADMIN)
    await _finish(bot, second, ("sec_preset_balanced", "sec_net_read"), OTHER_ADMIN)

    for data in ("sec_preset_open", "sec_net_read", "sec_soc_done", "sec_auto_pending",
                 "sec_confirm_restart"):
        await bot.tap(data, first)
    await _finish(bot, first, ("sec_preset_strict", "sec_net_read_write"), ADMIN)

    row = await _row(ALPHA)
    assert (row.security_preset, row.share_bans_to_network) == ("balanced", False)
    assert "Nothing was saved" in bot.edited[-1][1]


@pytest.mark.asyncio
async def test_a_setup_change_left_open_does_not_undo_a_newer_save(bot: _Bot) -> None:
    level = await bot.change_from_setup(1, ALPHA)
    second = await bot.security(ALPHA, OTHER_ADMIN)
    await _finish(bot, second, ("sec_preset_balanced", "sec_net_read"), OTHER_ADMIN)

    await bot.tap("sec_preset_strict", level)
    await bot.tap("sec_confirm_yes", level)

    row = await _row(ALPHA)
    assert row.share_bans_to_network is False
    assert row.security_preset == "balanced"


@pytest.mark.asyncio
async def test_a_wizard_left_open_does_not_recreate_removed_settings(bot: _Bot) -> None:
    question = await bot.security(ALPHA)
    async with SessionLocal() as session:
        await session.delete(await session.get(ChannelSecuritySettings, ALPHA))
        await session.commit()

    await _finish(bot, question, ("sec_preset_strict", "sec_net_read"), ADMIN)

    assert await _row(ALPHA) is None
