"""Install and /reset defects found in debugging round 2."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import Update
from telegram.error import TimedOut

from singulr.bot import chat_setup, tenant_reset
from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.models import ChatRole
from singulr.services.telegram_actions import resolve_admin_ops_chat_id, resolve_log_chat_id
from tests import telegram_fake as fake

pytestmark = pytest.mark.asyncio

ADMIN, ADDER = 4242, 999
CHAT_A, CHAT_B, STAFF = -1001, -1002, -1003


def _row(chat_id: int, role: str, title: str, by: int = ADMIN, attached: int | None = None):
    return ChatRole(
        chat_id=chat_id,
        role=role,
        title=title,
        chat_type="supergroup",
        assigned_by=by,
        attached_channel_id=attached,
    )


async def _add(*rows) -> None:
    async with SessionLocal() as session:
        session.add_all(rows)
        await session.commit()


async def _get(chat_id: int) -> ChatRole | None:
    async with SessionLocal() as session:
        return await session.get(ChatRole, chat_id)


def _query(data: str, bot) -> MagicMock:
    query = MagicMock(data=data)
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.from_user.id = ADMIN
    query.get_bot.return_value = bot
    query.message.chat.type = "private"
    query.message.reply_text = AsyncMock()
    return MagicMock(callback_query=query)


def _admin_bot() -> MagicMock:
    bot = MagicMock()
    bot.get_chat_member = AsyncMock(return_value=MagicMock(status="administrator"))
    bot.get_chat_administrators = AsyncMock(return_value=[])
    bot.leave_chat = AsyncMock()
    bot.create_chat_invite_link = AsyncMock(return_value=MagicMock(invite_link="L"))
    bot.get_chat = AsyncMock(return_value=MagicMock(username=None))
    bot.send_message = AsyncMock()
    return bot


# --- /reset reports only what it removed ----------------------------------------


def _bot_that_stops_confirming(failing: set[int]) -> MagicMock:
    """Confirms the admin once per chat, then times out for the chats in `failing`."""
    bot = _admin_bot()
    seen: set[int] = set()

    async def member(chat_id, _user_id):
        if chat_id in failing and chat_id in seen:
            raise TimedOut()
        seen.add(chat_id)
        return MagicMock(status="creator")

    bot.get_chat_member = member
    bot.get_chat_administrators = AsyncMock(side_effect=TimedOut())
    return bot


async def _warn() -> dict:
    """Send /reset while every admin check works."""
    message = MagicMock()
    message.reply_text = AsyncMock()
    update = MagicMock(message=message)
    update.effective_chat.type = "private"
    update.effective_user.id = ADMIN
    user_data: dict = {}
    await tenant_reset.reset_command(update, MagicMock(bot=_admin_bot(), user_data=user_data))
    return user_data


async def _confirm_reset(bot, user_data: dict) -> str:
    warned = user_data.get("reset_listed")
    update = _query(warned[0] if warned else "reset_confirm", bot)
    context = MagicMock(bot=bot, user_data=user_data)
    await tenant_reset.on_reset_callback(update, context)
    return update.callback_query.edit_message_text.await_args.args[0]


async def test_reset_names_a_chat_it_could_not_remove(app_db) -> None:
    await _add(_row(CHAT_A, "channel", "Alpha"), _row(CHAT_B, "channel", "Bravo"))

    text = await _confirm_reset(_bot_that_stops_confirming({CHAT_B}), await _warn())

    removed, _, failed = text.partition("I could not remove")
    assert "Alpha" in removed and "Bravo" not in removed, text
    assert "Bravo" in failed and "/reset again" in failed, text
    assert await _get(CHAT_A) is None and await _get(CHAT_B) is not None


async def test_reset_that_removed_nothing_does_not_say_complete(app_db) -> None:
    await _add(_row(CHAT_A, "channel", "Alpha"))

    text = await _confirm_reset(_bot_that_stops_confirming({CHAT_A}), await _warn())

    assert "reset complete" not in text and "already cleared" not in text, text
    assert "I could not remove" in text and "Alpha" in text
    assert await _get(CHAT_A) is not None


def _bot_that_cannot_check(failing: set[int]) -> MagicMock:
    """Every admin check of the chats in `failing` times out, the first one too."""
    bot = _admin_bot()

    async def member(chat_id, _user_id):
        if chat_id in failing:
            raise TimedOut()
        return MagicMock(status="creator")

    bot.get_chat_member = member
    bot.get_chat_administrators = AsyncMock(side_effect=TimedOut())
    return bot


@pytest.mark.parametrize("failing", [{CHAT_B}, {CHAT_A, CHAT_B}])
async def test_reset_names_a_listed_chat_it_cannot_check_at_confirm(app_db, failing) -> None:
    # Bravo was installed by someone else, so only the warning shows it is this admin's.
    await _add(_row(CHAT_A, "channel", "Alpha"), _row(CHAT_B, "channel", "Bravo", by=ADDER))

    text = await _confirm_reset(_bot_that_cannot_check(failing), await _warn())

    removed, _, failed = text.partition("I could not remove")
    assert "Bravo" in failed and "/reset again" in failed, text
    assert "Bravo" not in removed and "already cleared" not in text, text
    assert ("Alpha" in failed.partition("I left these")[0]) == (CHAT_A in failing), text
    assert await _get(CHAT_B) is not None


async def test_reset_after_a_restart_with_unchecked_chats_removes_nothing(app_db) -> None:
    await _add(_row(CHAT_A, "channel", "Alpha"), _row(CHAT_B, "channel", "Bravo", by=ADDER))

    text = await _confirm_reset(_bot_that_cannot_check({CHAT_A, CHAT_B}), {})

    assert "Nothing was removed" in text and "/reset again" in text, text
    assert await _get(CHAT_A) is not None and await _get(CHAT_B) is not None


# --- moving a chat from one job to the other ------------------------------------


@pytest.fixture
def chats(monkeypatch):
    """No configured primary chat and no global alerts or log chat."""
    settings = get_settings()
    monkeypatch.setattr(settings, "channel_id", 0)
    monkeypatch.setattr(settings, "admin_ops_chat_id", 0)
    monkeypatch.setattr(settings, "log_channel_id", 0)
    return settings


async def _tap(data: str) -> list[str]:
    bot = _admin_bot()
    update = _query(data, bot)
    handler = (
        chat_setup.on_chat_attach_callback
        if data.startswith("chatattach_")
        else chat_setup.on_chat_setup_callback
    )
    await handler(update, MagicMock(bot=bot))
    return [call.args[0] for call in update.callback_query.message.reply_text.await_args_list]


async def test_log_after_alerts_says_alerts_moved(app_db, chats) -> None:
    await _add(_row(CHAT_A, "channel", "Alpha"), _row(STAFF, "pending", "Staff"))

    await _tap(f"chatsetup_ops_{STAFF}")
    told = await _tap(f"chatsetup_log_{STAFF}")

    assert told == [
        "Staff now keeps the record for Alpha.\n\n"
        "Alerts for Alpha no longer go to Staff: they now come to you in private."
    ]


async def test_alerts_after_log_says_the_record_stopped(app_db, chats) -> None:
    await _add(_row(CHAT_A, "channel", "Alpha"), _row(STAFF, "pending", "Staff"))

    await _tap(f"chatsetup_log_{STAFF}")
    told = await _tap(f"chatsetup_ops_{STAFF}")

    assert told == [
        "Alerts for Alpha now go to Staff.\n\nStaff no longer keeps the record for Alpha."
    ]


async def test_the_channel_pick_names_the_chat_that_loses_its_alerts(app_db, chats) -> None:
    await _add(
        _row(CHAT_A, "channel", "Alpha"),
        _row(CHAT_B, "channel", "Bravo"),
        _row(STAFF, "ops", "Staff", attached=CHAT_A),
    )

    told = await _tap(f"chatattach_log_{STAFF}_{CHAT_B}")

    assert told == [
        "Staff now keeps the record for Bravo.\n\n"
        "Alerts for Alpha no longer go to Staff: they now come to you in private."
    ]


async def test_alerts_that_still_reach_the_group_are_not_reported_lost(
    app_db, chats, monkeypatch
) -> None:
    chats.channel_id = CHAT_A
    chats.admin_ops_chat_id = STAFF
    monkeypatch.setenv("ADMIN_OPS_CHAT_ID", str(STAFF))
    await _add(_row(CHAT_A, "channel", "Alpha"), _row(STAFF, "ops", "Staff", attached=CHAT_A))

    told = await _tap(f"chatsetup_log_{STAFF}")

    assert told == ["Staff now keeps the record for Alpha."]


@pytest.mark.parametrize("first, then", [("ops", "log"), ("log", "ops")])
async def test_a_fallback_filled_by_a_tap_ends_with_the_job(app_db, chats, first, then) -> None:
    chats.channel_id = CHAT_A
    await _add(_row(CHAT_A, "channel", "Alpha"), _row(STAFF, "pending", "Staff"))
    resolve = {"ops": resolve_admin_ops_chat_id, "log": resolve_log_chat_id}[first]

    await _tap(f"chatsetup_{first}_{STAFF}")
    told = await _tap(f"chatsetup_{then}_{STAFF}")

    assert "no longer" in told[0], told
    assert not await resolve(CHAT_A)


@pytest.mark.parametrize(
    "role, attr", [("ops", "admin_ops_chat_id"), ("log", "log_channel_id")]
)
async def test_a_replaced_holder_releases_the_fallback_it_filled(app_db, chats, role, attr) -> None:
    chats.channel_id = CHAT_A
    await _add(
        _row(CHAT_A, "channel", "Alpha"),
        _row(STAFF, "pending", "Staff"),
        _row(CHAT_B, "pending", "Crew"),
    )

    await _tap(f"chatsetup_{role}_{STAFF}")
    assert getattr(chats, attr) == STAFF
    await _tap(f"chatsetup_{role}_{CHAT_B}")

    # The fallback is only filled when empty, so a kept one would still name the old chat.
    assert getattr(chats, attr) == CHAT_B


async def test_moving_the_alerts_group_to_another_chat_says_so(app_db, chats) -> None:
    await _add(
        _row(CHAT_A, "channel", "Alpha"),
        _row(CHAT_B, "channel", "Bravo"),
        _row(STAFF, "ops", "Staff", attached=CHAT_A),
    )

    told = await _tap(f"chatattach_ops_{STAFF}_{CHAT_B}")

    assert told == [
        "Alerts for Bravo now go to Staff.\n\n"
        "Alerts for Alpha no longer go to Staff: they now come to you in private."
    ]


@pytest.mark.parametrize("button", ["skip", "channel"])
async def test_skip_and_protect_say_the_alerts_group_is_gone(app_db, chats, button) -> None:
    await _add(
        _row(CHAT_A, "channel", "Alpha", by=ADDER),
        _row(STAFF, "ops", "Staff", attached=CHAT_A),
    )

    told = await _tap(f"chatsetup_{button}_{STAFF}")

    assert (
        "Alerts for Alpha no longer go to Staff: "
        "they now go to the admin who installed it, in private."
    ) in "\n".join(told), told


# --- the administrator who taps Protect is the installer ------------------------


async def test_protect_makes_the_tapping_admin_the_installer(app_db, chats) -> None:
    await _add(_row(CHAT_A, "pending", "Alpha", by=ADDER))
    bot = _admin_bot()
    bot.get_chat_member = AsyncMock(
        return_value=MagicMock(
            status="administrator", can_invite_users=True, can_restrict_members=True
        )
    )
    bot.create_chat_invite_link = AsyncMock(return_value=MagicMock(invite_link="L"))
    bot.get_chat = AsyncMock(return_value=MagicMock(username=None))

    await chat_setup.on_chat_setup_callback(
        _query(f"chatsetup_channel_{CHAT_A}", bot), MagicMock(bot=bot)
    )

    row = await _get(CHAT_A)
    assert (row.role, row.assigned_by) == ("channel", ADMIN)


# --- an anonymous administrator who mentions the bot ----------------------------


async def test_an_anonymous_admins_mention_is_answered(app_db, monkeypatch) -> None:
    app, calls = await fake.built_app(monkeypatch)
    group = {"id": fake.GROUP, "type": "supergroup", "title": "t"}
    message = {
        "message_id": 9,
        "date": int(time.time()),
        "chat": group,
        "from": {"id": 1087968824, "is_bot": True, "first_name": "Group"},
        "sender_chat": group,
        "text": "@bot setup",
        "entities": [{"type": "mention", "offset": 0, "length": 4}],
    }
    calls.clear()

    await app.process_update(Update.de_json({"update_id": 90, "message": message}, app.bot))
    await app.shutdown()

    assert calls.to(fake.GROUP) == ["sendMessage"]
    assert await _get(fake.GROUP) is None
