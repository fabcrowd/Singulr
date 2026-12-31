"""/dashboard: the operator's read-only view of the chats served and what was done in them."""

from __future__ import annotations

import asyncio
import csv
import io
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from math import ceil

from sqlalchemy import func, select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden
from telegram.ext import ContextTypes

from singulr.bot.callbacks import answer_callback
from singulr.bot.chat_setup import (
    _DEPARTED_STATUSES,
    ROLE_CHANNEL,
    ROLE_LOG,
    ROLE_OPS,
    ROLE_PENDING,
    _level_name,
)
from singulr.bot.install_help import missing_rights
from singulr.config import get_settings
from singulr.db import SessionLocal
from singulr.models import ActionLog, Ban, ChannelSecuritySettings, ChatRole
from singulr.services.action_log import (
    Action,
    ChatLog,
    chats_with_rows,
    count_rows,
    first_row_at,
    newest_rows,
)
from singulr.services.chat_scope import of_this_chat
from singulr.services.reinstatement import BAN_STATUS_ACTIVE
from singulr.services.telegram_actions import resolve_admin_ops_chat_id, resolve_log_chat_id
from singulr.services.waiting import utc, waiting_people

logger = logging.getLogger(__name__)

NOT_OPERATOR_TEXT = "Only the configured operator may use /dashboard."
OPEN_PRIVATE_TEXT = "Open a private chat with me and send /dashboard."
NO_CHATS_TEXT = "No chats yet. Add me to a group to begin."
NO_ROWS_TEXT = "No actions logged yet."
NO_CHAT_TITLE = "Actions not tied to one chat"

CHATS_PER_PAGE = 8
LATEST_ROWS = 10
LOG_ROWS_PER_PAGE = 15
FILE_ROW_CAP = 10_000

# Widths in UTF-16 code units, Telegram's measure. Fifteen full lines, a header and a
# footer stay within one message.
_TITLE_WIDTH = 60
_BUTTON_WIDTH = 40
_PERSON_WIDTH = 48
_ACTOR_WIDTH = 32
_REASON_WIDTH = 100
_LINE_WIDTH = 260

# In the order they are listed. _STAFF is an alerts or log chat with rows of its own.
_PROTECTED, _PENDING, _STAFF, _GONE = range(4)
_GROUP_NOTES = {
    _PROTECTED: "",
    _PENDING: " (not set up yet)",
    _STAFF: " (alerts or log chat)",
    _GONE: " (no longer set up)",
}
# Telegram is asked about these only.
_CHECKED = (_PROTECTED, _PENDING)
# Characters that reorder the text of a line: marks, embeddings, overrides and isolates.
_REORDERING = dict.fromkeys(
    (0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A))
)

_IN, _MISSING, _OUT, _UNKNOWN = "in", "missing", "out", "unknown"
_STATE_WORDS = {
    _IN: "bot is in the chat",
    _MISSING: "bot is in the chat, missing rights",
    _OUT: "bot is not in the chat",
    _UNKNOWN: "could not check",
}
# Telegram's refusals that say the bot is not there.
_NOT_THERE = (
    "chat not found",
    "member not found",
    "user not found",
    "user_not_participant",
    "participant_id_invalid",
    "not a member",
)

_LABELS = {
    Action.ADMITTED: "Admitted",
    Action.FLAGGED: "Admitted with a note",
    Action.HELD: "Held",
    Action.DENIED: "Denied",
    Action.APPROVED: "Approved",
    Action.DECLINED: "Declined",
    Action.BANNED: "Banned",
    Action.UNBANNED: "Unbanned",
    Action.APPEAL_FILED: "Appeal filed",
    Action.APPEAL_REFUSED: "Appeal refused",
    Action.EXPIRED: "Request expired",
    Action.BOT_ADDED: "Bot added",
    Action.BOT_REMOVED: "Bot removed",
    Action.RIGHTS_CHANGED: "Rights changed",
    Action.PROTECTION_ON: "Protection turned on",
    Action.ALERTS_CHAT_SET: "Alerts chat set",
    Action.LOG_CHAT_SET: "Log chat set",
    Action.CHAT_MOVED: "Chat moved",
    Action.SETTINGS_CHANGED: "Settings saved",
    Action.SETUP_REMOVED: "Set-up removed",
}
_ACTORS = {"bot": "by the bot", "operator": "by the operator", "member": "by the member"}

Screen = tuple[str, InlineKeyboardMarkup]


@dataclass(frozen=True)
class _Chat:
    """One chat of the list. `chat_type` is None when no set-up says what it is."""

    chat_id: int
    title: str
    group: int
    chat_type: str | None
    latest: datetime | None
    # For an alerts or log chat: the title of the protected chat it serves.
    serves: str | None = None


def _is_operator(user_id: int) -> bool:
    # Imported here: handlers imports this module.
    from singulr.bot.handlers import _is_bot_admin

    return _is_bot_admin(user_id)


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _trim(text: str, width: int) -> str:
    """One line of at most `width` UTF-16 code units."""
    text = " ".join(text.translate(_REORDERING).split())
    if _units(text) <= width:
        return text
    # "ignore" drops the half of a character that the cut would leave.
    cut = text.encode("utf-16-le")[: (width - 1) * 2].decode("utf-16-le", errors="ignore")
    return f"{cut}…"


def _when(at: datetime) -> str:
    at = utc(at).astimezone(UTC)
    year = "" if at.year == datetime.now(UTC).year else f" {at.year}"
    return f"{at.day} {at:%b}{year} {at:%H:%M}"


def _day(at: datetime) -> str:
    at = utc(at).astimezone(UTC)
    return f"{at.day} {at:%b %Y}"


def _actor(row: ActionLog) -> str:
    known = _ACTORS.get(row.actor_kind)
    if known:
        return known
    if row.actor_name:
        return f"by {_trim(row.actor_name, _ACTOR_WIDTH)}"
    return f"by admin [{row.actor_id}]" if row.actor_id else "by an admin"


def _action_line(row: ActionLog) -> str:
    parts = [_when(row.at), _LABELS.get(row.action, row.action)]
    person = _trim(row.subject_name or "", _PERSON_WIDTH)
    if row.subject_id:
        person = f"{person} [{row.subject_id}]".lstrip()
    if person:
        parts.append(person)
    parts.append(_actor(row))
    if row.reason and row.reason.strip():
        parts.append(_trim(row.reason, _REASON_WIDTH))
    return _trim(" · ".join(parts), _LINE_WIDTH)


def _key(chat_id: int | None) -> str:
    return "none" if chat_id is None else str(chat_id)


async def _load_chats(session) -> tuple[list[_Chat], ChatLog | None]:
    """The chats in the order they are listed, and the log of the rows with no chat."""
    logged = await chats_with_rows(session)
    no_chat = logged.pop(None, None)
    roles = {row.chat_id: row for row in (await session.scalars(select(ChatRole))).all()}
    protected = {chat_id for chat_id, row in roles.items() if row.role == ROLE_CHANNEL}
    primary = get_settings().channel_id
    if primary:
        protected.add(primary)

    def title_of(chat_id: int) -> str:
        row, log = roles.get(chat_id), logged.get(chat_id)
        return (row.title if row else "") or (log.title if log else None) or str(chat_id)

    def chat(chat_id: int, group: int) -> _Chat:
        row, log = roles.get(chat_id), logged.get(chat_id)
        attached = row.attached_channel_id if row and group == _STAFF else None
        return _Chat(
            chat_id,
            title_of(chat_id),
            group,
            (row.chat_type or None) if row else None,
            utc(log.latest) if log else None,
            title_of(attached) if attached else None,
        )

    chats = [chat(chat_id, _PROTECTED) for chat_id in protected]
    chats += [
        chat(chat_id, _PENDING)
        for chat_id, row in roles.items()
        if row.role == ROLE_PENDING and chat_id not in protected
    ]
    chats += [
        chat(chat_id, _STAFF)
        for chat_id in logged
        if chat_id in roles
        and roles[chat_id].role in (ROLE_OPS, ROLE_LOG)
        and chat_id not in protected
    ]
    chats += [
        chat(chat_id, _GONE)
        for chat_id in logged
        if chat_id not in roles and chat_id not in protected
    ]
    chats.sort(
        key=lambda c: (
            c.group,
            c.latest is None,
            -c.latest.timestamp() if c.latest else 0,
            c.title.casefold(),
        )
    )
    return chats, no_chat


async def _live_state(bot, chat: _Chat) -> tuple[str, list[str], str]:
    """The bot's state in a chat now, the rights it lacks and the title to show. Reads only."""
    title, chat_type = chat.title, chat.chat_type
    try:
        if chat_type is None:
            found = await bot.get_chat(chat.chat_id)
            chat_type = found.type
            if title == str(chat.chat_id):
                title = found.title or title
        me = await bot.get_me()
        member = await bot.get_chat_member(chat.chat_id, me.id)
    except Forbidden:
        return _OUT, [], title
    except BadRequest as exc:
        if any(said in str(exc).lower() for said in _NOT_THERE):
            return _OUT, [], title
        logger.info("Could not check my membership of %s: %s", chat.chat_id, exc)
        return _UNKNOWN, [], title
    except Exception as exc:  # noqa: BLE001 — a failed check must not stop the screen
        logger.info("Could not check my membership of %s: %s", chat.chat_id, exc)
        return _UNKNOWN, [], title
    if member.status in _DEPARTED_STATUSES or (
        member.status == "restricted" and getattr(member, "is_member", True) is False
    ):
        return _OUT, [], title
    # Without the bracketed part, which explains other apps' names for a switch.
    missing = [label.split(" (")[0] for label in missing_rights(member, chat_type)]
    return (_MISSING if missing else _IN), missing, title


def _button(label: str) -> str:
    return _trim(label, _BUTTON_WIDTH)


async def _home_screen(bot, page: int) -> Screen:
    async with SessionLocal() as session:
        chats, no_chat = await _load_chats(session)
    if not chats and not no_chat:
        return NO_CHATS_TEXT, InlineKeyboardMarkup([])
    pages = max(1, ceil(len(chats) / CHATS_PER_PAGE))
    page = min(max(page, 1), pages)
    shown = chats[(page - 1) * CHATS_PER_PAGE : page * CHATS_PER_PAGE]
    states = await asyncio.gather(
        *(_live_state(bot, chat) for chat in shown if chat.group in _CHECKED)
    )
    live = iter(states)

    counts = {group: sum(chat.group == group for chat in chats) for group in _GROUP_NOTES}
    lines = []
    rows = []
    for chat in shown:
        parts = []
        title = chat.title
        if chat.group in _CHECKED:
            state, _, title = next(live)
            parts.append(_STATE_WORDS[state])
        parts.append(
            f"latest action {_when(chat.latest)}" if chat.latest else "no actions logged yet"
        )
        lines.append(
            f"• {_trim(title, _BUTTON_WIDTH)}{_GROUP_NOTES[chat.group]} · {' · '.join(parts)}"
        )
        rows.append(
            [InlineKeyboardButton(_button(title), callback_data=f"dash_chat:{chat.chat_id}")]
        )
    # The rows with no chat close the list.
    if no_chat and page == pages:
        lines.append(f"• {NO_CHAT_TITLE} · latest action {_when(no_chat.latest)}")
        rows.append(
            [InlineKeyboardButton(_button(NO_CHAT_TITLE), callback_data="dash_chat:none")]
        )
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton("◂ Previous", callback_data=f"dash_home:{page - 1}"))
    if page < pages:
        nav.append(InlineKeyboardButton("Next ▸", callback_data=f"dash_home:{page + 1}"))
    if nav:
        rows.append(nav)
    text = "\n".join(
        [
            "📊 Singulr dashboard",
            "",
            f"Protected chats: {counts[_PROTECTED]} · Not set up yet: {counts[_PENDING]}"
            f" · No longer set up: {counts[_GONE]}",
            "",
            *lines,
            "",
            "Times are UTC. Tap a chat for its latest actions.",
        ]
    )
    return text, InlineKeyboardMarkup(rows)


async def _status_lines(bot, session, chat: _Chat) -> tuple[list[str], str]:
    """The lines about a chat that is set up or once was, and the title to head them."""
    if chat.group == _STAFF:
        of = f" of {_trim(chat.serves, _TITLE_WIDTH)}" if chat.serves else ""
        return [f"Status: alerts or log chat{of}"], chat.title
    bans = await session.scalar(
        select(func.count())
        .select_from(Ban)
        .where(Ban.status == BAN_STATUS_ACTIVE, of_this_chat(Ban.channel_id, chat.chat_id))
    )
    if chat.group == _GONE:
        return ["Status: no longer set up", f"Active bans: {bans}"], chat.title
    titles = dict((await session.execute(select(ChatRole.chat_id, ChatRole.title))).all())
    security = await session.get(ChannelSecuritySettings, chat.chat_id)
    waiting = len(await waiting_people(session, [chat.chat_id]))
    # The lookups below open their own sessions, and Telegram is asked after the last
    # read, so no read waits.
    await session.close()

    def named(chat_id: int | None) -> str:
        if not chat_id:
            return "none"
        return _trim(titles.get(chat_id) or str(chat_id), _TITLE_WIDTH)

    # As the bot itself finds them, settings included.
    override = security.admin_ops_chat_id if security else None
    alerts = named(await resolve_admin_ops_chat_id(chat.chat_id, override=override))
    log_chat = named(await resolve_log_chat_id(chat.chat_id))
    state, missing, title = await _live_state(bot, chat)
    status = _STATE_WORDS[state]
    if missing:
        status = f"{status}: {' and '.join(missing)}"
    return [
        f"Status: {status}",
        f"Security level: {_level_name(security)}",
        f"Alerts chat: {alerts}",
        f"Log chat: {log_chat}",
        f"Active bans: {bans}",
        f"Waiting for an admin: {waiting}",
    ], title


async def _chat_screen(bot, chat_id: int | None) -> Screen:
    async with SessionLocal() as session:
        rows = await newest_rows(session, chat_id, limit=LATEST_ROWS)
        first = await first_row_at(session, chat_id)
        if chat_id is None:
            status, title = [], NO_CHAT_TITLE
        else:
            chats, _ = await _load_chats(session)
            # A button can outlive both the set-up and the rows.
            chat = next(
                (c for c in chats if c.chat_id == chat_id),
                _Chat(chat_id, str(chat_id), _GONE, None, None),
            )
            status, title = await _status_lines(bot, session, chat)

    lines = [f"📊 {_trim(title, _TITLE_WIDTH)}", ""]
    if status:
        lines += [*status, ""]
    if rows:
        lines += ["Latest actions", *map(_action_line, rows)]
        lines += ["", f"Log starts {_day(first)}. Times are UTC."]
    else:
        lines.append(NO_ROWS_TEXT)
    key = _key(chat_id)
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Full log", callback_data=f"dash_log:{key}:1")],
            [
                InlineKeyboardButton("↻ Refresh", callback_data=f"dash_chat:{key}"),
                InlineKeyboardButton("◂ Chats", callback_data="dash_home:1"),
            ],
        ]
    )
    return "\n".join(lines), keyboard


async def _log_screen(chat_id: int | None, page: int) -> Screen:
    async with SessionLocal() as session:
        total = await count_rows(session, chat_id)
        pages = max(1, ceil(total / LOG_ROWS_PER_PAGE))
        page = min(max(page, 1), pages)
        rows = await newest_rows(
            session,
            chat_id,
            limit=LOG_ROWS_PER_PAGE,
            offset=(page - 1) * LOG_ROWS_PER_PAGE,
        )
        first = await first_row_at(session, chat_id)
        if chat_id is None:
            title = NO_CHAT_TITLE
        else:
            chats, _ = await _load_chats(session)
            title = next((c.title for c in chats if c.chat_id == chat_id), str(chat_id))

    lines = [
        f"📊 {_trim(title, _TITLE_WIDTH)} · full log",
        f"Page {page} of {pages} · {total} action{'' if total == 1 else 's'}",
        "",
    ]
    if rows:
        lines += [*map(_action_line, rows), "", f"Log starts {_day(first)}. Times are UTC."]
    else:
        lines.append(NO_ROWS_TEXT)
    key = _key(chat_id)
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton("◂ Newer", callback_data=f"dash_log:{key}:{page - 1}"))
    if page < pages:
        nav.append(InlineKeyboardButton("Older ▸", callback_data=f"dash_log:{key}:{page + 1}"))
    keyboard = [nav] if nav else []
    keyboard.append([InlineKeyboardButton("Send as file", callback_data=f"dash_file:{key}")])
    keyboard.append([InlineKeyboardButton("◂ Back", callback_data=f"dash_chat:{key}")])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def _cell(text: str | None) -> str:
    """Text a spreadsheet program shows as text and never runs as a formula."""
    if not text:
        return ""
    return f"'{text}" if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def _csv_file(rows: list[ActionLog]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        "time_utc,action,chat_id,chat_title,person,person_id,actor_kind,actor,actor_id,reason"
        .split(",")
    )
    for row in rows:
        writer.writerow(
            [
                utc(row.at).astimezone(UTC).isoformat(timespec="seconds"),
                _cell(row.action),
                # The ids stay numbers: a group's id starts with "-" and is no formula.
                row.channel_id,
                _cell(row.chat_title),
                _cell(row.subject_name),
                row.subject_id,
                _cell(row.actor_kind),
                _cell(row.actor_name),
                row.actor_id,
                _cell(row.reason),
            ]
        )
    # The byte order mark makes spreadsheet programs read the names as UTF-8.
    return buffer.getvalue().encode("utf-8-sig")


async def _send_file(bot, to: int, chat_id: int | None) -> None:
    async with SessionLocal() as session:
        total = await count_rows(session, chat_id)
        rows = await newest_rows(session, chat_id, limit=FILE_ROW_CAP)
    if not rows:
        await bot.send_message(to, NO_ROWS_TEXT)
        return
    if total > len(rows):
        caption = f"Newest {len(rows):,} of {total:,} actions."
    else:
        caption = f"{total:,} action{'' if total == 1 else 's'}. Times are UTC."
    name = "no-chat" if chat_id is None else str(chat_id)
    await bot.send_document(
        to,
        _csv_file(rows),
        filename=f"singulr-log-{name}-{datetime.now(UTC):%Y%m%d}.csv",
        caption=caption,
    )


async def dashboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send the operator the list of chats."""
    message = update.message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user:
        return
    if chat.type != ChatType.PRIVATE:
        if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP) and _is_operator(user.id):
            await message.reply_text(OPEN_PRIVATE_TEXT)
        return
    if not _is_operator(user.id):
        await message.reply_text(NOT_OPERATOR_TEXT)
        return
    text, keyboard = await _home_screen(context.bot, 1)
    await message.reply_text(text, reply_markup=keyboard)


async def on_dashboard_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the screen a dashboard button names, in the same message."""
    query = update.callback_query
    if not query or not query.data or not query.from_user:
        return
    await answer_callback(query)
    if not query.message or query.message.chat.type != ChatType.PRIVATE:
        return
    if not _is_operator(query.from_user.id):
        return

    screen, _, rest = query.data.partition(":")
    try:
        if screen == "dash_home":
            text, keyboard = await _home_screen(context.bot, int(rest))
        else:
            key, _, page = rest.partition(":")
            chat_id = None if key == "none" else int(key)
            if screen == "dash_chat":
                text, keyboard = await _chat_screen(context.bot, chat_id)
            elif screen == "dash_log":
                text, keyboard = await _log_screen(chat_id, int(page))
            elif screen == "dash_file":
                await _send_file(context.bot, query.message.chat.id, chat_id)
                return
            else:
                return
    except ValueError:
        logger.info("Unreadable dashboard button: %s", query.data)
        return
    try:
        await query.edit_message_text(text, reply_markup=keyboard)
    except BadRequest as exc:
        # Refresh with nothing new.
        if "not modified" not in str(exc).lower():
            raise
