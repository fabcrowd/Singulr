"""Typed client for the fake's control API."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

import httpx

T = TypeVar("T")


@dataclass(frozen=True)
class BotMessage:
    message_id: int
    chat_id: int
    text: str
    raw_text: str
    parse_mode: str | None
    entities: list[dict]
    reply_markup: dict | None
    edits: int

    @property
    def links(self) -> list[str]:
        """URLs a person could tap: inline links produced by the parse mode."""
        return [e["url"] for e in self.entities if e["type"] == "text_link"]

    @property
    def buttons(self) -> list[str]:
        rows = (self.reply_markup or {}).get("inline_keyboard", [])
        return [b["callback_data"] for row in rows for b in row if "callback_data" in b]


class FakeTelegramClient:
    def __init__(self, base_url: str) -> None:
        self.url = base_url
        self._http = httpx.Client(base_url=f"{base_url}/_control", timeout=10, trust_env=False)

    def close(self) -> None:
        self._http.close()

    def _call(self, verb: str, path: str, **kwargs) -> Any:
        response = self._http.request(verb, path, **kwargs)
        if response.status_code >= 400:
            raise AssertionError(f"control {verb} {path}: {response.status_code} {response.text}")
        return response.json()

    def reset(self) -> None:
        self._call("POST", "/reset")

    def polls(self) -> int:
        return self._call("GET", "/status")["polls"]

    def create_user(
        self,
        first_name: str,
        *,
        username: str | None = None,
        language_code: str | None = None,
        has_photo: bool = False,
    ) -> int:
        body = {
            "first_name": first_name,
            "username": username,
            "language_code": language_code,
            "has_photo": has_photo,
        }
        return self._call("POST", "/users", json=body)["id"]

    def create_chat(
        self,
        chat_type: str,
        title: str,
        *,
        owner_id: int,
        username: str | None = None,
        join_by_request: bool = False,
    ) -> int:
        body = {
            "type": chat_type,
            "title": title,
            "owner_id": owner_id,
            "username": username,
            "join_by_request": join_by_request,
        }
        return self._call("POST", "/chats", json=body)["id"]

    def set_bot(
        self,
        chat_id: int,
        *,
        by_user_id: int,
        status: str = "administrator",
        rights: tuple[str, ...] = (),
    ) -> dict:
        body = {"by_user_id": by_user_id, "status": status, "rights": list(rights)}
        return self._call("PUT", f"/chats/{chat_id}/bot", json=body)

    def upgrade_group(
        self, chat_id: int, *, by_user_id: int, rights: tuple[str, ...], updates: tuple[str, ...]
    ) -> int:
        body = {"by_user_id": by_user_id, "rights": list(rights), "updates": list(updates)}
        return self._call("POST", f"/chats/{chat_id}/upgrade", json=body)["id"]

    def request_to_join(
        self, chat_id: int, user_id: int, *, age_seconds: int = 0, user_chat_id: int | None = None
    ) -> bool:
        body = {"user_id": user_id, "age_seconds": age_seconds, "user_chat_id": user_chat_id}
        return self._call("POST", f"/chats/{chat_id}/join_requests", json=body)["delivered"]

    def join_by_link(self, invite_link: str, user_id: int, *, age_seconds: int = 0) -> bool:
        body = {"invite_link": invite_link, "user_id": user_id, "age_seconds": age_seconds}
        return self._call("POST", "/invite_links", json=body)["delivered"]

    def pending_requests(self, chat_id: int) -> list[int]:
        return self._call("GET", f"/chats/{chat_id}/join_requests")

    def decline_in_telegram(self, chat_id: int, user_id: int) -> None:
        self._call("DELETE", f"/chats/{chat_id}/join_requests/{user_id}")

    def member(self, chat_id: int, user_id: int) -> dict:
        return self._call("GET", f"/chats/{chat_id}/members/{user_id}")

    def send(self, user_id: int, text: str, *, chat_id: int | None = None) -> dict:
        body = {"user_id": user_id, "text": text, "chat_id": chat_id}
        return self._call("POST", "/messages", json=body)

    def press(
        self,
        user_id: int,
        callback_data: str,
        *,
        chat_id: int | None = None,
        forged: bool = False,
    ) -> dict:
        body = {
            "user_id": user_id,
            "callback_data": callback_data,
            "chat_id": chat_id,
            "forged": forged,
        }
        return self._call("POST", "/callbacks", json=body)

    def set_member(
        self, chat_id: int, user_id: int, *, by_user_id: int, status: str, until_date: int = 0,
        silent: bool = False,
    ) -> dict:
        body = {
            "by_user_id": by_user_id, "status": status, "until_date": until_date,
            "silent": silent,
        }
        return self._call("PUT", f"/chats/{chat_id}/members/{user_id}", json=body)

    def messages(self, chat_id: int) -> list[BotMessage]:
        return [
            BotMessage(
                message_id=m["api"]["message_id"],
                chat_id=chat_id,
                text=m["api"]["text"],
                raw_text=m["raw_text"],
                parse_mode=m["parse_mode"],
                entities=m["api"].get("entities", []),
                reply_markup=m["api"].get("reply_markup"),
                edits=m["edits"],
            )
            for m in self._call("GET", f"/chats/{chat_id}/messages")
        ]

    def flood(self, chat_id: int, times: int = 1) -> None:
        self._call("POST", f"/chats/{chat_id}/flood", params={"times": times})

    def block(self, user_id: int) -> None:
        self._call("POST", f"/users/{user_id}/block")

    def unblock(self, user_id: int) -> None:
        self._call("DELETE", f"/users/{user_id}/block")

    def calls(self) -> list[dict]:
        return self._call("GET", "/calls")

    def unknown_calls(self) -> list[dict]:
        return self._call("GET", "/unknown_calls")

    def wait_for(self, what: str, probe: Callable[[], T], timeout: float = 15) -> T:
        """Poll until probe() returns something truthy."""
        deadline = time.monotonic() + timeout
        while True:
            value = probe()
            if value:
                return value
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for {what}")
            time.sleep(0.05)

    def wait_for_message(self, chat_id: int, contains: str, timeout: float = 15) -> BotMessage:
        return self.wait_for(
            f"a bot message containing {contains!r} in chat {chat_id}",
            lambda: next((m for m in self.messages(chat_id) if contains in m.text), None),
            timeout,
        )
