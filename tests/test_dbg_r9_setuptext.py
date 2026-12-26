"""Round 9: the group-side setup reply, the policy view's title, and the shared-host start order."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path

from telegram import Update

from singulr.models import ChannelSecuritySettings
from tests.verify_helpers import drain_alerts
from tests.test_chat_migration import (
    ADMIN,
    LINK,
    OLD,
    TITLE,
    _add,
    _promoted,
    _role,
    _user,
    bot_app,  # noqa: F401
)

REPO = Path(__file__).resolve().parents[1]


def _tap(app, data: str, chat: dict) -> Update:
    query = {
        "id": "q",
        "from": _user(ADMIN),
        "chat_instance": "c",
        "data": data,
        "message": {"message_id": 5, "date": int(time.time()), "chat": chat},
    }
    return Update.de_json({"update_id": 32, "callback_query": query}, app.bot)


def _start(app) -> Update:
    message = {
        "message_id": 9,
        "date": int(time.time()),
        "chat": {"id": ADMIN, "type": "private"},
        "from": _user(ADMIN),
        "text": "/start",
        "entities": [{"type": "bot_command", "offset": 0, "length": 6}],
    }
    return Update.de_json({"update_id": 33, "message": message}, app.bot)


# --- rewalk-admin-setup:1: Protect this chat tapped in the group itself ----------


async def test_protect_in_the_group_without_rights_says_one_step_is_left(bot_app) -> None:  # noqa: F811
    app, telegram = bot_app
    await _add(_role(OLD, "pending"))
    telegram.rights = False

    group = {"id": OLD, "type": "group", "title": TITLE}
    await app.process_update(_tap(app, f"chatsetup_channel_{OLD}", group))
    await drain_alerts()

    [reply] = telegram.sent(OLD)
    assert reply.startswith(f'"{TITLE}" is registered. One step is left before I can protect it.')
    assert "is now protected" not in reply
    assert reply.count("I am missing: Invite Users via Link") == 1
    assert "invite link in private" in reply and LINK not in reply

    telegram.rights = True
    await app.process_update(_promoted(app))
    await app.process_update(_promoted(app))
    await drain_alerts()

    [sent] = [text for text in telegram.sent(ADMIN) if LINK in text]
    assert sent.startswith(f'✅ "{TITLE}" is now protected.')
    assert not [text for text in telegram.sent(OLD) if LINK in text]


async def test_start_sends_the_link_the_bot_could_not_send_before(bot_app) -> None:  # noqa: F811
    app, telegram = bot_app
    await _add(_role(OLD, "pending"))
    telegram.rights = False
    started = False
    accept = telegram.request

    async def request(url, method, request_data=None, **kwargs):
        # Telegram lets a bot write to someone only after they have tapped Start.
        to_admin = url.endswith("sendMessage") and request_data.parameters["chat_id"] == ADMIN
        if to_admin and not started:
            return 403, b'{"ok":false,"error_code":403,"description":"Forbidden: not started"}'
        return await accept(url, method, request_data, **kwargs)

    telegram.request = request
    group = {"id": OLD, "type": "group", "title": TITLE}
    await app.process_update(_tap(app, f"chatsetup_channel_{OLD}", group))
    telegram.rights = True
    await app.process_update(_promoted(app))
    await drain_alerts()
    assert not telegram.sent(ADMIN)

    started = True
    await app.process_update(_start(app))
    await drain_alerts()

    [sent] = telegram.sent(ADMIN)
    assert sent.startswith(f'✅ "{TITLE}" is now protected.') and LINK in sent

    await app.process_update(_start(app))
    await drain_alerts()
    assert len([text for text in telegram.sent(ADMIN) if LINK in text]) == 1


# --- rewalk-admin-setup:2: the policy view names its chat ------------------------


async def test_view_security_policy_starts_with_the_chat_title(bot_app) -> None:  # noqa: F811
    app, telegram = bot_app
    await _add(
        _role(OLD),
        ChannelSecuritySettings(channel_id=OLD, wizard_completed_at=datetime.now(UTC)),
    )

    private = {"id": ADMIN, "type": "private"}
    await app.process_update(_tap(app, f"setup_pv_{OLD}", private))

    [reply] = telegram.sent(ADMIN)
    assert reply.startswith(f'"{TITLE}"\nLevel: ')


# --- rewalk-operator:0: the smoke test comes after the token ---------------------


def test_shared_host_runbook_runs_the_smoke_test_after_the_token_is_set() -> None:
    text = (REPO / "docs" / "DEPLOY_SHARED_HOST.md").read_text(encoding="utf-8")
    start = text.split("\n## Start\n")[1].split("\n## ")[0]
    assert start.lower().index("set `bot_token` in `.env`") < start.lower().index("smoke-deploy.ps1")
