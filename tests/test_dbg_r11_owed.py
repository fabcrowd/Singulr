"""Round 11: what the owner of an owed invite link is told while a right is still off."""

from __future__ import annotations

import pytest
from telegram import Update

from singulr.bot.handlers import NOTHING_WAITING_TEXT
from tests.test_chat_migration import (
    ADMIN,
    LINK,
    OLD,
    TITLE,
    _add,
    _bot_admin,
    _promoted,
    _role,
    bot_app,  # noqa: F401
)
from tests.test_dbg_r9_setuptext import _start, _tap
from tests.verify_helpers import drain_alerts

SUPERGROUP = {"id": OLD, "type": "supergroup", "title": TITLE}


def _without(telegram, right: str) -> None:
    """The stand-in answers getChatMember about the bot with this one switch off."""
    accept = telegram.request

    async def request(url, method, request_data=None, **kwargs):
        status, body = await accept(url, method, request_data, **kwargs)
        if url.endswith("getChatMember"):
            body = body.replace(f'"{right}": true'.encode(), f'"{right}": false'.encode())
        return status, body

    telegram.request = request


async def _protect_in_the_group(app) -> None:
    await _add(_role(OLD, "pending"))
    await app.process_update(_tap(app, f"chatsetup_channel_{OLD}", SUPERGROUP))
    await drain_alerts()


async def test_the_owed_link_names_ban_users_while_it_is_off(bot_app) -> None:  # noqa: F811
    app, telegram = bot_app
    _without(telegram, "can_restrict_members")
    await _protect_in_the_group(app)

    await app.process_update(_start(app))
    await drain_alerts()

    [sent] = telegram.sent(ADMIN)
    assert LINK in sent
    assert "I am missing: Ban Users." in sent
    assert "cannot ban anyone" in sent
    assert "The invite link works without it." in sent


async def test_a_grant_without_ban_users_says_it_once(bot_app) -> None:  # noqa: F811
    app, telegram = bot_app
    telegram.rights = False
    await _protect_in_the_group(app)
    telegram.rights = True

    granted = _promoted(app, chat_type="supergroup").to_dict()
    granted["my_chat_member"]["new_chat_member"] = {
        **_bot_admin(),
        "can_restrict_members": False,
    }
    await app.process_update(Update.de_json(granted, app.bot))
    await drain_alerts()

    [sent] = telegram.sent(ADMIN)
    assert LINK in sent and "I am missing: Ban Users." in sent
    assert "Admin guide" in sent


async def test_start_before_the_grant_says_the_link_will_come(bot_app) -> None:  # noqa: F811
    app, telegram = bot_app
    telegram.rights = False
    await _protect_in_the_group(app)

    await app.process_update(_start(app))
    await drain_alerts()

    [reply] = telegram.sent(ADMIN)
    assert reply != NOTHING_WAITING_TEXT
    assert "I am missing: Invite Users via Link" in reply
    assert "When that is done I will send you the invite link here." in reply
    assert LINK not in reply


def _no_link(telegram, status: int) -> None:
    """The stand-in answers createChatInviteLink with this error."""
    accept = telegram.request

    async def request(url, method, request_data=None, **kwargs):
        if url.endswith("createChatInviteLink"):
            return status, b'{"ok":false,"description":"no link"}'
        return await accept(url, method, request_data, **kwargs)

    telegram.request = request


@pytest.mark.parametrize("status", [400, 500])
async def test_no_link_on_start_is_not_called_a_working_link(bot_app, status) -> None:  # noqa: F811
    app, telegram = bot_app
    _without(telegram, "can_restrict_members")
    _no_link(telegram, status)
    await _protect_in_the_group(app)

    await app.process_update(_start(app))
    await drain_alerts()

    reply = telegram.sent(ADMIN)[0]
    assert ("could not make the invite link" if status == 400 else "no invite link") in reply
    assert "The invite link works without it." not in reply
    assert reply.count("I am missing:") == (1 if status == 400 else 0)


async def test_no_link_on_the_grant_still_names_ban_users(bot_app) -> None:  # noqa: F811
    app, telegram = bot_app
    telegram.rights = False
    await _protect_in_the_group(app)
    telegram.rights = True
    _no_link(telegram, 500)

    granted = _promoted(app, chat_type="supergroup").to_dict()
    granted["my_chat_member"]["new_chat_member"] = {
        **_bot_admin(),
        "can_restrict_members": False,
    }
    await app.process_update(Update.de_json(granted, app.bot))
    await drain_alerts()

    failed, rights = telegram.sent(ADMIN)
    assert "Telegram did not answer" in failed
    assert "The invite link works without it." not in failed
    assert "I am missing: Ban Users." in rights
