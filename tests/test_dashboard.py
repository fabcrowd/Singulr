"""/dashboard: the operator's read-only view of the chats and the action log."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from telegram.error import BadRequest, Forbidden, NetworkError

from singulr import db
from singulr.bot import dashboard
from singulr.config import get_settings
from singulr.models import ActionLog, Ban, ChannelSecuritySettings, ChatRole, Profile, WaitingPerson

OPERATOR = 900
STRANGER = 901
CHAT = -1001234567890123
SECOND = -1002
NEW = -1003
OLD = -1004
ALERTS = -1005
PRIMARY = -1006
THIS_YEAR = datetime.now(UTC).year
BASE = datetime(THIS_YEAR, 1, 10, 12, 0, tzinfo=UTC)


@pytest_asyncio.fixture(autouse=True)
async def _operator(app_db: None, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ADMIN_TELEGRAM_ID", str(OPERATOR))
    monkeypatch.setenv("CHANNEL_ID", "0")
    get_settings.cache_clear()


async def _store(*objects) -> None:
    async with db.SessionLocal() as session:
        session.add_all(objects)
        await session.commit()


def _role(chat_id: int, title: str, role: str = "channel", **kwargs) -> ChatRole:
    return ChatRole(chat_id=chat_id, title=title, role=role, chat_type="supergroup", **kwargs)


def _row(chat_id: int | None, minutes: int = 0, **kwargs) -> ActionLog:
    kwargs.setdefault("action", "held")
    return ActionLog(channel_id=chat_id, at=BASE + timedelta(minutes=minutes), **kwargs)


def _member(status: str = "administrator", **rights) -> MagicMock:
    member = MagicMock()
    member.status = status
    member.can_invite_users = rights.get("invite", True)
    member.can_restrict_members = rights.get("restrict", True)
    return member


def _bot(states: dict | None = None) -> MagicMock:
    """A bot that is a full administrator everywhere not named in `states`."""
    states = states or {}
    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=MagicMock(id=1))

    async def get_chat_member(chat_id: int, user_id: int):
        state = states.get(chat_id, _member())
        if isinstance(state, Exception):
            raise state
        return state

    bot.get_chat_member = AsyncMock(side_effect=get_chat_member)
    bot.get_chat = AsyncMock(return_value=MagicMock(type="supergroup", title="Main Group"))
    bot.send_message = AsyncMock()
    bot.send_document = AsyncMock()
    return bot


def _command(user_id: int = OPERATOR, chat_type: str = "private") -> MagicMock:
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_chat.type = chat_type
    update.message.reply_text = AsyncMock()
    return update


def _press(data: str, user_id: int = OPERATOR, chat_type: str = "private") -> MagicMock:
    update = MagicMock()
    query = update.callback_query
    query.data = data
    query.from_user.id = user_id
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.message.chat.id = user_id
    query.message.chat.type = chat_type
    return update


def _context(bot: MagicMock) -> MagicMock:
    context = MagicMock()
    context.bot = bot
    return context


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _data(keyboard) -> list[str]:
    return [b.callback_data for row in keyboard.inline_keyboard for b in row]


async def _home(bot: MagicMock | None = None):
    update = _command()
    await dashboard.dashboard_command(update, _context(_bot() if bot is None else bot))
    call = update.message.reply_text.await_args
    assert "parse_mode" not in call.kwargs
    return call.args[0], call.kwargs["reply_markup"]


async def _tap(data: str, bot: MagicMock | None = None):
    update = _press(data)
    await dashboard.on_dashboard_callback(update, _context(_bot() if bot is None else bot))
    update.callback_query.answer.assert_awaited_once()
    call = update.callback_query.edit_message_text.await_args
    assert "parse_mode" not in call.kwargs
    return call.args[0], call.kwargs["reply_markup"]


async def _contents() -> dict[str, list[tuple]]:
    """Every column of every row of the tables a screen reads."""
    models = (ChatRole, Ban, ActionLog, ChannelSecuritySettings, WaitingPerson)
    async with db.SessionLocal() as session:
        return {
            model.__tablename__: [
                tuple(row)
                for row in await session.execute(
                    select(model.__table__).order_by(*model.__table__.primary_key)
                )
            ]
            for model in models
        }


# --- access ----------------------------------------------------------------------


async def test_the_operator_in_private_gets_the_chats_screen() -> None:
    text, _ = await _home()
    assert text == dashboard.NO_CHATS_TEXT


@pytest.mark.parametrize("operator", [str(OPERATOR), "0"])
async def test_anyone_else_in_private_is_refused(
    monkeypatch: pytest.MonkeyPatch, operator: str
) -> None:
    monkeypatch.setenv("ADMIN_TELEGRAM_ID", operator)
    get_settings.cache_clear()
    users = [STRANGER] if operator != "0" else [STRANGER, OPERATOR, 0]
    for user_id in users:
        update = _command(user_id)
        await dashboard.dashboard_command(update, _context(_bot()))
        update.message.reply_text.assert_awaited_once_with(
            "Only the configured operator may use /dashboard."
        )


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
async def test_in_a_group_only_the_operator_is_answered(chat_type: str) -> None:
    update = _command(OPERATOR, chat_type)
    await dashboard.dashboard_command(update, _context(_bot()))
    update.message.reply_text.assert_awaited_once_with(
        "Open a private chat with me and send /dashboard."
    )
    stranger = _command(STRANGER, chat_type)
    await dashboard.dashboard_command(stranger, _context(_bot()))
    stranger.message.reply_text.assert_not_awaited()


@pytest.mark.parametrize(
    "data",
    ["dash_home:1", f"dash_chat:{CHAT}", f"dash_log:{CHAT}:1", f"dash_file:{CHAT}"],
)
@pytest.mark.parametrize(("user_id", "chat_type"), [(STRANGER, "private"), (OPERATOR, "supergroup")])
async def test_a_button_does_nothing_for_the_wrong_press(
    data: str, user_id: int, chat_type: str
) -> None:
    await _store(_role(CHAT, "Example Group"), _row(CHAT))
    before = await _contents()
    bot, update = _bot(), _press(data, user_id, chat_type)

    await dashboard.on_dashboard_callback(update, _context(bot))

    update.callback_query.answer.assert_awaited_once()
    update.callback_query.edit_message_text.assert_not_awaited()
    assert not bot.mock_calls
    assert await _contents() == before


# --- the chats screen ------------------------------------------------------------


async def test_the_chats_are_listed_in_three_groups() -> None:
    await _store(
        _role(SECOND, "Second Group"),
        _role(CHAT, "Example Group"),
        _role(NEW, "New Group", "pending"),
        _role(ALERTS, "Example Staff", "ops", attached_channel_id=CHAT),
        _row(CHAT, 5),
        _row(NEW, 60),
        _row(OLD, 100, chat_title="Older Title"),
        _row(OLD, 200, chat_title="Old Group"),
        _row(OLD, 300),
        _row(None, 1),
    )

    text, keyboard = await _home()

    assert "Protected chats: 2 · Not set up yet: 1 · No longer set up: 1" in text
    lines = [line for line in text.splitlines() if line.startswith("•")]
    assert lines == [
        "• Example Group · bot is in the chat · latest action 10 Jan 12:05",
        "• Second Group · bot is in the chat · no actions logged yet",
        "• New Group (not set up yet) · bot is in the chat · latest action 10 Jan 13:00",
        "• Old Group (no longer set up) · latest action 10 Jan 17:00",
        "• Actions not tied to one chat · latest action 10 Jan 12:01",
    ]
    assert "Example Staff" not in text
    assert _data(keyboard) == [
        f"dash_chat:{CHAT}",
        f"dash_chat:{SECOND}",
        f"dash_chat:{NEW}",
        f"dash_chat:{OLD}",
        "dash_chat:none",
    ]


async def test_only_rows_with_no_chat_still_show() -> None:
    await _store(_row(None))
    text, keyboard = await _home()
    assert "• Actions not tied to one chat" in text
    assert _data(keyboard) == ["dash_chat:none"]


async def test_eight_chats_to_a_page() -> None:
    await _store(*[_role(-2000 - n, f"Group {n:02}") for n in range(10)])
    bot = _bot()

    text, keyboard = await _home(bot)
    assert text.count("\n• ") == 8 and "dash_home:2" in _data(keyboard)
    assert "dash_home:0" not in _data(keyboard)
    # Only the chats on the page are asked about.
    assert bot.get_chat_member.await_count == 8

    text, keyboard = await _tap("dash_home:2")
    assert text.count("\n• ") == 2 and "Group 09" in text
    assert _data(keyboard)[-1] == "dash_home:1"


@pytest.mark.parametrize(
    ("state", "words"),
    [
        (_member(), "bot is in the chat"),
        (_member(restrict=False), "bot is in the chat, missing rights"),
        (_member("member"), "bot is in the chat, missing rights"),
        (_member("left"), "bot is not in the chat"),
        (Forbidden("bot was kicked"), "bot is not in the chat"),
        (BadRequest("Chat not found"), "bot is not in the chat"),
        (BadRequest("Something odd"), "could not check"),
        (NetworkError("down"), "could not check"),
    ],
)
async def test_the_live_check_wordings(state, words: str) -> None:
    await _store(_role(CHAT, "Example Group"))
    text, _ = await _home(_bot({CHAT: state}))
    assert f"• Example Group · {words} · no actions logged yet" in text


# --- the chat screen --------------------------------------------------------------


async def test_the_chat_screen_shows_status_and_latest_actions() -> None:
    await _store(
        _role(CHAT, "Example Group"),
        _role(ALERTS, "Example Staff", "ops", attached_channel_id=CHAT),
        ChannelSecuritySettings(channel_id=CHAT, security_preset="strict"),
        Ban(fingerprint_hash="a", channel_id=CHAT, telegram_user_id=1),
        Ban(fingerprint_hash="b", channel_id=CHAT, telegram_user_id=2, status="overturned"),
        Ban(fingerprint_hash="c", channel_id=SECOND, telegram_user_id=3),
        WaitingPerson(channel_id=CHAT, telegram_user_id=4, kind="late", name="Wen"),
        *[_row(CHAT, n, reason=f"reason {n}") for n in range(12)],
    )

    text, keyboard = await _tap(f"dash_chat:{CHAT}")

    assert text.startswith(
        "📊 Example Group\n\nStatus: bot is in the chat\nSecurity level: Strict\n"
        "Alerts chat: Example Staff\nLog chat: none\nActive bans: 1\nWaiting for an admin: 1\n"
    )
    lines = [line for line in text.splitlines() if " · Held" in line]
    assert [line.rsplit(" · ", 1)[1] for line in lines] == [f"reason {n}" for n in range(11, 1, -1)]
    assert text.endswith(f"Log starts 10 Jan {THIS_YEAR}. Times are UTC.")
    assert _data(keyboard) == [f"dash_log:{CHAT}:1", f"dash_chat:{CHAT}", "dash_home:1"]


async def test_missing_rights_are_named_without_the_bracketed_part() -> None:
    await _store(_role(CHAT, "Example Group"))
    bot = _bot({CHAT: _member(invite=False, restrict=False)})
    text, _ = await _tap(f"dash_chat:{CHAT}", bot)
    assert "Status: bot is in the chat, missing rights: Invite Users via Link and Ban Users\n" in text


async def test_rows_with_no_chat_count_for_the_primary_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CHANNEL_ID", str(PRIMARY))
    get_settings.cache_clear()
    await _store(
        Ban(fingerprint_hash="a", channel_id=None, telegram_user_id=1),
        Ban(fingerprint_hash="b", channel_id=PRIMARY, telegram_user_id=2),
        Profile(
            telegram_user_id=3, channel_id=None, fingerprint_hash="p", status="held",
            keystroke_profile={}, device_type="desktop",
        ),
        WaitingPerson(channel_id=PRIMARY, telegram_user_id=4, kind="late", name="Wen"),
    )

    text, _ = await _tap(f"dash_chat:{PRIMARY}")

    # No set-up row: Telegram is asked for the title.
    assert text.startswith("📊 Main Group\n")
    assert "Active bans: 2\nWaiting for an admin: 2\n" in text
    assert "Security level: Balanced" in text
    assert "No actions logged yet." in text and "Log starts" not in text


async def test_a_chat_no_longer_set_up() -> None:
    await _store(_row(OLD, chat_title="Old Group"), Ban(fingerprint_hash="a", channel_id=OLD))
    bot = _bot()

    text, _ = await _tap(f"dash_chat:{OLD}", bot)

    assert text.startswith("📊 Old Group\n\nStatus: no longer set up\nActive bans: 1\n\n")
    for gone in ("Security level", "Alerts chat", "Log chat", "Waiting for"):
        assert gone not in text
    assert not bot.mock_calls


async def test_the_rows_with_no_chat_show_only_actions() -> None:
    await _store(_row(None, action="unbanned", actor_kind="operator"))
    text, keyboard = await _tap("dash_chat:none")
    assert text.startswith(
        "📊 Actions not tied to one chat\n\nLatest actions\n10 Jan 12:00 · Unbanned · "
        "by the operator\n"
    )
    assert "dash_log:none:1" in _data(keyboard)


async def test_chats_named_only_in_the_settings_are_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CHANNEL_ID", str(PRIMARY))
    monkeypatch.setenv("ADMIN_OPS_CHAT_ID", str(ALERTS))
    monkeypatch.setenv("LOG_CHANNEL_ID", str(SECOND))
    get_settings.cache_clear()

    text, _ = await _tap(f"dash_chat:{PRIMARY}")

    assert f"Alerts chat: {ALERTS}\nLog chat: {SECOND}\n" in text


async def test_an_alerts_chat_saved_in_the_security_settings_is_shown() -> None:
    await _store(
        _role(CHAT, "Example Group"),
        ChannelSecuritySettings(channel_id=CHAT, admin_ops_chat_id=ALERTS),
    )

    text, _ = await _tap(f"dash_chat:{CHAT}")

    assert f"Alerts chat: {ALERTS}\n" in text


async def test_an_alerts_chat_with_rows_of_its_own() -> None:
    await _store(
        _role(CHAT, "Example Group"),
        _role(NEW, "New Group", "pending"),
        _role(ALERTS, "Example Staff", "ops", attached_channel_id=CHAT),
        _row(ALERTS, action="bot_added", reason="own row"),
        _row(OLD, chat_title="Old Group"),
    )

    text, keyboard = await _home()
    lines = [line for line in text.splitlines() if line.startswith("•")]
    assert lines[2] == "• Example Staff (alerts or log chat) · latest action 10 Jan 12:00"
    assert _data(keyboard) == [f"dash_chat:{c}" for c in (CHAT, NEW, ALERTS, OLD)]
    assert "Protected chats: 1 · Not set up yet: 1 · No longer set up: 1" in text

    bot = _bot()
    text, _ = await _tap(f"dash_chat:{ALERTS}", bot)
    assert text.startswith(
        "📊 Example Staff\n\nStatus: alerts or log chat of Example Group\n\nLatest actions\n"
        "10 Jan 12:00 · Bot added · by the bot · own row\n"
    )
    assert not bot.mock_calls

    bot = await _file(f"dash_file:{ALERTS}")
    assert "own row" in bot.send_document.await_args.args[1].decode("utf-8-sig")


# --- the full log ------------------------------------------------------------------


async def test_fifteen_rows_to_a_page_newest_first() -> None:
    await _store(
        _role(CHAT, "Example Group"),
        *[_row(CHAT, n // 2, reason=f"row {n}") for n in range(31)],
    )

    text, keyboard = await _tap(f"dash_log:{CHAT}:1")
    assert text.startswith("📊 Example Group · full log\nPage 1 of 3 · 31 actions\n")
    order = [line.rsplit(" · ", 1)[1] for line in text.splitlines() if " · Held" in line]
    # Rows of the same minute: the one written later comes first.
    assert order == [f"row {n}" for n in range(30, 15, -1)]
    assert _data(keyboard) == [
        f"dash_log:{CHAT}:2",
        f"dash_file:{CHAT}",
        f"dash_chat:{CHAT}",
    ]
    assert f"Log starts 10 Jan {THIS_YEAR}. Times are UTC." in text

    text, keyboard = await _tap(f"dash_log:{CHAT}:99")
    assert "Page 3 of 3" in text and "row 0" in text
    assert _data(keyboard)[0] == f"dash_log:{CHAT}:2"


async def test_refresh_with_nothing_new_is_not_an_error() -> None:
    update = _press("dash_home:1")
    update.callback_query.edit_message_text.side_effect = BadRequest("Message is not modified")
    await dashboard.on_dashboard_callback(update, _context(_bot()))
    update.callback_query.edit_message_text.side_effect = BadRequest("Something else")
    with pytest.raises(BadRequest):
        await dashboard.on_dashboard_callback(update, _context(_bot()))


# --- the action line ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (
            {"subject_id": 123, "subject_name": "Ann Lee (@ann)", "reason": "Known ban match."},
            "Held · Ann Lee (@ann) [123] · by the bot · Known ban match.",
        ),
        (
            {"action": "approved", "subject_id": 9, "actor_kind": "admin", "actor_id": 5,
             "actor_name": "Carol (@carol)"},
            "Approved · [9] · by Carol (@carol)",
        ),
        ({"actor_kind": "admin", "actor_id": 5}, "Held · by admin [5]"),
        ({"actor_kind": "operator"}, "Held · by the operator"),
        ({"actor_kind": "member"}, "Held · by the member"),
        ({"action": "something_new"}, "something_new · by the bot"),
        ({"reason": "x" * 150}, f"Held · by the bot · {'x' * 99}…"),
    ],
)
def test_the_action_line(fields: dict, expected: str) -> None:
    fields.setdefault("actor_kind", "bot")
    fields.setdefault("reason", "")
    assert dashboard._action_line(_row(CHAT, **fields)) == f"10 Jan 12:00 · {expected}"


def test_a_row_of_another_year_names_it() -> None:
    row = ActionLog(at=datetime(2001, 12, 31, 14, 2), action="held", actor_kind="bot", reason="")
    assert dashboard._action_line(row).startswith("31 Dec 2001 14:02 · Held")


def test_a_name_cannot_reorder_the_line() -> None:
    marks = "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\u061c"
    row = _row(
        CHAT, subject_name=f"Ann{marks} Lee", actor_kind="admin", actor_id=5,
        actor_name="Ca\u202erol", reason="o\u202ek",
    )
    assert dashboard._action_line(row) == "10 Jan 12:00 · Held · Ann Lee · by Carol · ok"


# --- limits ------------------------------------------------------------------------


async def test_every_screen_fits_one_message_and_every_button_its_data() -> None:
    title, name = "🦜" * 256, "🦜" * 256
    chats = [CHAT - n for n in range(60)]
    await _store(*[_role(chat_id, title) for chat_id in chats])
    await _store(
        _role(ALERTS, title, "ops", attached_channel_id=CHAT),
        _role(NEW, title, "log", attached_channel_id=CHAT),
        *[
            _row(
                CHAT, n, action="y" * 32, subject_id=10**15, subject_name=name,
                actor_kind="admin", actor_id=10**15, actor_name=name, reason="🦜" * 1000,
            )
            for n in range(40)
        ],
        _row(None),
    )
    screens = [await _home(), await _tap("dash_home:8")]
    screens += [await _tap(f"dash_chat:{CHAT}"), await _tap(f"dash_log:{CHAT}:2")]

    for text, keyboard in screens:
        assert _units(text) <= 4096
        assert all(len(data.encode()) <= 64 for data in _data(keyboard))
    assert screens[-1][0].count(" · by ") == 15


# --- the file ----------------------------------------------------------------------


async def _file(data: str) -> MagicMock:
    bot, update = _bot(), _press(data)
    await dashboard.on_dashboard_callback(update, _context(bot))
    update.callback_query.edit_message_text.assert_not_awaited()
    return bot


async def test_the_file_holds_every_row_untrimmed() -> None:
    await _store(
        _row(CHAT, 0, chat_title="Example Group", subject_id=5, subject_name="=cmd()",
             actor_kind="bot", reason="r" * 500),
        _row(CHAT, 1, action="approved", actor_kind="admin", actor_id=7,
             actor_name="Zoë (@z)", reason="-1"),
        _row(CHAT, -1, subject_name="\t=1", reason="\r=2\u202e"),
    )

    bot = await _file(f"dash_file:{CHAT}")

    call = bot.send_document.await_args
    assert call.args[0] == OPERATOR
    assert call.kwargs["filename"] == f"singulr-log-{CHAT}-{datetime.now(UTC):%Y%m%d}.csv"
    assert call.kwargs["caption"] == "3 actions. Times are UTC."
    raw = call.args[1]
    assert raw.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert rows == [
        "time_utc,action,chat_id,chat_title,person,person_id,actor_kind,actor,actor_id,reason"
        .split(","),
        [f"{THIS_YEAR}-01-10T12:01:00+00:00", "approved", str(CHAT), "", "", "", "admin",
         "Zoë (@z)", "7", "'-1"],
        [f"{THIS_YEAR}-01-10T12:00:00+00:00", "held", str(CHAT), "Example Group", "'=cmd()",
         "5", "bot", "", "", "r" * 500],
        # Stored values stay whole; only a leading tab or return is guarded.
        [f"{THIS_YEAR}-01-10T11:59:00+00:00", "held", str(CHAT), "", "'\t=1", "",
         "bot", "", "", "'\r=2\u202e"],
    ]


async def test_a_capped_file_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dashboard, "FILE_ROW_CAP", 2)
    await _store(*[_row(None, n) for n in range(3)])

    bot = await _file("dash_file:none")

    call = bot.send_document.await_args
    assert call.kwargs["caption"] == "Newest 2 of 3 actions."
    assert call.kwargs["filename"].startswith("singulr-log-no-chat-")
    assert len(call.args[1].decode("utf-8-sig").splitlines()) == 3


async def test_no_rows_no_file() -> None:
    bot = await _file(f"dash_file:{CHAT}")
    bot.send_message.assert_awaited_once_with(OPERATOR, "No actions logged yet.")
    bot.send_document.assert_not_awaited()


# --- read only ----------------------------------------------------------------------


async def test_no_screen_or_button_changes_anything() -> None:
    await _store(
        _role(CHAT, "Example Group"),
        _role(NEW, "New Group", "pending"),
        _role(ALERTS, "Example Staff", "ops", attached_channel_id=CHAT),
        Ban(fingerprint_hash="a", channel_id=CHAT),
        ChannelSecuritySettings(channel_id=CHAT, security_preset="strict"),
        WaitingPerson(channel_id=CHAT, telegram_user_id=4, kind="late", name="Wen"),
        _row(CHAT),
        _row(OLD),
        _row(ALERTS),
    )
    before = await _contents()
    assert all(before.values())
    gone = _bot({CHAT: Forbidden("kicked"), NEW: BadRequest("chat not found")})

    await _home(gone)
    for data in ("dash_home:1", f"dash_chat:{CHAT}", f"dash_chat:{NEW}", f"dash_chat:{OLD}",
                 f"dash_chat:{ALERTS}", f"dash_log:{CHAT}:1"):
        await _tap(data, gone)
    await _file(f"dash_file:{CHAT}")

    assert await _contents() == before
