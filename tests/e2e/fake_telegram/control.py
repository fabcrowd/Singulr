"""The /_control/ API the tests use to act as people and to inspect the fake."""

from __future__ import annotations

import itertools
import time

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from fake_telegram.rules import RULES
from fake_telegram.state import ADMIN_RIGHTS, State


class UserBody(BaseModel):
    first_name: str
    username: str | None = None
    language_code: str | None = None
    has_photo: bool = False


class ChatBody(BaseModel):
    type: str
    title: str
    owner_id: int
    username: str | None = None
    join_by_request: bool = False


class BotMemberBody(BaseModel):
    by_user_id: int
    status: str = "administrator"
    rights: list[str] = []


class UpgradeBody(BaseModel):
    by_user_id: int
    rights: list[str]
    updates: list[str]


class UserMessageBody(BaseModel):
    user_id: int
    text: str
    chat_id: int | None = None


class PressBody(BaseModel):
    user_id: int
    callback_data: str
    chat_id: int | None = None
    # "Be aware that the message originated the query can contain no callback buttons
    # with this data" (CallbackQuery.data): a modified client can send any string.
    forged: bool = False


class ChatMemberBody(BaseModel):
    by_user_id: int
    status: str
    until_date: int = 0
    # The bot never hears of the change: "Incoming updates are stored on the server until
    # the bot receives them either way, but they will not be kept longer than 24 hours."
    silent: bool = False


class UserRef(BaseModel):
    user_id: int
    # The test's clock control: how long ago the person asked. No clock is patched.
    user_chat_id: int | None = None
    age_seconds: int = 0


class LinkJoinBody(UserRef):
    invite_link: str


def control_router(state: State) -> APIRouter:
    router = APIRouter(prefix="/_control")
    query_ids = itertools.count(1)

    def chat_or_404(chat_id: int) -> dict:
        if chat_id not in state.chats:
            raise HTTPException(404, "unknown chat")
        return state.chats[chat_id]

    def user_or_404(user_id: int) -> None:
        if user_id not in state.users:
            raise HTTPException(404, "unknown user")

    @router.post("/reset")
    async def reset() -> dict:
        state.reset()
        return {}

    @router.get("/status")
    async def status() -> dict:
        return {"polls": state.polls, "queued_updates": len(state.updates)}

    @router.post("/users")
    async def create_user(body: UserBody) -> dict:
        return state.create_user(**body.model_dump())

    @router.post("/chats")
    async def create_chat(body: ChatBody) -> dict:
        user_or_404(body.owner_id)
        return state.create_chat(
            body.type, body.title, body.owner_id, body.username, body.join_by_request
        )

    @router.put("/chats/{chat_id}/bot")
    async def set_bot_member(chat_id: int, body: BotMemberBody) -> dict:
        """Add the bot, change its rights, or remove it (status left/kicked)."""
        chat = chat_or_404(chat_id)
        user_or_404(body.by_user_id)
        unknown = set(body.rights) - set(ADMIN_RIGHTS) - {
            "can_post_messages", "can_edit_messages", "can_pin_messages", "can_manage_topics"
        }
        if unknown:
            raise HTTPException(400, f"unknown rights {sorted(unknown)}")
        old = state.member(chat_id, state.bot_id)
        record: dict = {"status": body.status}
        if body.status == "administrator":
            record["rights"] = {right: True for right in ["can_manage_chat", *body.rights]}
        chat["members"][state.bot_id] = record
        chat["bot_removed"] = body.status == "kicked"
        state.member_changed(chat_id, state.bot_id, old, body.by_user_id)
        return state.member(chat_id, state.bot_id)

    @router.post("/chats/{chat_id}/upgrade")
    async def upgrade_group(chat_id: int, body: UpgradeBody) -> dict:
        if chat_or_404(chat_id)["type"] != "group":
            raise HTTPException(400, "only a basic group is upgraded")
        user_or_404(body.by_user_id)
        return {"id": state.upgrade_group(chat_id, body.by_user_id, body.rights, body.updates)}

    @router.post("/chats/{chat_id}/join_requests")
    async def request_to_join(chat_id: int, body: UserRef) -> dict:
        chat = chat_or_404(chat_id)
        user_or_404(body.user_id)
        if state.is_present(chat_id, body.user_id):
            raise HTTPException(400, "already a member")
        if chat["members"].get(body.user_id, {}).get("status") == "kicked":
            raise HTTPException(400, RULES["join.user_banned"].description)
        now = time.time() - body.age_seconds
        if body.user_chat_id and body.user_chat_id != body.user_id:
            state.private_chats[body.user_chat_id] = body.user_id
        chat["pending"][body.user_id] = now
        # "The bot must have the can_invite_users administrator right in the chat to
        # receive these updates."
        delivered = state.bot_can(chat_id, "can_invite_users") and state.push_update(
            "chat_join_request",
            {
                "chat": state.chat_ref(chat_id),
                "from": state.user(body.user_id),
                "user_chat_id": body.user_chat_id or body.user_id,
                "date": int(now),
            },
        )
        return {"delivered": delivered}

    @router.post("/invite_links")
    async def join_by_link(body: LinkJoinBody) -> dict:
        """A person opens a link the bot made and taps Request to join."""
        for chat_id, chat in state.chats.items():
            if body.invite_link in chat["invite_links"]:
                if not chat["invite_links"][body.invite_link]:
                    raise HTTPException(400, "this link admits without a join request")
                return await request_to_join(chat_id, body)
        raise HTTPException(400, "unknown invite link")

    @router.get("/chats/{chat_id}/join_requests")
    async def pending_requests(chat_id: int) -> list[int]:
        return list(chat_or_404(chat_id)["pending"])

    @router.delete("/chats/{chat_id}/join_requests/{user_id}")
    async def decline_in_telegram(chat_id: int, user_id: int) -> dict:
        """An admin declines the request in Telegram's own list; the bot gets no update."""
        chat_or_404(chat_id)["pending"].pop(user_id, None)
        return {}

    @router.get("/chats/{chat_id}/members/{user_id}")
    async def member_status(chat_id: int, user_id: int) -> dict:
        chat_or_404(chat_id)
        user_or_404(user_id)
        return state.member(chat_id, user_id)

    @router.put("/chats/{chat_id}/members/{user_id}")
    async def set_member(chat_id: int, user_id: int, body: ChatMemberBody) -> dict:
        """An administrator adds, removes, bans or promotes; anyone may leave by themselves."""
        chat = chat_or_404(chat_id)
        user_or_404(user_id)
        user_or_404(body.by_user_id)
        leaving = body.by_user_id == user_id and body.status == "left"
        if not leaving and chat["members"].get(body.by_user_id, {}).get("status") not in (
            "creator", "administrator",
        ):
            raise HTTPException(400, "only an administrator can change members")
        old = state.member(chat_id, user_id)
        record: dict = {"status": body.status}
        if body.status == "administrator":
            record["rights"] = {"can_manage_chat": True}
        if body.status == "kicked":
            record["until_date"] = body.until_date
        chat["members"][user_id] = record
        if body.status == "kicked":
            chat["pending"].pop(user_id, None)
        if not body.silent:
            state.member_changed(chat_id, user_id, old, body.by_user_id)
        return state.member(chat_id, user_id)

    @router.post("/chats/{chat_id}/flood")
    async def flood(chat_id: int, times: int = 1) -> dict:
        """Answer the next sends to this chat with 429 and retry_after."""
        state.floods[chat_id] = times
        return {}

    @router.post("/users/{user_id}/block")
    async def block(user_id: int) -> dict:
        user_or_404(user_id)
        state.blocked.add(user_id)
        return {}

    @router.delete("/users/{user_id}/block")
    async def unblock(user_id: int) -> dict:
        state.blocked.discard(user_id)
        return {}

    @router.post("/messages")
    async def user_message(body: UserMessageBody) -> dict:
        """A person writes to the bot in private (chat_id omitted) or in a group."""
        user_or_404(body.user_id)
        chat_id = body.chat_id or body.user_id
        if chat_id > 0:
            if chat_id != body.user_id:
                raise HTTPException(400, "a private chat belongs to its user")
            state.started.add(body.user_id)
        else:
            if chat_or_404(chat_id)["type"] == "channel":
                raise HTTPException(400, "only private and group messages are supported")
            if not state.is_present(chat_id, body.user_id):
                raise HTTPException(400, "user is not in this chat")
        message = state.next_message(
            chat_id, body.user_id, body.text, entities=state.user_message_entities(body.text)
        )
        if chat_id > 0 or state.is_present(chat_id, state.bot_id):
            state.push_update("message", message)
        return message

    @router.post("/callbacks")
    async def press_button(body: PressBody) -> dict:
        user_or_404(body.user_id)
        if body.chat_id is not None:
            chat_ids = [body.chat_id]
        else:
            chat_ids = list(state.messages)
        found = None
        for chat_id in chat_ids:
            visible = chat_id == body.user_id or (
                chat_id in state.chats and state.is_present(chat_id, body.user_id)
            )
            if not visible:
                continue
            for stored in state.messages.get(chat_id, []):
                markup = stored["api"].get("reply_markup") or {}
                buttons = [b for row in markup.get("inline_keyboard", []) for b in row]
                wanted = buttons if body.forged else [
                    b for b in buttons if b.get("callback_data") == body.callback_data
                ]
                if wanted:
                    newest = found is None or stored["api"]["message_id"] > found["message_id"]
                    if newest:
                        found = stored["api"]
        if found is None:
            raise HTTPException(400, f"no visible button {body.callback_data!r}")
        query_id = str(next(query_ids))
        state.callbacks[query_id] = False
        state.push_update(
            "callback_query",
            {
                "id": query_id,
                "from": state.user(body.user_id),
                "chat_instance": str(found["chat"]["id"]),
                "message": found,
                "data": body.callback_data,
            },
        )
        return {"id": query_id, "message_id": found["message_id"]}

    @router.get("/chats/{chat_id}/messages")
    async def messages(chat_id: int) -> list[dict]:
        return state.messages.get(chat_id, [])

    @router.get("/calls")
    async def calls() -> list[dict]:
        return state.call_log

    @router.get("/unknown_calls")
    async def unknown_calls() -> list[dict]:
        return state.unknown_calls

    return router
