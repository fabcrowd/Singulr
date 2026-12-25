"""The sandbox bot (through BotFather) and the install an admin does by the README."""

from __future__ import annotations

import re
import secrets
import time

from telethon import errors
from telethon.tl import functions, types

from scripts.sandbox import guard
from scripts.sandbox.results import Results
from scripts.sandbox.tg import Account, buttons

BOTFATHER = "BotFather"
TOKEN_IN_TEXT = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{30,}")
INVITE = re.compile(r"https://t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]+)")


def _ask(admin: Account, text: str) -> str:
    """Say one thing to BotFather and return its answer."""
    after = admin.last_id(BOTFATHER)
    admin.send(BOTFATHER, text)
    answer = admin.wait_message(BOTFATHER, lambda m: True, after=after, timeout=60)
    if not answer:
        raise RuntimeError(f"BotFather did not answer {text!r}")
    time.sleep(2)
    return answer.message


def create_bot(admin: Account, results: Results) -> tuple[str, str]:
    """A new sandbox bot; returns (username, token). The token is never logged."""
    _ask(admin, "/start")
    _ask(admin, "/cancel")
    _ask(admin, "/newbot")
    reply = _ask(admin, "Singulr Sandbox")
    for _ in range(3):
        username = f"singulr_sbx_{secrets.token_hex(4)}_bot"
        reply = _ask(admin, username)
        token = TOKEN_IN_TEXT.search(reply)
        if token:
            return username, token.group()
        results.note(f"BotFather did not give a token: {guard.mask(reply)[:300]}")
    raise RuntimeError("BotFather did not create a bot")


def read_bot(admin: Account, bot: str, results: Results, after: int) -> int:
    """Record every new message of the bot to the admin, in order; returns the last id."""
    for message in admin.messages(bot, after=after):
        results.message("admin", message.message, buttons(message))
        after = message.id
    return after


def press(admin: Account, bot: str, data: str, timeout: float = 60) -> None:
    """Tap the newest button with this callback data."""
    message = admin.wait_message(bot, lambda m: data in buttons(m), timeout=timeout)
    if not message:
        raise RuntimeError(f"the bot never offered the button {data.split('_')[0]}_...")
    try:
        admin.run(lambda: message.click(data=data.encode()), "press button")
    except errors.BotResponseTimeoutError:
        admin.results.note(f"the bot did not answer the {data.split('_')[0]} button in time")


def offered(admin: Account, bot: str, prefix: str, suffix: str) -> str:
    """The callback data of a button the bot offers that starts and ends like this."""
    def matching(message) -> str | None:
        return next(
            (d for d in buttons(message) if d.startswith(prefix) and d.endswith(suffix)), None
        )

    message = admin.wait_message(bot, matching, timeout=60)
    if not message:
        raise RuntimeError(f"the bot never offered a button {prefix}...")
    return matching(message)


def _make_group(admin: Account, title: str):
    created = admin.call(
        functions.channels.CreateChannelRequest(title=title, about="Sandbox", megagroup=True)
    )
    return created.chats[0]


def _add_bot(admin: Account, chat, bot: str) -> None:
    """As an administrator with the two rights the README asks for in a group."""
    rights = types.ChatAdminRights(invite_users=True, ban_users=True)
    request = functions.channels.EditAdminRequest(chat, admin.peer(bot), rights, rank="")
    try:
        admin.call(request)
    except errors.UserNotParticipantError:
        admin.call(functions.channels.InviteToChannelRequest(chat, [admin.peer(bot)]))
        admin.call(request)


def install_chat(admin: Account, bot: str, results: Results, title: str) -> tuple[int, str]:
    """README "Install it in your chat", followed literally; returns (chat id, invite)."""
    after = admin.last_id(bot)
    admin.send(bot, "/start")
    if not admin.wait_message(bot, lambda m: True, after=after):
        raise RuntimeError("the bot did not answer /start")
    after = read_bot(admin, bot, results, after)
    chat = _make_group(admin, title)
    chat_id = int(f"-100{chat.id}")
    _add_bot(admin, chat, bot)
    press(admin, bot, f"chatsetup_channel_{chat_id}")
    shared = admin.wait_message(bot, lambda m: INVITE.search(m.message), after=after)
    read_bot(admin, bot, results, after)
    if not shared:
        raise RuntimeError("no invite link after Protect this chat; see the bot's messages")
    results.step("install: invite link after one tap", "invite link", "invite link")
    return chat_id, INVITE.search(shared.message).group()


def invite_hash(link: str) -> str:
    return INVITE.search(link).group(1)


def ensure_group(admin: Account, state: dict, results: Results, title: str) -> None:
    state["group_id"], state["invite"] = install_chat(admin, state["bot_username"], results, title)
    state["group_used"] = False
