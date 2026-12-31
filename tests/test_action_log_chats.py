"""The action log: rows about a chat as a whole."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from singulr import db as app_database
from singulr.bot import chat_setup, security_wizard, tenant_reset
from singulr.models import ActionLog, ChatRole
from singulr.services.action_log import Action, record_action
from singulr.services.chat_migration import forget_moves, move_chat
from tests import test_security_wizard
from tests.test_action_log import _log
from tests.test_ban_scoping import _add
from tests.test_chat_setup import ADDER_ID, _callback_update, _context, _member_update
from tests.test_review_findings import _channel

pytestmark = pytest.mark.usefixtures("app_db")

CHAT = -100901
STAFF = -100902
BOT_ID = 999
ADMIN_NAME = "Ada (@ada)"


async def _store(*rows: ChatRole) -> None:
    async with app_database.SessionLocal() as session:
        await _add(session, *rows)


async def _rows() -> list[ActionLog]:
    async with app_database.SessionLocal() as session:
        return await _log(session)


def _facts(row: ActionLog) -> tuple:
    return (
        row.action,
        row.channel_id,
        row.chat_title,
        row.actor_kind,
        row.actor_id,
        row.actor_name,
        row.subject_id,
        row.reason,
    )


def _by_admin(action: str, reason: str = "", chat: int = CHAT, title: str = "Harbor") -> tuple:
    return (action, chat, title, "admin", ADDER_ID, ADMIN_NAME, None, reason)


def _by_bot(action: str, reason: str = "", chat: int = CHAT, title: str = "Harbor") -> tuple:
    return (action, chat, title, "bot", None, None, None, reason)


def _name(user) -> None:
    user.first_name, user.last_name, user.username = "Ada", None, "ada"


def _support(role: str = "ops") -> ChatRole:
    return ChatRole(
        chat_id=STAFF,
        role=role,
        title="Staff",
        chat_type="supergroup",
        assigned_by=ADDER_ID,
        attached_channel_id=CHAT,
    )


def _pending(chat_id: int, title: str) -> ChatRole:
    return ChatRole(
        chat_id=chat_id,
        role="pending",
        title=title,
        chat_type="supergroup",
        assigned_by=ADDER_ID,
    )


def _membership(old: str, new: str, *, chat_id: int = CHAT, title: str = "Harbor") -> MagicMock:
    update = _member_update(
        chat_id=chat_id, chat_type="supergroup", title=title, old_status=old, new_status=new
    )
    _name(update.my_chat_member.from_user)
    return update


def _bot_context() -> MagicMock:
    context = _context()
    context.bot.id = BOT_ID
    context.job_queue = None
    return context


def _tap(data: str) -> MagicMock:
    update = _callback_update(data)
    _name(update.callback_query.from_user)
    return update


async def test_a_given_chat_title_is_stored_trimmed_without_a_role_row() -> None:
    await _store(_channel(CHAT, ADDER_ID, "Stored"))

    await record_action(Action.BOT_ADDED, channel_id=CHAT, chat_title="t" * 300)
    await record_action(Action.BOT_ADDED, channel_id=STAFF, chat_title="Unstored")
    await record_action(Action.BOT_ADDED, channel_id=CHAT, chat_title="")

    assert [row.chat_title for row in await _rows()] == ["t" * 256, "Unstored", "Stored"]


async def test_adding_the_bot() -> None:
    context = _bot_context()

    await chat_setup.on_my_chat_member(_membership("left", "member"), context)
    await chat_setup.on_my_chat_member(_membership("left", "member"), context)

    assert [_facts(row) for row in await _rows()] == [_by_admin("bot_added")]


async def test_adding_the_bot_to_what_may_be_an_upgraded_group() -> None:
    await _store(
        ChatRole(
            chat_id=-901, role="channel", title="Harbor", chat_type="group", assigned_by=ADDER_ID
        )
    )

    await chat_setup.on_my_chat_member(_membership("left", "member"), _bot_context())

    assert [_facts(row) for row in await _rows()] == [
        _by_admin("bot_added", "May be an earlier group under a new id")
    ]


async def test_removing_the_bot() -> None:
    await _store(_channel(CHAT, ADDER_ID))

    await chat_setup.on_my_chat_member(_membership("administrator", "kicked"), _bot_context())

    assert [_facts(row) for row in await _rows()] == [_by_admin("bot_removed")]


async def test_the_bot_leaving_an_alerts_chat_is_filed_under_the_protected_chat() -> None:
    await _store(_channel(CHAT, ADDER_ID), _support())
    update = _membership("member", "left", chat_id=STAFF, title="Staff")
    update.my_chat_member.from_user.id = BOT_ID

    await chat_setup.on_my_chat_member(update, _bot_context())

    assert [_facts(row) for row in await _rows()] == [_by_bot("bot_removed", "Staff")]


async def test_a_later_check_finds_the_bot_gone() -> None:
    await _store(_channel(CHAT, ADDER_ID))
    bot = _context().bot
    bot.get_me = AsyncMock(return_value=MagicMock(id=BOT_ID))
    bot.get_chat_member = AsyncMock(return_value=MagicMock(status="left"))

    await chat_setup.reconcile_stale_installs(bot, ADDER_ID)

    assert [_facts(row) for row in await _rows()] == [
        _by_bot("bot_removed", "Found gone at a later check")
    ]


async def test_a_support_chat_found_gone_after_its_protected_chat_keeps_the_title() -> None:
    await _store(_channel(CHAT, ADDER_ID), _support("log"))
    bot = _context().bot
    bot.get_me = AsyncMock(return_value=MagicMock(id=BOT_ID))
    bot.get_chat_member = AsyncMock(return_value=MagicMock(status="left"))

    await chat_setup.reconcile_stale_installs(bot, ADDER_ID)

    assert [_facts(row) for row in await _rows()] == [
        _by_bot("bot_removed", "Found gone at a later check"),
        _by_bot("bot_removed", "Staff: Found gone at a later check"),
    ]


async def test_a_change_of_the_bots_rights() -> None:
    await _store(_channel(CHAT, ADDER_ID))
    update = _membership("administrator", "administrator")
    update.my_chat_member.new_chat_member.can_restrict_members = False

    await chat_setup.on_my_chat_member(update, _bot_context())

    assert [_facts(row) for row in await _rows()] == [
        _by_admin("rights_changed", "Missing: Ban Users")
    ]


async def test_a_change_of_rights_in_an_alerts_chat_names_that_chat() -> None:
    await _store(_channel(CHAT, ADDER_ID), _support())
    update = _membership("member", "administrator", chat_id=STAFF, title="Staff")

    await chat_setup.on_my_chat_member(update, _bot_context())

    assert [_facts(row) for row in await _rows()] == [
        _by_admin("rights_changed", "Staff: The bot is now an administrator")
    ]


async def test_an_update_that_changes_no_needed_right_writes_no_row() -> None:
    await _store(_channel(CHAT, ADDER_ID))

    await chat_setup.on_my_chat_member(
        _membership("administrator", "administrator"), _bot_context()
    )

    assert await _rows() == []


async def test_choosing_to_protect_a_chat() -> None:
    await _store(_pending(CHAT, "Harbor"))

    await chat_setup.on_chat_setup_callback(_tap(f"chatsetup_channel_{CHAT}"), _bot_context())

    assert [_facts(row) for row in await _rows()] == [_by_admin("protection_on")]


async def test_making_an_alerts_chat() -> None:
    await _store(_channel(CHAT, ADDER_ID), _pending(STAFF, "Staff"))
    context = _bot_context()

    await chat_setup.on_chat_setup_callback(_tap(f"chatsetup_ops_{STAFF}"), context)
    # The same button again changes nothing.
    await chat_setup.on_chat_setup_callback(_tap(f"chatsetup_ops_{STAFF}"), context)

    assert [_facts(row) for row in await _rows()] == [_by_admin("alerts_chat_set", "Staff")]


async def test_picking_the_protected_chat_of_a_log_chat() -> None:
    other = _channel(-100903, ADDER_ID, "Other")
    await _store(_channel(CHAT, ADDER_ID), other, _pending(STAFF, "Staff"))

    await chat_setup.on_chat_attach_callback(
        _tap(f"chatattach_log_{STAFF}_{CHAT}"), _bot_context()
    )

    assert [_facts(row) for row in await _rows()] == [_by_admin("log_chat_set", "Staff")]


async def test_a_chat_moving_to_a_new_id() -> None:
    await _store(_channel(-500, ADDER_ID))

    await move_chat(-500, CHAT)
    await move_chat(-500, CHAT)
    forget_moves()

    assert [_facts(row) for row in await _rows()] == [_by_bot("chat_moved", "Was -500")]


async def test_an_alerts_chat_moving_is_filed_under_the_protected_chat() -> None:
    staff = _support()
    staff.chat_id = -500
    await _store(_channel(CHAT, ADDER_ID), staff)

    await move_chat(-500, STAFF)
    forget_moves()

    assert [_facts(row) for row in await _rows()] == [_by_bot("chat_moved", "Staff: Was -500")]


async def test_saving_the_security_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security_wizard, "is_channel_admin", AsyncMock(return_value=True))
    await _store(_channel(CHAT, ADDER_ID))
    update = test_security_wizard._callback_update("sec_confirm_yes", user_id=ADDER_ID)
    context = MagicMock()
    context.user_data = {
        security_wizard.WIZARD_CHANNEL_KEY: CHAT,
        security_wizard.WIZARD_PRESET_KEY: "strict",
        security_wizard.WIZARD_NETWORK_MODE_KEY: "read",
    }

    await security_wizard.confirm_selected(update, context)

    assert [_facts(row) for row in await _rows()] == [
        ("settings_changed", CHAT, "Harbor", "admin", ADDER_ID, "Admin", None, "Level: Strict")
    ]


async def test_removing_the_set_up() -> None:
    await _store(_channel(CHAT, ADDER_ID), _support())
    bot = _context().bot
    bot.get_chat_member = AsyncMock(return_value=MagicMock(status="administrator"))
    bot.leave_chat = AsyncMock()
    admin = MagicMock(id=ADDER_ID)
    _name(admin)

    await tenant_reset.clear_single_tenant(bot, ADDER_ID, CHAT, admin=admin)

    assert [_facts(row) for row in await _rows()] == [_by_admin("setup_removed")]


async def test_skipping_a_chat_writes_no_row() -> None:
    await _store(_pending(CHAT, "Harbor"))

    await chat_setup.on_chat_setup_callback(_tap(f"chatsetup_skip_{CHAT}"), _bot_context())

    assert await _rows() == []
