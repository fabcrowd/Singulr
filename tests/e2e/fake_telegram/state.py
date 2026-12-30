"""In-memory Telegram: users, chats, members, join requests, messages, updates."""

from __future__ import annotations

import asyncio
import itertools
import re
import time

from fake_telegram.entities import utf16_len
from fake_telegram.rules import Refusal

# "Specify an empty list to receive all update types except chat_member,
# message_reaction, and message_reaction_count (default)."
OPT_IN_UPDATES = {"chat_member", "message_reaction", "message_reaction_count"}

ADMIN_RIGHTS = (
    "can_manage_chat", "can_delete_messages", "can_manage_video_chats",
    "can_restrict_members", "can_promote_members", "can_change_info", "can_invite_users",
    "can_post_stories", "can_edit_stories", "can_delete_stories",
    "can_send_welcome_messages",
)
PERMISSIONS = (
    "can_send_messages", "can_send_audios", "can_send_documents", "can_send_photos",
    "can_send_videos", "can_send_video_notes", "can_send_voice_notes", "can_send_polls",
    "can_send_other_messages", "can_add_web_page_previews", "can_react_to_messages",
    "can_edit_tag", "can_change_info", "can_invite_users", "can_pin_messages",
    "can_manage_topics",
)
JOIN_WINDOW_SECONDS = 300
PRESENT = {"creator", "administrator", "member"}


class State:
    def __init__(self, token: str) -> None:
        self.token = token
        self.bot_id = int(token.split(":", 1)[0])
        self.wakeup = asyncio.Event()
        self.reset()

    def reset(self) -> None:
        self.private_chats: dict[int, int] = {}
        self.users: dict[int, dict] = {
            self.bot_id: {
                "id": self.bot_id,
                "is_bot": True,
                "first_name": "Singulr E2E",
                "username": "singulr_e2e_bot",
            }
        }
        self.started: set[int] = set()
        self.has_photo: set[int] = set()
        self.chats: dict[int, dict] = {}
        self.messages: dict[int, list[dict]] = {}
        self.callbacks: dict[str, bool] = {}
        self.updates: list[dict] = []
        self.allowed_updates: list[str] = []
        self.call_log: list[dict] = []
        self.unknown_calls: list[dict] = []
        self.polls = 0
        self.floods: dict[int, int] = {}  # chat id -> sends still to be answered 429
        self.blocked: set[int] = set()  # people who blocked the bot
        self.migrated: dict[int, int] = {}  # upgraded group id -> its supergroup id
        self._update_ids = itertools.count(1000)
        self._message_ids = itertools.count(1)
        self._user_ids = itertools.count(700001)
        self._chat_ids = itertools.count(1)

    # -- objects -----------------------------------------------------------

    def user(self, user_id: int) -> dict:
        if user_id not in self.users:
            raise Refusal("chat.user_not_found")
        return dict(self.users[user_id])

    def create_user(
        self,
        first_name: str,
        username: str | None = None,
        language_code: str | None = None,
        has_photo: bool = False,
    ) -> dict:
        user_id = next(self._user_ids)
        user = {"id": user_id, "is_bot": False, "first_name": first_name}
        if username:
            user["username"] = username
        if language_code:
            user["language_code"] = language_code
        self.users[user_id] = user
        if has_photo:
            self.has_photo.add(user_id)
        return dict(user)

    def create_chat(
        self,
        chat_type: str,
        title: str,
        owner_id: int,
        username: str | None = None,
        join_by_request: bool = False,
    ) -> dict:
        number = next(self._chat_ids)
        chat_id = -number - 5000 if chat_type == "group" else -1001000000000 - number
        self.chats[chat_id] = {
            "id": chat_id,
            "type": chat_type,
            "title": title,
            "username": username,
            "join_by_request": join_by_request,
            "invite_links": {},
            "members": {owner_id: {"status": "creator"}},
            "pending": {},
            "bot_removed": False,
        }
        return self.chat_ref(chat_id)

    def upgrade_group(
        self, old_id: int, by_id: int, rights: list[str], updates: list[str]
    ) -> int:
        """Replace a basic group by a supergroup whose bot is an administrator.

        Seen live on promoting the bot: a new id, a service message in each chat and
        my_chat_member for the new one, in no promised order. `updates` names which of
        "to", "from", "member" and "plain" are delivered, and in what order. "plain" is the
        my_chat_member seen live that still calls the bot a plain member, although its
        rights already work.
        """
        old = self.chats[old_id]
        new_id = -1001000000000 - next(self._chat_ids)
        members = {user_id: dict(record) for user_id, record in old["members"].items()}
        members.pop(self.bot_id, None)
        self.chats[new_id] = old | {
            "id": new_id,
            "type": "supergroup",
            "members": members,
            # Assumed, not observed: open join requests move with the chat.
            "pending": dict(old["pending"]),
            "invite_links": {},
        }
        absent = self.member(new_id, self.bot_id)
        members[self.bot_id] = {
            "status": "administrator",
            "rights": {right: True for right in ["can_manage_chat", *rights]},
        }
        self.migrated[old_id] = new_id

        def service(chat_id: int, **fields) -> None:
            self.push_update("message", {
                "message_id": next(self._message_ids),
                "date": int(time.time()),
                "chat": self.chat_ref(chat_id),
                "from": self.user(by_id),
                **fields,
            })

        for kind in updates:
            if kind == "to":
                service(old_id, migrate_to_chat_id=new_id)
            elif kind == "from":
                service(new_id, migrate_from_chat_id=old_id)
            elif kind == "plain":
                self.push_update("my_chat_member", {
                    "chat": self.chat_ref(new_id),
                    "from": self.user(by_id),
                    "date": int(time.time()),
                    "old_chat_member": absent,
                    "new_chat_member": {"status": "member", "user": self.user(self.bot_id)},
                })
            else:
                self.member_changed(new_id, self.bot_id, absent, by_id)
        return new_id

    def chat_ref(self, chat_id: int) -> dict:
        """The short Chat object; a positive id is a user's private chat."""
        if chat_id > 0:
            user = self.users.get(self.private_chats.get(chat_id, chat_id))
            if user is None:
                raise Refusal("chat.not_found")
            ref = {"id": chat_id, "type": "private", "first_name": user["first_name"]}
            if "username" in user:
                ref["username"] = user["username"]
            return ref
        chat = self.chats.get(chat_id)
        if chat is None:
            raise Refusal("chat.not_found")
        ref = {"id": chat_id, "type": chat["type"], "title": chat["title"]}
        if chat["username"]:
            ref["username"] = chat["username"]
        return ref

    def group(self, chat_id: int) -> dict:
        """A non-private chat the bot may still talk about."""
        chat = self.chats.get(chat_id)
        if chat is None or self.bot_id not in chat["members"]:
            raise Refusal("chat.not_found")
        if chat["bot_removed"]:
            raise Refusal("chat.bot_removed")
        return chat

    def member(self, chat_id: int, user_id: int) -> dict:
        """The ChatMember variant with the fields its documentation marks as required."""
        chat = self.chats[chat_id]
        record = chat["members"].get(user_id, {"status": "left"})
        status = record["status"]
        result = {"status": status, "user": self.user(user_id)}
        if status == "creator":
            result["is_anonymous"] = False
        elif status == "administrator":
            result |= {"can_be_edited": False, "is_anonymous": False}
            result |= {right: bool(record["rights"].get(right)) for right in ADMIN_RIGHTS}
            extra = (
                ("can_post_messages", "can_edit_messages")
                if chat["type"] == "channel"
                else ("can_pin_messages", "can_manage_topics")
            )
            result |= {right: bool(record["rights"].get(right)) for right in extra}
        elif status == "restricted":
            result |= {"is_member": record["is_member"], "until_date": 0}
            result |= record["permissions"]
        elif status == "kicked":
            result["until_date"] = record.get("until_date", 0)
        return result

    def is_present(self, chat_id: int, user_id: int) -> bool:
        record = self.chats[chat_id]["members"].get(user_id, {"status": "left"})
        return record["status"] in PRESENT or bool(record.get("is_member"))

    def bot_can(self, chat_id: int, right: str) -> bool:
        record = self.chats[chat_id]["members"].get(self.bot_id, {})
        return record.get("status") == "administrator" and bool(record["rights"].get(right))

    def join_window_open(self, user_id: int) -> bool:
        now = time.time()
        return any(
            now - chat["pending"][user_id] < JOIN_WINDOW_SECONDS
            for chat in self.chats.values()
            if user_id in chat["pending"]
        )

    # -- messages ----------------------------------------------------------

    def next_message(self, chat_id: int, sender_id: int, text: str, **extra) -> dict:
        message = {
            "message_id": next(self._message_ids),
            "date": int(time.time()),
            "chat": self.chat_ref(chat_id),
            "from": self.user(sender_id),
            "text": text,
        }
        message |= {key: value for key, value in extra.items() if value}
        return message

    def store_bot_message(self, message: dict, raw_text: str, parse_mode: str | None) -> None:
        self.messages.setdefault(message["chat"]["id"], []).append(
            {"api": message, "raw_text": raw_text, "parse_mode": parse_mode, "edits": 0}
        )

    def find_bot_message(self, chat_id: int, message_id: int) -> dict | None:
        for stored in self.messages.get(chat_id, []):
            if stored["api"]["message_id"] == message_id:
                return stored
        return None

    def user_message_entities(self, text: str) -> list[dict]:
        entities = []
        command = re.match(r"/[A-Za-z0-9_]+(@[A-Za-z0-9_]+)?", text)
        if command:
            entities.append({"type": "bot_command", "offset": 0, "length": command.end()})
        for mention in re.finditer(r"(?<![\w/])@[A-Za-z0-9_]+", text):
            entities.append(
                {
                    "type": "mention",
                    "offset": utf16_len(text[: mention.start()]),
                    "length": utf16_len(mention.group()),
                }
            )
        return entities

    # -- updates -----------------------------------------------------------

    def push_update(self, kind: str, payload: dict) -> bool:
        """Queue an update unless allowed_updates excludes it."""
        if self.allowed_updates:
            wanted = kind in self.allowed_updates
        else:
            wanted = kind not in OPT_IN_UPDATES
        if wanted:
            self.updates.append({"update_id": next(self._update_ids), kind: payload})
            self.wakeup.set()
        return wanted

    def member_changed(
        self, chat_id: int, user_id: int, old: dict, by_id: int, **extra
    ) -> None:
        kind = "my_chat_member" if user_id == self.bot_id else "chat_member"
        if kind == "chat_member" and not self.bot_can(chat_id, "can_manage_chat"):
            return
        self.push_update(
            kind,
            {
                "chat": self.chat_ref(chat_id),
                "from": self.user(by_id),
                "date": int(time.time()),
                "old_chat_member": old,
                "new_chat_member": self.member(chat_id, user_id),
                **extra,
            },
        )
