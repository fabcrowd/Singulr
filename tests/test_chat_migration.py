"""A group that Telegram upgrades to a supergroup keeps everything under its new id."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from telegram import Update
from telegram.error import NetworkError
from telegram.request import HTTPXRequest

from singulr.bot import chat_setup, group_gate, handlers
from singulr.config import get_settings
from singulr.db import Base, SessionLocal
from singulr.models import (
    AppealRecord,
    Ban,
    ChannelSecuritySettings,
    ChatRole,
    IPSession,
    MessageLog,
    Profile,
    VerificationToken,
    WaitingPerson,
)
from singulr.services import chat_migration, telegram_actions
from singulr.services.chat_migration import move_chat
from tests.verify_helpers import drain_alerts

OLD = -5413716702
NEW = -1005900901301
OTHER = -1009999
ADMIN = 4242
BOT = 123456
TITLE = "Singulr live test"
LINK = "https://t.me/+fresh"
UPGRADED = f'"{TITLE}" was upgraded by Telegram to a supergroup. It is still protected.'
IGNORE = "You can ignore my earlier question about this chat."


class Telegram:
    """Answers Bot API calls in-process; names of upgraded chats are refused."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.upgraded: dict[int, int] = {}
        # Calls naming an upgraded chat that still get an answer before the refusals start.
        self.answered_first = 0
        self.rights = True
        # Method name to the description Telegram refuses it with.
        self.refused: dict[str, str] = {}
        # Accounts Telegram shows as outside the chat; everyone else is its creator.
        self.outside: set[int] = set()
        # Method names that get no answer at all.
        self.unreachable: set[str] = set()

    def sent(self, chat_id: int) -> list[str]:
        return [
            data["text"]
            for name, data in self.calls
            if name == "sendMessage" and data["chat_id"] == chat_id
        ]

    async def request(self, url, method, request_data=None, **_kwargs):
        name = url.rsplit("/", 1)[1]
        data = dict(request_data.parameters) if request_data else {}
        self.calls.append((name, data))
        chat = data.get("chat_id")
        if name in self.unreachable:
            raise NetworkError("no answer")
        if name in self.refused:
            refusal = {"ok": False, "error_code": 400, "description": self.refused[name]}
            return 400, json.dumps(refusal).encode()
        if chat in self.upgraded and self.answered_first > 0:
            self.answered_first -= 1
        elif chat in self.upgraded:
            return 400, json.dumps(
                {
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: group chat was upgraded",
                    "parameters": {"migrate_to_chat_id": self.upgraded[chat]},
                }
            ).encode()
        if name == "getChat":
            return 400, b'{"ok":false,"error_code":400,"description":"Bad Request: no"}'
        if name == "createChatInviteLink" and not self.rights:
            return 400, b'{"ok":false,"error_code":400,"description":"Bad Request: rights"}'
        result: object = True
        if name == "getMe":
            result = {"id": BOT, "is_bot": True, "first_name": "b", "username": "bot"}
        elif name == "getChatMember":
            result = self._member(data["user_id"])
        elif name == "getChatAdministrators":
            result = [] if ADMIN in self.outside else [self._member(ADMIN)]
        elif name == "sendMessage":
            result = {"message_id": 1, "date": 0, "chat": {"id": chat, "type": "private"}}
        elif name == "createChatInviteLink":
            result = {
                "invite_link": LINK,
                "creator": _user(BOT, is_bot=True),
                "creates_join_request": True,
                "is_primary": False,
                "is_revoked": False,
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def _member(self, user_id: int) -> dict:
        if user_id == BOT:
            return (
                _bot_admin() if self.rights else {"status": "member", "user": _user(BOT, True)}
            )
        if user_id in self.outside:
            return {"status": "left", "user": _user(user_id)}
        return {"status": "creator", "user": _user(user_id), "is_anonymous": False}


def _user(user_id: int, is_bot: bool = False) -> dict:
    return {"id": user_id, "is_bot": is_bot, "first_name": "x"}


def _bot_admin() -> dict:
    rights = (
        "can_be_edited is_anonymous can_manage_chat can_delete_messages can_manage_video_chats "
        "can_restrict_members can_promote_members can_change_info can_invite_users "
        "can_post_stories can_edit_stories can_delete_stories"
    ).split()
    return {"status": "administrator", "user": _user(BOT, True), **dict.fromkeys(rights, True)}


@pytest.fixture
async def bot_app(app_db, monkeypatch):
    telegram = Telegram()

    async def fake(_self, url, method, request_data=None, **kwargs):
        return await telegram.request(url, method, request_data)

    monkeypatch.setattr(HTTPXRequest, "do_request", fake)
    monkeypatch.setenv("BOT_TOKEN", f"{BOT}:" + "A" * 35)
    for name in ("CHANNEL_ID", "ADMIN_OPS_CHAT_ID", "LOG_CHANNEL_ID"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    app = handlers.build_bot_application()
    await app.initialize()
    yield app, telegram
    await app.shutdown()
    get_settings.cache_clear()


async def _add(*rows) -> None:
    async with SessionLocal() as session:
        session.add_all(rows)
        await session.commit()


async def _all(model) -> list:
    async with SessionLocal() as session:
        return list((await session.scalars(select(model))).all())


async def _rows_naming(chat_id: int) -> list[str]:
    """Every table.column that still holds this id."""
    found = []
    async with SessionLocal() as session:
        for table in Base.metadata.sorted_tables:
            for column in table.columns:
                if not column.name.endswith(("chat_id", "channel_id")):
                    continue
                query = select(func.count()).select_from(table).where(column == chat_id)
                if await session.scalar(query):
                    found.append(f"{table.name}.{column.name}")
    return found


def _role(chat_id: int, role: str = "channel", **more) -> ChatRole:
    values = {"title": TITLE, "chat_type": "group", "assigned_by": ADMIN, **more}
    return ChatRole(chat_id=chat_id, role=role, **values)


def _profile(chat_id: int, user_id: int, status: str) -> Profile:
    return Profile(
        telegram_user_id=user_id,
        channel_id=chat_id,
        device_type="mobile",
        fingerprint_hash="f",
        keystroke_profile={},
        status=status,
    )


def _ban(chat_id: int, reason: str, **more) -> Ban:
    return Ban(
        channel_id=chat_id, telegram_user_id=7, fingerprint_hash="f", reason=reason, **more
    )


# --- 1: everything moves ---------------------------------------------------------


async def test_every_stored_chat_id_moves_and_the_old_rows_win(app_db) -> None:
    later = datetime.now(UTC) + timedelta(hours=1)
    await _add(
        _role(OLD),
        _role(NEW, "pending", chat_type="supergroup"),
        _role(-20, "ops", attached_channel_id=OLD),
        _role(-21, "log", attached_channel_id=OLD),
        ChannelSecuritySettings(channel_id=OLD, security_preset="strict"),
        ChannelSecuritySettings(channel_id=NEW, security_preset="relaxed"),
        ChannelSecuritySettings(channel_id=OTHER, admin_ops_chat_id=OLD),
        _profile(OLD, 7, "approved"),
        _profile(NEW, 7, "held"),
        _profile(NEW, 8, "held"),
        WaitingPerson(channel_id=OLD, telegram_user_id=7, kind="appeal", name="old"),
        WaitingPerson(channel_id=NEW, telegram_user_id=7, kind="late_request", name="new"),
        _ban(OLD, "old"),
        _ban(NEW, "new"),
        VerificationToken(token="t", telegram_user_id=7, channel_id=OLD, expires_at=later),
        IPSession(ip_hash="i", telegram_user_id=7, channel_id=OLD, action="approve"),
        MessageLog(telegram_user_id=7, channel_id=OLD, message_features={"private_card": "1"}),
    )
    bans = {ban.reason: ban.id for ban in await _all(Ban)}
    await _add(AppealRecord(telegram_user_id=7, ban_id=bans["new"]))

    moved = await move_chat(OLD, NEW)
    again = await move_chat(OLD, NEW)

    assert (moved.role, moved.assigned_by, moved.title, moved.asked_again) == (
        "channel",
        ADMIN,
        TITLE,
        True,
    )
    assert again is None
    assert await _rows_naming(OLD) == []
    roles = {row.chat_id: row for row in await _all(ChatRole)}
    assert (roles[NEW].role, roles[NEW].chat_type) == ("channel", "supergroup")
    assert [roles[-20].attached_channel_id, roles[-21].attached_channel_id] == [NEW, NEW]
    settings = {row.channel_id: row for row in await _all(ChannelSecuritySettings)}
    assert settings[NEW].security_preset == "strict"
    assert settings[OTHER].admin_ops_chat_id == NEW
    assert sorted((p.telegram_user_id, p.status) for p in await _all(Profile)) == [
        (7, "held"),
        (8, "held"),
    ]
    assert [row.name for row in await _all(WaitingPerson)] == ["old"]
    assert [ban.reason for ban in await _all(Ban)] == ["old"]
    assert [appeal.ban_id for appeal in await _all(AppealRecord)] == [bans["old"]]
    for model in (VerificationToken, IPSession, MessageLog):
        assert [row.channel_id for row in await _all(model)] == [NEW]


async def test_an_alerts_group_keeps_its_attachment(app_db) -> None:
    await _add(
        _role(OTHER),
        _role(OLD, "ops", attached_channel_id=OTHER),
        _role(NEW, "pending"),
        ChannelSecuritySettings(channel_id=OTHER, admin_ops_chat_id=OLD),
    )

    await move_chat(OLD, NEW)

    assert await _rows_naming(OLD) == []
    roles = {row.chat_id: row for row in await _all(ChatRole)}
    assert (roles[NEW].role, roles[NEW].attached_channel_id) == ("ops", OTHER)


async def test_moving_a_chat_the_bot_does_not_know_removes_nothing(app_db) -> None:
    await _add(_role(NEW), ChannelSecuritySettings(channel_id=NEW))

    assert await move_chat(OLD, NEW) is None

    assert [row.chat_id for row in await _all(ChatRole)] == [NEW]
    assert len(await _all(ChannelSecuritySettings)) == 1


# --- 2 and 3: learning of the move and telling the admin -------------------------


def _message(app, chat_id: int, chat_type: str, **fields) -> Update:
    message = {
        "message_id": 9,
        "date": int(time.time()),
        "chat": {"id": chat_id, "type": chat_type, "title": TITLE},
        # Not an administrator: the move is learned whoever Telegram names.
        "from": _user(31337),
        **fields,
    }
    return Update.de_json({"update_id": 30, "message": message}, app.bot)


def _service_messages(app) -> list[Update]:
    return [
        _message(app, OLD, "group", migrate_to_chat_id=NEW),
        _message(app, NEW, "supergroup", migrate_from_chat_id=OLD),
    ]


def _added_to_supergroup(app) -> Update:
    change = {
        "chat": {"id": NEW, "type": "supergroup", "title": TITLE},
        "from": _user(ADMIN),
        "date": int(time.time()),
        "old_chat_member": {"status": "left", "user": _user(BOT, True)},
        "new_chat_member": _bot_admin(),
    }
    return Update.de_json({"update_id": 31, "my_chat_member": change}, app.bot)


def _protect(app, user_id: int = ADMIN) -> Update:
    query = {
        "id": "q",
        "from": _user(user_id),
        "chat_instance": "c",
        "data": f"chatsetup_channel_{OLD}",
        "message": {
            "message_id": 5,
            "date": int(time.time()),
            "chat": {"id": user_id, "type": "private"},
        },
    }
    return Update.de_json({"update_id": 32, "callback_query": query}, app.bot)


async def test_a_move_to_the_same_id_changes_nothing(app_db) -> None:
    await _add(_role(OLD), _profile(OLD, 7, "approved"))

    assert await move_chat(OLD, OLD) is None

    assert [row.chat_id for row in await _all(ChatRole)] == [OLD]
    assert [row.channel_id for row in await _all(Profile)] == [OLD]


@pytest.mark.parametrize("old_status", ["overturned", "expired"])
async def test_an_active_ban_under_the_new_id_is_kept(app_db, old_status) -> None:
    await _add(
        _role(OLD),
        _ban(OLD, "old", status=old_status),
        _ban(NEW, "new", status="active"),
    )
    bans = {ban.reason: ban.id for ban in await _all(Ban)}
    await _add(AppealRecord(telegram_user_id=7, ban_id=bans["old"]))

    await move_chat(OLD, NEW)

    assert [(ban.reason, ban.status, ban.channel_id) for ban in await _all(Ban)] == [
        ("new", "active", NEW)
    ]
    assert [appeal.ban_id for appeal in await _all(AppealRecord)] == [bans["new"]]


@pytest.mark.parametrize(
    ("old_status", "new_status", "kept"),
    [
        ("approved", "banned", "banned"),
        ("held", "banned", "banned"),
        ("banned", "held", "banned"),
        ("left", "held", "held"),
        ("held", "approved", "held"),
        ("approved", "held", "held"),
        ("left", "approved", "approved"),
        ("approved", "left", "approved"),
    ],
)
async def test_the_stricter_profile_state_is_kept(app_db, old_status, new_status, kept) -> None:
    await _add(_role(OLD), _profile(OLD, 7, old_status), _profile(NEW, 7, new_status))

    await move_chat(OLD, NEW)

    assert [(row.status, row.channel_id) for row in await _all(Profile)] == [(kept, NEW)]


# --- settings named by the environment -------------------------------------------


def _env_line(name: str) -> str:
    return (
        f"{name} names group {OLD} that Telegram upgraded to a supergroup with id {NEW}. "
        f"Set {name}={NEW} in the environment; until then I correct it after each restart "
        "only when a call to the old id fails."
    )


def _errors(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelname == "ERROR"]


@pytest.mark.parametrize("name", ["CHANNEL_ID", "ADMIN_OPS_CHAT_ID", "LOG_CHANNEL_ID"])
async def test_an_upgraded_chat_named_by_the_environment_is_logged_once(
    bot_app, monkeypatch, caplog, name
) -> None:
    app, _telegram = bot_app
    monkeypatch.setenv(name, str(OLD))
    get_settings.cache_clear()

    for update in _service_messages(app):
        await app.process_update(update)

    assert _errors(caplog) == [_env_line(name)]


async def test_a_chat_named_only_by_the_database_is_not_logged(bot_app, caplog) -> None:
    app, _telegram = bot_app
    await _add(_role(OTHER), _role(OLD, "log", attached_channel_id=OTHER))
    get_settings().log_channel_id = OLD

    await app.process_update(_service_messages(app)[0])
    await drain_alerts()

    assert _errors(caplog) == []


@pytest.mark.parametrize("pending_first", [False, True])
async def test_an_upgraded_environment_channel_gets_a_stored_row(
    bot_app, monkeypatch, pending_first
) -> None:
    app, _telegram = bot_app
    monkeypatch.setenv("CHANNEL_ID", str(OLD))
    monkeypatch.setenv("ADMIN_TELEGRAM_ID", str(ADMIN))
    get_settings.cache_clear()
    if pending_first:
        await _add(_role(NEW, "pending", chat_type="supergroup"))

    await app.process_update(_service_messages(app)[0])

    [row] = await _all(ChatRole)
    assert (row.chat_id, row.role, row.chat_type, row.title, row.assigned_by) == (
        NEW,
        "channel",
        "supergroup",
        TITLE,
        ADMIN,
    )


async def test_no_row_is_made_without_an_admin_id(bot_app, monkeypatch) -> None:
    app, _telegram = bot_app
    monkeypatch.setenv("CHANNEL_ID", str(OLD))
    monkeypatch.delenv("ADMIN_TELEGRAM_ID", raising=False)
    get_settings.cache_clear()

    await app.process_update(_service_messages(app)[0])

    assert await _all(ChatRole) == []


# --- buttons on cards sent before the upgrade ------------------------------------

NO_RECORD = "I have no record of that person in this chat."
SEE_HELD = " Send /held to see everyone who is waiting."


def _press(app, data: str, user_id: int = ADMIN) -> Update:
    query = {
        "id": "q",
        "from": _user(user_id),
        "chat_instance": "c",
        "data": data,
        "message": {
            "message_id": 5,
            "date": int(time.time()),
            "chat": {"id": user_id, "type": "private"},
        },
    }
    return Update.de_json({"update_id": 50, "callback_query": query}, app.bot)


async def _upgrade_with_a_held_person(app) -> int:
    """A held, banned and appealing person, then the upgrade. Returns the appeal id."""
    await _add(_role(OLD), _profile(OLD, 7, "held"), _ban(OLD, "old", status="overturned"))
    [ban] = await _all(Ban)
    await _add(AppealRecord(telegram_user_id=7, ban_id=ban.id))
    await app.process_update(_service_messages(app)[0])
    await drain_alerts()
    [appeal] = await _all(AppealRecord)
    return appeal.id


@pytest.mark.parametrize(
    "data",
    [
        "permit_{chat}_7",
        "approve_{chat}_7",
        "letin_{chat}_7",
        "decline_{chat}_7",
        "deny_{chat}_7",
        "details_{chat}_7",
        "ban_{chat}_7",
        "ban_cat_ban_evasion_{chat}_7",
        "ban_sev_high_0_{chat}_7",
        "apl_ok_{chat}_{appeal}",
        "apl_no_{chat}_{appeal}",
    ],
)
async def test_a_button_sent_before_the_upgrade_acts_on_the_new_chat(bot_app, data) -> None:
    app, telegram = bot_app
    appeal = await _upgrade_with_a_held_person(app)
    telegram.calls.clear()

    await app.process_update(_press(app, data.format(chat=OLD, appeal=appeal)))
    await drain_alerts()

    chats = {call.get("chat_id") for _name, call in telegram.calls}
    assert NEW in chats and OLD not in chats
    assert not [text for text in telegram.sent(ADMIN) if "no record" in text]
    assert await _rows_naming(OLD) == []


@pytest.mark.parametrize("data", ["permit_{chat}_7", "apl_no_{chat}_{appeal}"])
async def test_after_a_restart_an_old_button_points_to_held(bot_app, data) -> None:
    app, telegram = bot_app
    appeal = await _upgrade_with_a_held_person(app)
    chat_migration._moved_ids.clear()
    telegram.calls.clear()

    await app.process_update(_press(app, data.format(chat=OLD, appeal=appeal)))

    assert telegram.sent(ADMIN) == [NO_RECORD + SEE_HELD]


async def test_a_stranger_in_a_known_chat_gets_the_short_answer(bot_app) -> None:
    app, telegram = bot_app
    await _add(_role(NEW))

    await app.process_update(_press(app, f"permit_{NEW}_999"))

    assert telegram.sent(ADMIN) == [NO_RECORD]


async def test_the_map_of_moved_chats_is_bounded(app_db) -> None:
    chat_migration._moved_ids.clear()
    for index in range(1, 1002):
        await move_chat(-index, -10_000 - index)

    assert len(chat_migration._moved_ids) == 1000
    assert chat_migration.current_chat_id(-1) == -1
    assert chat_migration.current_chat_id(-1001) == -11_001
    chat_migration._moved_ids.clear()


# --- 5: a ban when the bot lacks Ban Users ---------------------------------------

NO_RIGHTS = "Bad Request: not enough rights to restrict/unrestrict chat member"
NOT_REMOVED = (
    'Ban recorded. I could not remove them from "{title}" because Ban Users is turned off '
    "for me. "
)
TAP_AGAIN = (
    NOT_REMOVED + "Turn it on (open the chat, tap its name, tap Administrators, tap me) and "
    "tap the button again, or remove them by hand."
)
# An automatic ban has no button to tap again.
BY_HAND_ONLY = NOT_REMOVED + "Remove them by hand."


def _join_request(app, chat_id: int, user_id: int) -> Update:
    request = {
        "chat": {"id": chat_id, "type": "supergroup", "title": TITLE},
        "from": _user(user_id),
        "user_chat_id": user_id,
        "date": int(time.time()),
    }
    return Update.de_json({"update_id": 60, "chat_join_request": request}, app.bot)


@pytest.mark.parametrize("data", ["deny_{chat}_7", "ban_sev_high_0_{chat}_7"])
@pytest.mark.parametrize(
    ("refusal", "answer"),
    [
        (NO_RIGHTS, TAP_AGAIN.format(title=TITLE)),
        (
            "Bad Request: chat is on fire",
            "Ban recorded. I could not remove them from the chat: Chat is on fire. "
            "Remove them by hand.",
        ),
    ],
)
async def test_a_refused_removal_still_records_the_ban(
    bot_app, caplog, data, refusal, answer
) -> None:
    app, telegram = bot_app
    await _add(_role(NEW), _profile(NEW, 7, "held"))
    telegram.refused["banChatMember"] = refusal
    errors: list[BaseException] = []

    async def on_error(_update, context) -> None:
        errors.append(context.error)

    app.add_error_handler(on_error)

    await app.process_update(_press(app, data.format(chat=NEW)))
    await drain_alerts()

    assert errors == []
    assert [(ban.channel_id, ban.status) for ban in await _all(Ban)] == [(NEW, "active")]
    assert answer in telegram.sent(ADMIN)
    assert not [text for text in telegram.sent(ADMIN) if "banned from" in text]
    warnings = [
        record
        for record in caplog.records
        if record.levelname == "WARNING" and "Could not remove" in record.getMessage()
    ]
    assert [record.exc_info for record in warnings] == [None]

    telegram.calls.clear()
    telegram.outside.add(7)
    await app.process_update(_join_request(app, NEW, 7))
    await drain_alerts()

    assert [data["user_id"] for name, data in telegram.calls if name == "declineChatJoinRequest"] == [7]


@pytest.mark.parametrize(
    ("data", "done"),
    [("deny_{chat}_7", "denied and banned"), ("ban_sev_high_0_{chat}_7", "permanently banned")],
)
async def test_the_same_button_removes_them_once_ban_users_is_on(bot_app, data, done) -> None:
    app, telegram = bot_app
    await _add(_role(NEW), _profile(NEW, 7, "held"))
    telegram.refused["banChatMember"] = NO_RIGHTS
    await app.process_update(_press(app, data.format(chat=NEW)))
    await drain_alerts()
    telegram.refused.clear()
    telegram.calls.clear()

    await app.process_update(_press(app, data.format(chat=NEW)))
    await drain_alerts()

    assert [call["user_id"] for name, call in telegram.calls if name == "banChatMember"] == [7]
    assert [text for text in telegram.sent(ADMIN) if done in text]


# --- the operator of an automatic ban is told when the removal is refused ---------


@pytest.mark.parametrize(
    ("refusal", "answer"),
    [
        (NO_RIGHTS, BY_HAND_ONLY.format(title=TITLE)),
        (
            "Bad Request: chat is on fire",
            "Ban recorded. I could not remove them from the chat: Chat is on fire. "
            "Remove them by hand.",
        ),
    ],
)
async def test_a_refused_automatic_ban_is_told_to_the_admins(
    bot_app, caplog, refusal, answer
) -> None:
    app, telegram = bot_app
    await _add(_role(NEW), _role(OTHER, "ops", attached_channel_id=NEW), _ban(NEW, "auto"))
    telegram.refused["banChatMember"] = refusal

    decision = await handlers.apply_verification_decision(
        app, decision="block", telegram_user_id=7, channel_id=NEW, reason="known bad"
    )
    await drain_alerts()

    assert decision == "block"
    assert [ban.status for ban in await _all(Ban)] == ["active"]
    assert f"User 7. {answer}" in telegram.sent(OTHER)
    assert any("BLOCKED" in text for text in telegram.sent(OTHER))
    warnings = [
        record
        for record in caplog.records
        if record.levelname == "WARNING" and "Could not remove" in record.getMessage()
    ]
    assert [record.exc_info for record in warnings] == [None]


# --- "protected" only when it is -------------------------------------------------

REGISTERED = f'"{TITLE}" is registered. One step is left before I can protect it.'
LINK_LATER = "When that is done I will send you the invite link here."
NOW_PROTECTED = f'✅ "{TITLE}" is now protected.'


async def _run_jobs(app) -> None:
    for job in _held_back(app):
        job.schedule_removal()
        await job.run(app)
    await drain_alerts()


def _held_back(app) -> tuple:
    return app.job_queue.get_jobs_by_name(chat_setup.UPGRADE_QUESTION_JOB)


def _promoted(app, chat_id: int = OLD, chat_type: str = "group") -> Update:
    change = {
        "chat": {"id": chat_id, "type": chat_type, "title": TITLE},
        "from": _user(ADMIN),
        "date": int(time.time()),
        "old_chat_member": {"status": "member", "user": _user(BOT, True)},
        "new_chat_member": _bot_admin(),
    }
    return Update.de_json({"update_id": 33, "my_chat_member": change}, app.bot)


async def _protect_without_rights(app, telegram) -> str:
    await _add(_role(OLD, "pending"))
    telegram.rights = False
    await app.process_update(_protect(app))
    await drain_alerts()
    telegram.rights = True
    [reply] = telegram.sent(ADMIN)
    return reply


def _with_link(telegram) -> list[str]:
    return [text for text in telegram.sent(ADMIN) if LINK in text]


async def test_protect_without_rights_promises_the_link_and_sends_it_once(bot_app) -> None:
    app, telegram = bot_app
    reply = await _protect_without_rights(app, telegram)

    assert reply.startswith(REGISTERED)
    assert "is now protected" not in reply
    assert f"and pick me. Turn on what is named above and save. {LINK_LATER}" in reply
    assert "Get invite link" not in reply

    await app.process_update(_promoted(app))
    await app.process_update(_promoted(app))
    await drain_alerts()

    [sent] = _with_link(telegram)
    assert sent.startswith(f'{NOW_PROTECTED}\n\nHere is the invite link for "{TITLE}":\n{LINK}')


async def test_a_rights_edit_sends_no_link_when_none_is_owed(bot_app) -> None:
    app, telegram = bot_app
    await _add(_role(OLD))

    await app.process_update(_promoted(app))
    await drain_alerts()

    assert _with_link(telegram) == []


async def test_a_link_fetched_by_hand_is_not_sent_again(bot_app) -> None:
    app, telegram = bot_app
    await _protect_without_rights(app, telegram)
    await app.process_update(_press(app, f"setup_link_{OLD}"))

    await app.process_update(_promoted(app))
    await drain_alerts()

    assert len(_with_link(telegram)) == 1


@pytest.mark.parametrize("promotion_first", [True, False])
async def test_an_upgrade_and_a_promotion_give_one_link(bot_app, promotion_first) -> None:
    app, telegram = bot_app
    await _protect_without_rights(app, telegram)
    updates = _service_messages(app)
    promotion = _added_to_supergroup(app)
    updates = [promotion, *updates] if promotion_first else [*updates, promotion]
    updates.append(_promoted(app, NEW, "supergroup"))

    for update in updates:
        await app.process_update(update)
    await _run_jobs(app)

    assert len(_with_link(telegram)) == 1


async def test_a_promotion_of_the_old_group_that_reveals_the_move_gives_one_link(
    bot_app,
) -> None:
    app, telegram = bot_app
    await _protect_without_rights(app, telegram)
    telegram.upgraded = {OLD: NEW}

    await app.process_update(_promoted(app))
    await drain_alerts()

    [sent] = _with_link(telegram)
    assert sent.startswith(UPGRADED)


# --- who gets the owed link -------------------------------------------------------

SECOND_ADMIN = 5555


async def test_an_installer_who_left_gets_no_link_and_it_stays_owed(bot_app) -> None:
    app, telegram = bot_app
    await _protect_without_rights(app, telegram)
    telegram.outside.add(ADMIN)

    await app.process_update(_promoted(app))
    await drain_alerts()

    assert _with_link(telegram) == []
    # Still owed: it goes out at the next rights change once they administer the chat.
    telegram.outside.clear()
    await app.process_update(_promoted(app))
    await drain_alerts()
    assert len(_with_link(telegram)) == 1


async def test_a_current_admin_can_fetch_the_link_the_leaver_did_not_get(bot_app) -> None:
    app, telegram = bot_app
    await _protect_without_rights(app, telegram)
    telegram.outside.add(ADMIN)
    await app.process_update(_promoted(app))

    await app.process_update(_press(app, f"setup_link_{OLD}", SECOND_ADMIN))
    await drain_alerts()

    assert [text for text in telegram.sent(SECOND_ADMIN) if LINK in text]
    assert _with_link(telegram) == []


async def test_a_failed_admin_check_sends_no_link_and_keeps_it_owed(bot_app) -> None:
    app, telegram = bot_app
    await _protect_without_rights(app, telegram)
    telegram.unreachable = {"getChatMember", "getChatAdministrators"}

    await app.process_update(_promoted(app))
    await drain_alerts()

    assert _with_link(telegram) == []
    telegram.unreachable = set()
    await app.process_update(_promoted(app))
    await drain_alerts()
    assert len(_with_link(telegram)) == 1


async def test_the_link_goes_to_the_admin_who_was_promised_it(bot_app) -> None:
    app, telegram = bot_app
    await _add(_role(OLD, "pending"))
    telegram.rights = False
    await app.process_update(_protect(app, SECOND_ADMIN))
    await drain_alerts()
    [promise] = telegram.sent(SECOND_ADMIN)
    assert LINK_LATER in promise
    telegram.rights = True

    await app.process_update(_promoted(app))
    await drain_alerts()

    [sent] = [text for text in telegram.sent(SECOND_ADMIN) if LINK in text]
    assert sent.startswith(NOW_PROTECTED)
    assert _with_link(telegram) == []


# --- no question during an upgrade ------------------------------------------------


def _questions(telegram) -> list[str]:
    """Messages with role buttons, however the question is worded."""
    return [
        data["text"]
        for name, data in telegram.calls
        if name == "sendMessage" and "chatsetup_" in str(data.get("reply_markup"))
    ]


@pytest.mark.parametrize("question_first", [True, False])
async def test_an_upgrade_of_a_registered_chat_asks_nothing(bot_app, question_first) -> None:
    app, telegram = bot_app
    await _add(_role(OLD))
    updates = _service_messages(app)
    added = _added_to_supergroup(app)
    updates = [added, *updates] if question_first else [*updates, added]

    for update in updates:
        await app.process_update(update)
    await _run_jobs(app)

    assert _questions(telegram) == []
    [notice] = [text for text in telegram.sent(ADMIN) if text.startswith(UPGRADED)]
    assert IGNORE not in notice


async def test_the_held_back_question_is_asked_when_no_move_follows(bot_app) -> None:
    app, telegram = bot_app
    await _add(_role(OLD))

    await app.process_update(_added_to_supergroup(app))
    await drain_alerts()
    assert _questions(telegram) == []
    [job] = _held_back(app)
    wait = (job.job.trigger.run_date - datetime.now(UTC)).total_seconds()
    assert 0 < wait <= chat_setup.UPGRADE_QUESTION_DELAY_SECONDS == 3

    await _run_jobs(app)

    assert len(_questions(telegram)) == 1
    # It was asked, so a later move says it can be ignored.
    await app.process_update(_service_messages(app)[0])
    await drain_alerts()
    assert [text for text in telegram.sent(ADMIN) if IGNORE in text]


@pytest.mark.parametrize(
    "other",
    [{"title": "Another"}, {"assigned_by": 1}, {"chat_type": "supergroup"}],
)
async def test_every_other_add_is_asked_at_once(bot_app, other) -> None:
    app, telegram = bot_app
    await _add(_role(OLD, **other))

    await app.process_update(_added_to_supergroup(app))
    await drain_alerts()

    assert len(_questions(telegram)) == 1


@pytest.mark.parametrize("question_first", [True, False])
async def test_the_live_sequence_ends_with_one_protected_chat(bot_app, question_first) -> None:
    app, telegram = bot_app
    await _add(_role(OLD, "pending"))
    telegram.rights = False
    await app.process_update(_protect(app))
    telegram.rights = True

    updates = _service_messages(app)
    if question_first:
        updates.insert(0, _added_to_supergroup(app))
    else:
        updates.append(_added_to_supergroup(app))
    for update in updates:
        await app.process_update(update)
    await drain_alerts()

    [row] = await _all(ChatRole)
    assert (row.chat_id, row.role, row.chat_type) == (NEW, "channel", "supergroup")
    [notice] = [text for text in telegram.sent(ADMIN) if "upgraded" in text]
    assert notice.startswith(UPGRADED)
    assert LINK in notice
    # The question is held back, and the move makes it unnecessary.
    await _run_jobs(app)
    assert IGNORE not in notice
    assert _questions(telegram) == []
    assert not [text for text in telegram.sent(ADMIN) if "What role should" in text]
    assert len([text for text in telegram.sent(ADMIN) if LINK in text]) == 1
    assert telegram.sent(OLD) == [] and telegram.sent(NEW) == []


async def test_the_notice_says_why_there_is_no_link_without_rights(bot_app) -> None:
    app, telegram = bot_app
    await _add(_role(OLD))
    telegram.rights = False

    await app.process_update(_service_messages(app)[0])
    await drain_alerts()

    [notice] = telegram.sent(ADMIN)
    assert notice.startswith(UPGRADED)
    assert "I could not make the invite link" in notice
    assert "tap Add Admin and pick me" in notice


@pytest.mark.parametrize(("role", "job"), [("ops", "alerts group"), ("log", "log chat")])
async def test_an_alerts_or_log_chat_is_told_in_one_sentence(bot_app, role, job) -> None:
    app, telegram = bot_app
    await _add(_role(OTHER), _role(OLD, role, attached_channel_id=OTHER))

    for update in _service_messages(app):
        await app.process_update(update)
    await drain_alerts()

    assert telegram.sent(ADMIN) == [
        f'"{TITLE}" was upgraded by Telegram to a supergroup and is still your {job}.'
    ]
    assert [name for name, _ in telegram.calls if name == "createChatInviteLink"] == []


@pytest.mark.parametrize(
    "call",
    [
        lambda bot: bot.create_chat_invite_link(chat_id=OLD),
        lambda bot: bot.approve_chat_join_request(chat_id=OLD, user_id=7),
        lambda bot: bot.decline_chat_join_request(chat_id=OLD, user_id=7),
        lambda bot: bot.ban_chat_member(chat_id=OLD, user_id=7),
        lambda bot: bot.get_chat_member(chat_id=OLD, user_id=7),
    ],
)
async def test_a_call_naming_the_old_chat_is_retried_with_the_new_one(bot_app, call) -> None:
    app, telegram = bot_app
    await _add(_role(OLD))
    telegram.upgraded = {OLD: NEW}
    telegram.calls.clear()

    await call(app.bot)
    await drain_alerts()

    first = telegram.calls[0][0]
    assert [data["chat_id"] for name, data in telegram.calls if name == first][:2] == [OLD, NEW]
    assert [row.chat_id for row in await _all(ChatRole)] == [NEW]
    assert len([text for text in telegram.sent(ADMIN) if text.startswith(UPGRADED)]) == 1


async def test_the_background_sender_reaches_the_upgraded_alerts_group(bot_app) -> None:
    app, telegram = bot_app
    await _add(_role(OTHER), _role(OLD, "ops", attached_channel_id=OTHER))
    telegram.upgraded = {OLD: NEW}

    delivered = telegram_actions.send_to_chat(app, OLD, "hello")
    await drain_alerts()

    assert delivered.result() == OLD
    assert telegram.sent(NEW) == ["hello"]
    assert await _rows_naming(OLD) == []


async def test_nothing_kept_in_memory_keeps_the_old_id(bot_app) -> None:
    app, _telegram = bot_app
    await _add(_role(OLD))
    group_gate._admin_cache[OLD] = (time.monotonic() + 60, frozenset())
    telegram_actions._private_sent[OLD] = [1.0]
    telegram_actions._not_shown[OLD] = 2
    telegram_actions._counted.add((OLD, 7))
    telegram_actions._held[OLD] = telegram_actions._HeldDigest()
    app.bot_data["watcher_linked_chats"] = {OLD: 0}
    app.user_data[ADMIN]["security_wizard_channel_id"] = OLD
    get_settings().channel_id = OLD

    await app.process_update(_service_messages(app)[0])
    await drain_alerts()

    assert OLD not in group_gate._admin_cache
    assert telegram_actions._private_sent[NEW] == [1.0]
    assert telegram_actions._not_shown == {NEW: 2}
    assert telegram_actions._counted == {(NEW, 7)}
    assert list(telegram_actions._held) == [NEW]
    assert OLD not in app.bot_data["watcher_linked_chats"]
    assert app.user_data[ADMIN]["security_wizard_channel_id"] == NEW
    assert get_settings().channel_id == NEW


@pytest.mark.parametrize("answered_first", [0, 1])
async def test_setup_after_a_missed_upgrade_shows_the_status_and_asks_nothing(
    bot_app, answered_first
) -> None:
    """Seen live: the bot was restarted after the upgrade, so no service message came.

    The refusal that reveals the move can come at any call /setup makes, also after it
    has read its rows.
    """
    app, telegram = bot_app
    await _add(_role(OLD), _role(NEW, "pending", chat_type="supergroup"))
    telegram.upgraded[OLD] = NEW
    telegram.answered_first = answered_first
    command = {
        "message_id": 5,
        "date": int(time.time()),
        "chat": {"id": ADMIN, "type": "private"},
        "from": _user(ADMIN),
        "text": "/setup",
        "entities": [{"type": "bot_command", "offset": 0, "length": 6}],
    }

    await app.process_update(Update.de_json({"update_id": 40, "message": command}, app.bot))
    await drain_alerts()

    [row] = await _all(ChatRole)
    assert (row.chat_id, row.role) == (NEW, "channel")
    texts = telegram.sent(ADMIN)
    assert not [text for text in texts if "What is this chat for?" in text]
    assert not [text for text in texts if "What role should" in text]
    [status] = [text for text in texts if text.startswith("Current setup:")]
    assert TITLE in status
