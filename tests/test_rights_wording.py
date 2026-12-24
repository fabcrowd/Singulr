"""The rights hint names the switch in every app's words and gives steps that can be done."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import BadRequest

from singulr.bot import chat_setup
from singulr.bot.install_help import (
    INVITE_RIGHT,
    missing_rights,
    rights_text,
    send_share_link,
)
from tests.test_chat_setup import (  # noqa: F401 — fixtures
    CHANNEL_CHAT_ID,
    _callback_update,
    _context,
    _fresh_settings,
    _pending_harbor,
    _replies,
    session_factory,
)

PLAIN_STEPS = (
    'Open "Harbor", tap its name, tap Edit, tap Administrators, tap Add Admin and pick me. '
    f"Turn on {INVITE_RIGHT} and Ban Users and save."
)


def _bot(**member) -> MagicMock:
    bot = MagicMock()
    bot.create_chat_invite_link = AsyncMock(side_effect=BadRequest("Not enough rights"))
    bot.get_me = AsyncMock(return_value=SimpleNamespace(id=999))
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(**member))
    return bot


def test_the_invite_right_has_one_name_for_every_app() -> None:
    assert INVITE_RIGHT == (
        "Invite Users via Link (some apps call it Add Users, a channel calls it "
        "Add Subscribers)"
    )
    plain = SimpleNamespace(status="member")
    assert missing_rights(plain, "supergroup") == [INVITE_RIGHT, "Ban Users"]
    assert missing_rights(plain, "channel") == [INVITE_RIGHT]
    assert INVITE_RIGHT in chat_setup.admin_install_guide_text()


def test_a_plain_member_is_told_how_to_add_the_bot() -> None:
    text = rights_text("Harbor", [INVITE_RIGHT, "Ban Users"], "member")

    assert PLAIN_STEPS in text
    assert "tap me" not in text


def test_an_administrator_is_told_to_tap_the_bot() -> None:
    text = rights_text("Harbor", ["Ban Users"], "administrator")

    assert "tap Administrators, tap me. Turn it on and save." in text


@pytest.mark.parametrize(
    ("member", "steps"),
    [
        ({"status": "member"}, PLAIN_STEPS),
        (
            {"status": "administrator", "can_invite_users": False, "can_restrict_members": False},
            "tap Administrators, tap me.",
        ),
    ],
)
async def test_a_link_refused_for_rights_names_every_right_once(member, steps) -> None:
    reply = AsyncMock()

    said = await send_share_link(_bot(**member), reply, -100, "Harbor", chat_type="supergroup")

    [text] = [call.args[0] for call in reply.await_args_list]
    assert said is True
    assert text.count("I am missing:") == 1
    assert f"I am missing: {INVITE_RIGHT} and Ban Users." in text
    assert steps in text
    assert text.endswith("Then send /setup and tap Get invite link.")


async def test_the_protect_tap_says_the_rights_once(session_factory) -> None:  # noqa: F811
    await _pending_harbor(session_factory)
    update = _callback_update(f"chatsetup_channel_{CHANNEL_CHAT_ID}")
    context = _context()
    failing = _bot(status="member")
    context.bot.create_chat_invite_link = failing.create_chat_invite_link
    context.bot.get_me = failing.get_me
    context.bot.get_chat_member = failing.get_chat_member

    await chat_setup.on_chat_setup_callback(update, context)

    [text] = _replies(update)
    assert text.count("I am missing:") == 1
    assert PLAIN_STEPS in text
