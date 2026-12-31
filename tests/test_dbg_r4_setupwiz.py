"""Round 4 findings in /setup, the support chats and the /security wizard."""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from telegram import Update
from telegram.error import BadRequest, TimedOut
from telegram.request import HTTPXRequest
from test_dbg_r2_wizard import ADMIN, ALPHA, _Bot, _row, bot  # noqa: F401

from singulr.bot import chat_setup, handlers
from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.models import ChannelSecuritySettings, ChatRole

pytestmark = pytest.mark.asyncio

OWNER = 4242
CHANNEL, CHANNEL_2, STAFF, LOGCH = -1001, -1004, -1002, -1003


def _fake_bot(admin_of: set[int], post_error: Exception | None = None) -> MagicMock:
    fake = MagicMock()
    fake.id = 1
    fake.sent = []

    async def get_chat_member(chat_id, user_id):
        if user_id == 1:
            return MagicMock(status="administrator", can_invite_users=True, can_post_messages=False)
        return MagicMock(status="administrator" if chat_id in admin_of else "member")

    async def send_message(chat_id, text, **kwargs):
        if chat_id != OWNER and post_error is not None:
            raise post_error
        fake.sent.append((chat_id, text))

    fake.get_chat_member = get_chat_member
    fake.get_chat_administrators = AsyncMock(return_value=[])
    fake.send_message = send_message
    fake.get_me = AsyncMock(return_value=MagicMock(id=1, username="singulr_bot"))
    return fake


async def _add(*rows: ChatRole) -> None:
    async with SessionLocal() as session:
        session.add_all(rows)
        await session.commit()


def _channel(chat_id: int = CHANNEL, title: str = "News") -> ChatRole:
    return ChatRole(
        chat_id=chat_id, role="channel", title=title, chat_type="channel", assigned_by=OWNER
    )


def _pending(chat_id: int, title: str, chat_type: str) -> ChatRole:
    return ChatRole(
        chat_id=chat_id, role="pending", title=title, chat_type=chat_type, assigned_by=OWNER
    )


async def _tap(handler, data: str, fake: MagicMock) -> str:
    query = MagicMock(data=data)
    query.answer = AsyncMock()
    query.from_user.id = OWNER
    query.get_bot.return_value = fake
    query.message.chat.type = "private"
    query.message.reply_text = AsyncMock()
    await handler(MagicMock(callback_query=query), MagicMock(bot=fake))
    return "\n".join(c.args[0] for c in query.message.reply_text.await_args_list)


# role-new-admin:0


async def test_a_pending_chat_the_sender_does_not_administer_keeps_the_dashboard(app_db):
    await _add(_channel(), _pending(STAFF, "Staff", "supergroup"))
    fake = _fake_bot(admin_of={CHANNEL})
    message = MagicMock()
    message.reply_text = AsyncMock()
    update = MagicMock(message=message)
    update.effective_chat.type = "private"
    update.effective_user.id = OWNER

    await chat_setup.setup_command(update, MagicMock(bot=fake))

    replies = [c.args[0] if c.args else c.kwargs["text"] for c in message.reply_text.await_args_list]
    assert any('"Staff"' in text for text in replies)
    assert "I am an administrator" in replies[0] and "both chats" in replies[0]
    assert not message.reply_text.await_args_list[0].kwargs.get("reply_markup")
    assert any("Alerts: to you in private" in text for text in replies), replies


# role-new-admin:1


@pytest.mark.parametrize("pick", [False, True], ids=["role_button", "channel_pick"])
@pytest.mark.parametrize("role", ["log", "ops"])
async def test_a_chat_the_bot_cannot_post_in_is_not_attached(app_db, role, pick):
    chat_type = "channel" if role == "log" else "supergroup"
    await _add(_channel(), _pending(LOGCH, "Records", chat_type))
    if pick:
        await _add(_channel(CHANNEL_2, "Other"))
    fake = _fake_bot(
        admin_of={CHANNEL, CHANNEL_2, LOGCH},
        post_error=BadRequest("Need administrator rights in the channel chat"),
    )

    if pick:
        data = f"chatattach_{role}_{LOGCH}_{CHANNEL}"
        told = await _tap(chat_setup.on_chat_attach_callback, data, fake)
    else:
        data = f"chatsetup_{role}_{LOGCH}"
        told = await _tap(chat_setup.on_chat_setup_callback, data, fake)

    async with SessionLocal() as session:
        row = await session.get(ChatRole, LOGCH)
    assert (row.role, row.attached_channel_id) == ("pending", None), told
    assert ("Post Messages" if chat_type == "channel" else "send messages") in told


async def test_a_post_telegram_did_not_answer_asks_for_another_tap(app_db):
    await _add(_channel(), _pending(LOGCH, "Records", "channel"))
    fake = _fake_bot(admin_of={CHANNEL, LOGCH}, post_error=TimedOut())

    told = await _tap(chat_setup.on_chat_setup_callback, f"chatsetup_log_{LOGCH}", fake)

    async with SessionLocal() as session:
        row = await session.get(ChatRole, LOGCH)
    assert row.role == "pending", told
    assert "Tap the button again" in told
    assert "Post Messages" not in told


async def test_an_accepted_log_chat_has_received_a_post(app_db):
    await _add(_channel(), _pending(LOGCH, "Records", "channel"))
    fake = _fake_bot(admin_of={CHANNEL, LOGCH})

    told = await _tap(chat_setup.on_chat_setup_callback, f"chatsetup_log_{LOGCH}", fake)

    assert "Records is now the log chat for News." in told
    assert [chat_id for chat_id, _ in fake.sent] == [LOGCH]


# role-new-admin:3

GROUP, STRANGER = -1005, 99


class _GroupBot(_Bot):
    """ADMIN administers the group; STRANGER does not."""

    def __init__(self) -> None:
        super().__init__()
        self.group_texts: list[str] = []
        self.private = []

    async def request(self, url, request_data):
        name = url.rsplit("/", 1)[1]
        params = request_data.parameters if request_data else {}
        if name == "getChatAdministrators":
            user = {"id": ADMIN, "is_bot": False, "first_name": "a"}
            result = [{"status": "creator", "user": user, "is_anonymous": False}]
            return 200, json.dumps({"ok": True, "result": result}).encode()
        if name == "sendMessage" and int(params["chat_id"]) == GROUP:
            self.group_texts.append(params["text"])
        elif name == "sendMessage":
            self.private.append(params)
        return await super().request(url, request_data)

    async def group_command(self, text: str, user_id: int) -> None:
        message = {
            "message_id": 1,
            "date": int(time.time()),
            "chat": {"id": GROUP, "type": "supergroup", "title": "G"},
            "from": {"id": user_id, "is_bot": False, "first_name": "a"},
            "text": text,
            "entities": [{"type": "bot_command", "offset": 0, "length": len(text)}],
        }
        await self.app.process_update(
            Update.de_json({"update_id": 1, "message": message}, self.app.bot)
        )


@pytest_asyncio.fixture
async def group_bot(app_db, monkeypatch: pytest.MonkeyPatch):
    fake = _GroupBot()

    async def do_request(_self, url, method, request_data=None, **_kwargs):
        return await fake.request(url, request_data)

    monkeypatch.setattr(HTTPXRequest, "do_request", do_request)
    monkeypatch.setenv("BOT_TOKEN", "123456:" + "A" * 35)
    get_settings.cache_clear()
    fake.app = handlers.build_bot_application()
    await fake.app.initialize()
    yield fake
    await fake.app.shutdown()
    get_settings.cache_clear()


@pytest.mark.parametrize("command", ["/setup", "/help", "/setup@bot"])
async def test_a_group_admin_is_pointed_to_the_private_chat(group_bot, command):
    await group_bot.group_command(command, ADMIN)

    assert len(group_bot.group_texts) == 1, group_bot.group_texts
    assert "private chat" in group_bot.group_texts[0]
    if command.startswith("/setup"):
        [dm] = group_bot.private
        assert int(dm["chat_id"]) == ADMIN
        assert f"chatsetup_channel_{GROUP}" in str(dm["reply_markup"])


async def test_group_setup_targets_only_that_install(group_bot):
    await _add(_channel(), _channel(GROUP, "Only this"))
    await group_bot.group_command("/setup", ADMIN)
    [dm] = group_bot.private
    assert "Only this" in dm["text"]
    assert f"setup_wizard_{GROUP}" in str(dm["reply_markup"])
    assert f"setup_link_{CHANNEL}" not in str(dm)
    assert "Only this" not in str(group_bot.group_texts)
    await group_bot.tap(f"setup_wizard_{GROUP}")
    assert "Step 1 of" in group_bot.sent[-1][1]


async def test_group_setup_for_linked_staff_requires_both_admin_roles(app_db):
    staff = _pending(STAFF, "Staff", "supergroup")
    staff.role, staff.attached_channel_id = "ops", CHANNEL
    await _add(staff, _channel(), _channel(CHANNEL_2, "Unrelated"))
    update = MagicMock()
    update.message.sender_chat = None
    update.message.reply_text = AsyncMock()
    update.effective_user.id = OWNER
    update.effective_chat.id, update.effective_chat.type = STAFF, "supergroup"
    fake = _fake_bot({STAFF})
    await chat_setup.setup_command(update, MagicMock(bot=fake))
    assert not fake.sent
    fake = _fake_bot({STAFF, CHANNEL})
    await chat_setup.setup_command(update, MagicMock(bot=fake))
    [(recipient, text)] = fake.sent
    assert recipient == OWNER and "News" in text and "Unrelated" not in text


@pytest.mark.parametrize("command", ["/setup", "/help"])
async def test_a_stranger_in_a_group_gets_no_answer(group_bot, command):
    await group_bot.group_command(command, STRANGER)

    assert group_bot.sent == []


# regress-r2b:0


async def test_start_over_keeps_the_saved_choices(bot):  # noqa: F811
    async with SessionLocal() as session:
        row = await session.get(ChannelSecuritySettings, ALPHA)
        row.instant_ban_categories = ["other"]
        row.social_external_api_enabled = True
        row.ai_pending_score_threshold = 90
        row.network_auto_reject_categories = ["scam"]
        await session.commit()
    question = await bot.security(ALPHA)
    path = ("sec_preset_strict", "sec_net_read", "sec_soc_done", "sec_auto_pending")
    for data in (*path, "sec_confirm_restart"):
        await bot.tap(data, question)
    assert (await _row(ALPHA)).security_preset == "balanced", "Start over saved something"

    for data in (*path, "sec_confirm_yes"):
        await bot.tap(data, question)

    after = await _row(ALPHA)
    assert after.security_preset == "strict"
    assert after.instant_ban_categories == ["other"]
    assert after.social_external_api_enabled is True
    assert after.ai_pending_score_threshold == 90
    assert after.network_auto_reject_categories == ["scam"]
