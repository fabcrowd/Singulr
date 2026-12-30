"""The Bot API methods the fake implements.

METHODS maps name -> (handler, parameter names the fake understands). Any other method or
parameter is logged in `unknown_calls` and refused by the app layer.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from fake_telegram.entities import parse, utf16_len
from fake_telegram.rules import Refusal
from fake_telegram.state import PERMISSIONS, State

METHODS: dict[str, tuple[Callable, frozenset[str]]] = {}


def method(name: str, *parameters: str) -> Callable:
    def register(handler: Callable) -> Callable:
        METHODS[name] = (handler, frozenset(parameters))
        return handler

    return register


def _require(params: dict, name: str):
    if name not in params:
        raise Refusal("request.bad_parameter", f"{name} is required")
    return params[name]


def _int(params: dict, name: str) -> int:
    value = _require(params, name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise Refusal("request.bad_parameter", f"{name} must be an integer")
    return value


def _check_markup(markup: dict | None) -> None:
    for row in (markup or {}).get("inline_keyboard", []):
        for button in row:
            data = button.get("callback_data")
            if data is not None and not 1 <= len(data.encode("utf-8")) <= 64:
                raise Refusal("markup.callback_data")


def _formatted(params: dict) -> tuple[str, str, list[dict]]:
    raw = str(params.get("text", ""))
    text, entities = parse(raw, params.get("parse_mode"))
    if not text.strip():
        raise Refusal("text.empty")
    if utf16_len(text) > 4096:
        raise Refusal("text.too_long")
    return raw, text, entities


def _check_can_post(state: State, chat_id: int) -> None:
    if chat_id > 0:
        if chat_id in state.private_chats.values():
            raise Refusal("send.no_private_chat")
        chat_id = state.private_chats.get(chat_id, chat_id)
        if chat_id not in state.users:
            raise Refusal("chat.not_found")
        if chat_id in state.blocked:
            raise Refusal("send.blocked_by_user")
        if chat_id not in state.started and not state.join_window_open(chat_id):
            raise Refusal("send.no_private_chat")
        return
    chat = state.group(chat_id)
    if not state.is_present(chat_id, state.bot_id):
        raise Refusal("chat.bot_not_member")
    if chat["type"] == "channel" and not state.bot_can(chat_id, "can_post_messages"):
        raise Refusal("send.channel_without_post_right")


@method("getMe")
async def get_me(state: State, params: dict) -> dict:
    return state.user(state.bot_id) | {
        "can_join_groups": True,
        "can_read_all_group_messages": False,
        "supports_inline_queries": False,
    }


@method("deleteWebhook", "drop_pending_updates")
async def delete_webhook(state: State, params: dict) -> bool:
    if params.get("drop_pending_updates"):
        state.updates.clear()
    return True


@method("getUpdates", "offset", "limit", "timeout", "allowed_updates")
async def get_updates(state: State, params: dict) -> list[dict]:
    if "allowed_updates" in params:
        state.allowed_updates = list(params["allowed_updates"] or [])
    state.polls += 1
    offset = params.get("offset", 0)
    if offset > 0:
        state.updates = [u for u in state.updates if u["update_id"] >= offset]
    elif offset < 0:
        state.updates = state.updates[offset:]
    # A long poll may return empty at any time; capping it lets the app stop quickly.
    deadline = asyncio.get_running_loop().time() + min(params.get("timeout", 0), 1)
    while not state.updates:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        state.wakeup.clear()
        try:
            await asyncio.wait_for(state.wakeup.wait(), remaining)
        except TimeoutError:
            break
    return state.updates[: params.get("limit", 100)]


@method(
    "sendMessage",
    "chat_id", "text", "parse_mode", "reply_markup", "link_preview_options",
    "reply_parameters",
)
async def send_message(state: State, params: dict) -> dict:
    chat_id = _int(params, "chat_id")
    _check_can_post(state, chat_id)
    if state.floods.get(chat_id):
        state.floods[chat_id] -= 1
        raise Refusal("flood.retry_after", parameters={"retry_after": 1})
    raw, text, entities = _formatted(params)
    markup = params.get("reply_markup")
    _check_markup(markup)
    message = state.next_message(
        chat_id, state.bot_id, text, entities=entities, reply_markup=markup
    )
    state.store_bot_message(message, raw, params.get("parse_mode"))
    return message


def _editable(state: State, params: dict) -> dict:
    chat_id = _int(params, "chat_id")
    if chat_id < 0:
        state.group(chat_id)
    stored = state.find_bot_message(chat_id, _int(params, "message_id"))
    if stored is None:
        raise Refusal("edit.message_not_found")
    return stored


@method(
    "editMessageText",
    "chat_id", "message_id", "text", "parse_mode", "reply_markup", "link_preview_options",
)
async def edit_message_text(state: State, params: dict) -> dict:
    stored = _editable(state, params)
    raw, text, entities = _formatted(params)
    markup = params.get("reply_markup")
    _check_markup(markup)
    message = stored["api"]
    if message["text"] == text and message.get("reply_markup") == markup:
        raise Refusal("edit.not_modified")
    message["text"] = text
    message.pop("reply_markup", None)
    message.pop("entities", None)
    if markup:
        message["reply_markup"] = markup
    if entities:
        message["entities"] = entities
    stored |= {"raw_text": raw, "parse_mode": params.get("parse_mode")}
    stored["edits"] += 1
    return message


@method("editMessageReplyMarkup", "chat_id", "message_id", "reply_markup")
async def edit_message_reply_markup(state: State, params: dict) -> dict:
    stored = _editable(state, params)
    markup = params.get("reply_markup")
    _check_markup(markup)
    message = stored["api"]
    if message.get("reply_markup") == markup:
        raise Refusal("edit.not_modified")
    message.pop("reply_markup", None)
    if markup:
        message["reply_markup"] = markup
    stored["edits"] += 1
    return message


@method("deleteMessage", "chat_id", "message_id")
async def delete_message(state: State, params: dict) -> bool:
    chat_id = _int(params, "chat_id")
    if chat_id < 0:
        state.group(chat_id)
    stored = state.find_bot_message(chat_id, _int(params, "message_id"))
    if stored is None:
        raise Refusal("delete.message_not_found")
    state.messages[chat_id].remove(stored)
    return True


@method("answerCallbackQuery", "callback_query_id", "text", "show_alert", "url")
async def answer_callback_query(state: State, params: dict) -> bool:
    query_id = str(_require(params, "callback_query_id"))
    if state.callbacks.get(query_id, True):
        raise Refusal("callback.unknown_query")
    state.callbacks[query_id] = True
    return True


@method("getChat", "chat_id")
async def get_chat(state: State, params: dict) -> dict:
    chat_id = _int(params, "chat_id")
    if chat_id > 0:
        if chat_id not in state.started and not state.join_window_open(chat_id):
            raise Refusal("chat.not_found")
        ref = state.chat_ref(chat_id)
    else:
        state.group(chat_id)
        ref = state.chat_ref(chat_id)
    gifts = (
        "unlimited_gifts", "limited_gifts", "unique_gifts", "premium_subscription",
        "gifts_from_channels",
    )
    # ChatFullInfo.join_by_request: "True, if all users directly joining the supergroup
    # without using an invite link need to be approved by supergroup administrators."
    if chat_id < 0 and state.chats[chat_id]["join_by_request"]:
        ref["join_by_request"] = True
    return ref | {
        "accent_color_id": 0,
        "max_reaction_count": 11,
        "accepted_gift_types": {name: False for name in gifts},
    }


@method("createChatInviteLink", "chat_id", "name", "creates_join_request")
async def create_chat_invite_link(state: State, params: dict) -> dict:
    chat_id = _int(params, "chat_id")
    chat = state.group(chat_id)
    if not state.bot_can(chat_id, "can_invite_users"):
        raise Refusal("invite.not_enough_rights")
    creates_join_request = bool(params.get("creates_join_request"))
    link = f"https://t.me/+e2e{-chat_id}x{len(chat['invite_links']) + 1}"
    chat["invite_links"][link] = creates_join_request
    result = {
        "invite_link": link,
        "creator": state.user(state.bot_id),
        "creates_join_request": creates_join_request,
        "is_primary": False,
        "is_revoked": False,
    }
    if params.get("name"):
        result["name"] = params["name"]
    return result


@method("getChatMember", "chat_id", "user_id")
async def get_chat_member(state: State, params: dict) -> dict:
    chat_id = _int(params, "chat_id")
    state.group(chat_id)
    return state.member(chat_id, _int(params, "user_id"))


@method("getChatAdministrators", "chat_id")
async def get_chat_administrators(state: State, params: dict) -> list[dict]:
    chat_id = _int(params, "chat_id")
    if chat_id > 0:
        raise Refusal("chat.private_has_no_admins")
    chat = state.group(chat_id)
    return [
        state.member(chat_id, user_id)
        for user_id, record in chat["members"].items()
        if record["status"] in ("creator", "administrator")
    ]


def _member_target(state: State, params: dict) -> tuple[int, dict, int, dict]:
    chat_id = _int(params, "chat_id")
    chat = state.group(chat_id)
    user_id = _int(params, "user_id")
    state.user(user_id)
    return chat_id, chat, user_id, chat["members"].get(user_id, {"status": "left"})


@method(
    "restrictChatMember",
    "chat_id", "user_id", "permissions", "use_independent_chat_permissions", "until_date",
)
async def restrict_chat_member(state: State, params: dict) -> bool:
    chat_id, chat, user_id, record = _member_target(state, params)
    if chat["type"] != "supergroup":
        raise Refusal("restrict.not_supergroup")
    if not state.bot_can(chat_id, "can_restrict_members"):
        raise Refusal("restrict.not_enough_rights")
    if record["status"] in ("creator", "administrator"):
        raise Refusal("member.target_is_admin")
    given = _require(params, "permissions")
    granted = {name: bool(given.get(name)) for name in PERMISSIONS}
    # Documented defaults for omitted permissions.
    if "can_react_to_messages" not in given:
        granted["can_react_to_messages"] = granted["can_send_messages"]
    for name in ("can_edit_tag", "can_manage_topics"):
        if name not in given:
            granted[name] = granted["can_pin_messages"]
    # "the can_send_other_messages and can_add_web_page_previews permissions will imply
    # the can_send_messages, ... and can_send_voice_notes permissions"
    if not params.get("use_independent_chat_permissions"):
        if granted["can_send_other_messages"] or granted["can_add_web_page_previews"]:
            for name in PERMISSIONS[:7]:
                granted[name] = True
        if granted["can_send_polls"]:
            granted["can_send_messages"] = True
    is_member = state.is_present(chat_id, user_id)
    old = state.member(chat_id, user_id)
    # "Pass True for all permissions to lift restrictions from a user."
    if all(granted.values()):
        chat["members"][user_id] = {"status": "member" if is_member else "left"}
    else:
        chat["members"][user_id] = {
            "status": "restricted",
            "is_member": is_member,
            "permissions": granted,
        }
    state.member_changed(chat_id, user_id, old, state.bot_id)
    return True


@method("banChatMember", "chat_id", "user_id", "until_date", "revoke_messages")
async def ban_chat_member(state: State, params: dict) -> bool:
    if _int(params, "chat_id") > 0:
        raise Refusal("ban.private_chat")
    chat_id, chat, user_id, record = _member_target(state, params)
    if not state.bot_can(chat_id, "can_restrict_members"):
        raise Refusal("ban.not_enough_rights")
    if record["status"] in ("creator", "administrator"):
        raise Refusal("member.target_is_admin")
    old = state.member(chat_id, user_id)
    chat["members"][user_id] = {"status": "kicked"}
    chat["pending"].pop(user_id, None)
    state.member_changed(chat_id, user_id, old, state.bot_id)
    return True


@method("unbanChatMember", "chat_id", "user_id", "only_if_banned")
async def unban_chat_member(state: State, params: dict) -> bool:
    # "Use this method to unban a previously banned user in a supergroup or channel. The user
    # will not return to the group or channel automatically ... if the user is a member of
    # the chat they will also be removed from the chat. If you don't want this, use the
    # parameter only_if_banned." That parameter: "Do nothing if the user is not banned".
    if _int(params, "chat_id") > 0:
        raise Refusal("ban.private_chat")
    chat_id, chat, user_id, record = _member_target(state, params)
    if not state.bot_can(chat_id, "can_restrict_members"):
        raise Refusal("ban.not_enough_rights")
    if record["status"] in ("creator", "administrator"):
        raise Refusal("member.target_is_admin")
    only_if_banned = str(params.get("only_if_banned", "")).lower() in ("true", "1")
    if record["status"] == "kicked" or (not only_if_banned and state.is_present(chat_id, user_id)):
        old = state.member(chat_id, user_id)
        chat["members"][user_id] = {"status": "left"}
        state.member_changed(chat_id, user_id, old, state.bot_id)
    return True


def _process_join_request(state: State, params: dict) -> tuple[int, dict, int, dict]:
    chat_id = _int(params, "chat_id")
    chat = state.group(chat_id)
    user_id = _int(params, "user_id")
    if not state.bot_can(chat_id, "can_invite_users"):
        raise Refusal("join.not_enough_rights")
    state.user(user_id)
    record = chat["members"].get(user_id, {"status": "left"})
    if user_id not in chat["pending"]:
        if state.is_present(chat_id, user_id):
            raise Refusal("join.already_participant")
        raise Refusal("join.no_pending_request")
    del chat["pending"][user_id]
    return chat_id, chat, user_id, record


@method("approveChatJoinRequest", "chat_id", "user_id")
async def approve_chat_join_request(state: State, params: dict) -> bool:
    chat_id, chat, user_id, record = _process_join_request(state, params)
    old = state.member(chat_id, user_id)
    if record["status"] == "restricted":
        chat["members"][user_id] = record | {"is_member": True}
    else:
        chat["members"][user_id] = {"status": "member"}
    state.member_changed(chat_id, user_id, old, state.bot_id, via_join_request=True)
    return True


@method("declineChatJoinRequest", "chat_id", "user_id")
async def decline_chat_join_request(state: State, params: dict) -> bool:
    _process_join_request(state, params)
    return True


@method("leaveChat", "chat_id")
async def leave_chat(state: State, params: dict) -> bool:
    chat_id = _int(params, "chat_id")
    chat = state.group(chat_id)
    if not state.is_present(chat_id, state.bot_id):
        raise Refusal("chat.bot_not_member")
    old = state.member(chat_id, state.bot_id)
    chat["members"][state.bot_id] = {"status": "left"}
    state.member_changed(chat_id, state.bot_id, old, state.bot_id)
    return True


@method("getUserProfilePhotos", "user_id", "offset", "limit")
async def get_user_profile_photos(state: State, params: dict) -> dict:
    user_id = _int(params, "user_id")
    state.user(user_id)
    if user_id not in state.has_photo:
        return {"total_count": 0, "photos": []}
    photo = {"file_id": f"photo{user_id}", "file_unique_id": f"u{user_id}", "width": 160,
             "height": 160}
    return {"total_count": 1, "photos": [[photo]]}
