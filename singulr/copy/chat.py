"""What the bot calls a protected chat when it writes about it."""

from __future__ import annotations


def chat_word(chat_type: str | None) -> str:
    """ "channel" or "group" as Telegram names the chat; "chat" when that is not known."""
    if chat_type == "channel":
        return "channel"
    if chat_type in ("group", "supergroup"):
        return "group"
    return "chat"


async def chat_word_of(bot, chat_id: int | None) -> str:
    """``chat_word`` of a chat known only by its id."""
    try:
        return chat_word((await bot.get_chat(chat_id)).type)
    except Exception:  # noqa: BLE001 — the message is sent with the neutral word
        return "chat"
