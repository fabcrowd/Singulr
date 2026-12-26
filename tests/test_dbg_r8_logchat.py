"""Round 8 and 10: texts about the log chat say what is really posted there."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from singulr.bot.chat_setup import (
    ROLE_LOG,
    _attached_text,
    _post_refusal,
    _prompt_text,
    admin_install_guide_text,
)
from singulr.models import ChatRole

ROOT = Path(__file__).resolve().parents[1]

# Round 10: the owner made the log chat a record of every decision.
SAYS = (
    "a record of every decision",
    "let in, held, refused, approved, declined, banned or unbanned",
    "an appeal is opened or answered",
    "closed after 14 days",
    "a name changes",
)
# The round 8 limits, which are no longer true.
OLD = ("let in straight after the check", "nowhere else", "if you have none", "not a list")


def _channel() -> ChatRole:
    return ChatRole(chat_id=-1001, role="channel", title="News", chat_type="channel")


def _log_row() -> ChatRole:
    return ChatRole(chat_id=-1003, role="pending", title="Records", chat_type="channel")


async def _posted_line() -> str:
    bot = AsyncMock()
    assert await _post_refusal(bot, ROLE_LOG, _log_row(), _channel(), "Records") is None
    return bot.send_message.await_args.kwargs["text"]


def _doc_line(path: str, mark: str) -> str:
    [line] = [
        line for line in (ROOT / path).read_text(encoding="utf-8").splitlines() if mark in line
    ]
    return line


@pytest.mark.asyncio
async def test_every_text_about_the_log_chat_says_what_is_posted_there() -> None:
    texts = {
        "guide and /help": admin_install_guide_text(bot_username="singulr_bot"),
        "role question": _prompt_text("Harbor"),
        "first post": await _posted_line(),
        "README": _doc_line("README.md", "**Log chat**"),
        "DEPLOY": _doc_line("docs/DEPLOY.md", "**Log chat**"),
    }
    for name, text in texts.items():
        for limit in OLD:
            assert limit not in text, f"{name} still says: {limit}"
        for part in SAYS:
            assert part in text, f"{name} does not say: {part}"
    reply = _attached_text(ROLE_LOG, _channel(), "Records")
    assert reply == "Records is now the log chat for News."
