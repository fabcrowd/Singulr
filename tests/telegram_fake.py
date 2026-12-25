"""A built bot application whose Bot API calls are answered in-process."""

from __future__ import annotations

import json
import time

from telegram import Update
from telegram.request import HTTPXRequest

from singulr.bot import handlers
from singulr.config import get_settings

GROUP = -500
GROUP_ADMIN = 1
MEMBER = 7


class Calls(list):
    """(method, chat_id) of every Bot API call made."""

    def to(self, chat_id: int) -> list[str]:
        return [method for method, chat in self if chat == chat_id]


async def built_app(monkeypatch):
    """The real application with a fake transport. Returns (app, calls)."""
    calls = Calls()

    async def fake(_self, url, method, request_data=None, **_kwargs):
        name = url.rsplit("/", 1)[1]
        chat = (request_data.parameters if request_data else {}).get("chat_id")
        calls.append((name, chat))
        if name == "getMe":
            result = {"id": 123456, "is_bot": True, "first_name": "b", "username": "bot"}
        elif name == "getChatAdministrators":
            user = {"id": GROUP_ADMIN, "is_bot": False, "first_name": "a"}
            result = [{"status": "creator", "user": user, "is_anonymous": False}]
        elif name == "getChatMember":
            user = {"id": MEMBER, "is_bot": False, "first_name": "m"}
            result = {"status": "member", "user": user}
        elif name == "sendMessage":
            result = {"message_id": 1, "date": 0, "chat": {"id": chat, "type": "private"}}
        else:
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(HTTPXRequest, "do_request", fake)
    monkeypatch.setenv("BOT_TOKEN", "123456:" + "A" * 35)
    get_settings.cache_clear()
    app = handlers.build_bot_application()
    await app.initialize()
    return app, calls


def _chat(chat_id: int) -> dict:
    return {"id": chat_id, "type": "supergroup" if chat_id < 0 else "private", "title": "t"}


def _user(user_id: int) -> dict:
    return {"id": user_id, "is_bot": False, "first_name": "x"}


def command(app, text: str, *, chat_id: int, user_id: int, update_id: int = 1) -> Update:
    message = {
        "message_id": update_id,
        "date": int(time.time()),
        "chat": _chat(chat_id),
        "from": _user(user_id),
        "text": text,
        "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}],
    }
    return Update.de_json({"update_id": update_id, "message": message}, app.bot)


def press(app, data: str, *, chat_id: int, user_id: int) -> Update:
    query = {
        "id": "q",
        "from": _user(user_id),
        "chat_instance": "c",
        "data": data,
        "message": {"message_id": 5, "date": int(time.time()), "chat": _chat(chat_id)},
    }
    return Update.de_json({"update_id": 2, "callback_query": query}, app.bot)
