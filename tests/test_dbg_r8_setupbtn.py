"""Round 8: dead dashboard buttons, the word for a chat, and where a link alert is acted on."""

from __future__ import annotations

import ast
import re
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.ext import CallbackQueryHandler, ConversationHandler

from singulr.bot.appeals import on_appeal_callback
from singulr.bot.chat_setup import (
    on_chat_attach_callback,
    on_chat_setup_callback,
    on_setup_link_callback,
    on_setup_remove_callback,
)
from singulr.bot.dashboard import on_dashboard_callback
from singulr.bot.handlers import on_callback, on_readme_callback, on_reset_callback, on_verify_channel_callback
from singulr.bot.security_wizard import on_setup_policy_callback
from singulr.services import telegram_actions
from tests import test_dbg_r4_verifyflow as verifyflow
from tests.test_dbg_r2_joinflow import CHAT, _ask_to_join
from tests.test_dbg_r2_wizard import ADMIN, ALPHA, _Bot, bot  # noqa: F401
from tests.verify_helpers import drain_alerts

# The blocked joiner of round 4, with its database, settings and installed chat.
file_db = verifyflow.file_db
installed = verifyflow.installed

PACKAGE = Path(__file__).resolve().parents[1] / "singulr"

# Every callback-data prefix a button can carry: (sample data, the handler it must reach).
BUTTONS = {
    "apl_ok_": ("apl_ok_5", on_appeal_callback),
    "apl_no_": ("apl_no_5", on_appeal_callback),
    "chatsetup_channel_": (f"chatsetup_channel_{ALPHA}", on_chat_setup_callback),
    "chatsetup_ops_": (f"chatsetup_ops_{ALPHA}", on_chat_setup_callback),
    "chatsetup_log_": (f"chatsetup_log_{ALPHA}", on_chat_setup_callback),
    "chatsetup_skip_": (f"chatsetup_skip_{ALPHA}", on_chat_setup_callback),
    "chatattach_": (f"chatattach_ops_{ALPHA}_{ALPHA}", on_chat_attach_callback),
    "setup_pv_": (f"setup_pv_{ALPHA}", on_setup_policy_callback),
    "setup_wizard_": (f"setup_wizard_{ALPHA}", on_setup_policy_callback),
    "setup_ed_": (f"setup_ed_1_{ALPHA}", on_setup_policy_callback),
    "setup_link_": (f"setup_link_{ALPHA}", on_setup_link_callback),
    "setup_rm_": (f"setup_rm_{ALPHA}", on_setup_remove_callback),
    "setup_rm_ok_": (f"setup_rm_ok_{ALPHA}", on_setup_remove_callback),
    "setup_rm_no_": (f"setup_rm_no_{ALPHA}", on_setup_remove_callback),
    "verifych_": (f"verifych_{ALPHA}", on_verify_channel_callback),
    "reset_cancel": ("reset_cancel", on_reset_callback),
    "reset_confirm:": ("reset_confirm:abc", on_reset_callback),
    "readme_": ("readme_show", on_readme_callback),
    "dash_home:": ("dash_home:1", on_dashboard_callback),
    "dash_chat:": (f"dash_chat:{ALPHA}", on_dashboard_callback),
    "dash_log:": (f"dash_log:{ALPHA}:1", on_dashboard_callback),
    "dash_file:": (f"dash_file:{ALPHA}", on_dashboard_callback),
    # These are branches of the last handler itself.
    "approve_": (f"approve_{ALPHA}_5", on_callback),
    "permit_": (f"permit_{ALPHA}_5", on_callback),
    "letin_": (f"letin_{ALPHA}_5", on_callback),
    "decline_": (f"decline_{ALPHA}_5", on_callback),
    "deny_": (f"deny_{ALPHA}_5", on_callback),
    "details_": (f"details_{ALPHA}_5", on_callback),
    "ban_": (f"ban_{ALPHA}_5", on_callback),
    "ban_cat_": (f"ban_cat_spam_{ALPHA}_5", on_callback),
    "ban_sev_": (f"ban_sev_high_spam_{ALPHA}_5", on_callback),
    "ban_cancel_": (f"ban_cancel_{ALPHA}", on_callback),
    "why_": (f"why_ban_cat_spam_{ALPHA}_5", on_callback),
}
# Taken by a step of the open /security question.
WIZARD_BUTTONS = (
    "sec_chan_",
    "sec_preset_",
    "sec_net_",
    "sec_soc_",
    "sec_ib_",
    "sec_auto_",
    "sec_confirm_",
)


def _prefixes_in_the_code() -> set[str]:
    """The fixed start of every callback_data written in the code."""
    found = set()
    for path in PACKAGE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.keyword) or node.arg != "callback_data":
                continue
            value = node.value
            if isinstance(value, ast.JoinedStr):
                value = value.values[0]
            if isinstance(value, ast.Constant):
                found.add(value.value)
    return found


def _tap_update(app, data: str) -> Update:
    query = {
        "id": "q",
        "from": {"id": ADMIN, "is_bot": False, "first_name": "a"},
        "chat_instance": "c",
        "data": data,
        "message": {
            "message_id": 1,
            "date": int(time.time()),
            "chat": {"id": ADMIN, "type": "private"},
        },
    }
    return Update.de_json({"update_id": 1, "callback_query": query}, app.bot)


def test_the_table_knows_every_button_in_the_code() -> None:
    known = (*BUTTONS, *WIZARD_BUTTONS)
    unknown = {p for p in _prefixes_in_the_code() if not p.startswith(known)}
    assert not unknown, f"add these buttons to the table: {unknown}"


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", sorted(BUTTONS))
async def test_a_button_reaches_its_handler(bot: _Bot, prefix: str) -> None:  # noqa: F811
    data, expected = BUTTONS[prefix]
    update = _tap_update(bot.app, data)
    taken_by = next(h for h in bot.app.handlers[0] if h.check_update(update) not in (None, False))
    assert taken_by.callback is expected


@pytest.mark.parametrize("prefix", WIZARD_BUTTONS)
def test_a_wizard_button_has_a_step(bot: _Bot, prefix: str) -> None:  # noqa: F811
    wizard = next(h for h in bot.app.handlers[0] if isinstance(h, ConversationHandler))
    steps = [h for handlers in wizard.states.values() for h in handlers]
    assert any(
        isinstance(h, CallbackQueryHandler) and h.pattern.match(f"{prefix}x") for h in steps
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "label"),
    [(1, "Level"), (2, "Sharing"), (3, "Profile checks"), (4, "Automation")],
)
async def test_a_dashboard_change_button_opens_its_question(
    bot: _Bot, step: int, label: str  # noqa: F811
) -> None:
    await bot.tap(f"setup_ed_{step}_{ALPHA}")

    assert bot.sent, "the tap was swallowed"
    assert bot.sent[-1][1].startswith(f"Change: {label}")


# --- what the protected chat is called ---


def _chat_app(chat_type: str) -> SimpleNamespace:
    chat = SimpleNamespace(type=chat_type, title="Harbor Readers", username="harbor")
    return SimpleNamespace(
        bot=SimpleNamespace(get_chat=AsyncMock(return_value=chat), send_message=AsyncMock())
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("chat_type", "word"), [("supergroup", "group"), ("channel", "channel")])
async def test_an_admitted_joiner_is_told_what_the_chat_is(chat_type: str, word: str) -> None:
    app = _chat_app(chat_type)

    await telegram_actions.notify_user_result(app, 5, approved=True, channel_id=ALPHA)
    await telegram_actions.notify_letting_in(app, ALPHA, 5, with_link=True)

    told = [call.kwargs for call in app.bot.send_message.await_args_list]
    assert [m["text"] for m in told] == ["verified", "verified"]
    assert all(m["reply_markup"].inline_keyboard[0][0].text == f"Open {word}" for m in told)


# Words that name a channel as such, or a setting or table of that name.
_CHANNEL_ON_PURPOSE = (
    "group or channel",
    "For a channel, remove me",
    "a channel calls it",
    "is a public channel",
    "channel settings and make the channel private",
    "Protected channel",
)


def _texts_in_the_code() -> list[tuple[str, str]]:
    """Every written sentence of the package, without docstrings and log lines."""
    found = []
    for path in PACKAGE.rglob("*.py"):
        if path.name in ("db.py", "config.py", "chain_mapping.py"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        unsaid = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                unsaid.add(node.value)
            if isinstance(node, ast.Call) and ast.unparse(node.func).startswith("logger."):
                unsaid.update(ast.walk(node))
        found.extend(
            (f"{path.name}:{node.lineno}", node.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and node not in unsaid
            and isinstance(node.value, str)
            and " " in node.value
        )
    return found


def test_no_message_calls_a_protected_chat_a_channel_unasked() -> None:
    wrong = []
    for where, text in _texts_in_the_code():
        for phrase in _CHANNEL_ON_PURPOSE:
            text = text.replace(phrase, "")
        if re.search(r"(?i)\bchannels?\b|cross-channel", text):
            wrong.append((where, text))
    assert not wrong, wrong


# --- the alert about a link that could not be sent ---


@pytest.mark.asyncio
async def test_the_link_not_sent_alert_says_where_to_act(installed: None) -> None:
    app = verifyflow._blocked_app()

    await _ask_to_join(app, CHAT)
    await drain_alerts()

    (card,) = verifyflow._cards(app)
    assert "/held" in card
