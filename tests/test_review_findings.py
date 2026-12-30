"""Findings of the cold review: forged buttons, bans, alerts, restarts and small ones."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from telegram import ChatMemberBanned, ChatMemberLeft, ChatMemberMember
from telegram.error import Forbidden

from singulr.bot import chat_setup, handlers
from singulr.config import get_settings
from singulr.copy.member import BANNED_DM
from singulr.db import Base
from singulr.domain.ban_taxonomy import BanCategory
from singulr.models import Ban, ChatRole, MessageLog, Profile, StylometryProfile
from singulr.services import telegram_actions
from singulr.services.bans import record_ban
from singulr.services.chain_reconcile import reconcile_chain_writes
from singulr.services.identity import find_linked_members
from singulr.services.reinstatement import local_unban
from singulr.services.watcher import _already_alerted, mark_watcher_alerted
from tests.test_ban_scoping import (
    BANNED,
    BOT_ID,
    CHANNEL_A,
    CHANNEL_B,
    FP,
    IP,
    OPS_CHAT,
    OTHER,
    OTHER_FP,
    OTHER_IP,
    OTHER_TOKEN,
    TOKEN,
    _add,
    _bans,
    _chain,
    _check,
    _member_update,
    _profile,
    _SessionContext,
)
from tests.verify_helpers import drain_alerts

ADMIN_A = 111
ADMIN_B = 222
ADMINS = {"administrator", "creator"}


@pytest.fixture
def db(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch):
    for name, value in (
        ("CHANNEL_ID", str(CHANNEL_A)),
        ("ADMIN_OPS_CHAT_ID", str(OPS_CHAT)),
        ("LOG_CHANNEL_ID", "0"),
        ("TRUSTED_CHANNEL_IDS", ""),
    ):
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    for module in ("singulr.db", "singulr.bot.handlers", "singulr.bot.chat_setup"):
        monkeypatch.setattr(f"{module}.SessionLocal", lambda: _SessionContext(db_session))
    yield db_session
    get_settings.cache_clear()


def _channel(chat_id: int, installer: int, title: str = "Harbor") -> ChatRole:
    return ChatRole(
        chat_id=chat_id, role="channel", title=title, chat_type="supergroup", assigned_by=installer
    )


def _app(statuses: dict | None = None) -> MagicMock:
    """Bot whose get_chat_member answers from ``statuses`` by (chat, user)."""
    known = statuses if statuses is not None else {}
    app = MagicMock()
    app.bot.id = BOT_ID
    app.bot_data = {}
    for name in (
        "send_message",
        "ban_chat_member",
        "decline_chat_join_request",
        "approve_chat_join_request",
        "restrict_chat_member",
        "get_chat",
        "get_user_profile_photos",
    ):
        setattr(app.bot, name, AsyncMock())

    async def member(*args, **kwargs):
        chat = args[0] if args else kwargs["chat_id"]
        user = args[1] if len(args) > 1 else kwargs["user_id"]
        status = known.get((chat, user), "administrator" if user == BOT_ID else "left")
        return SimpleNamespace(status=status, is_member=False, user=MagicMock(username=None))

    async def approve(**kwargs):
        known[(kwargs["chat_id"], kwargs["user_id"])] = "member"

    app.bot.approve_chat_join_request.side_effect = approve
    app.bot.get_chat_member = AsyncMock(side_effect=member)
    app.bot.get_chat = AsyncMock(
        return_value=SimpleNamespace(title="Harbor", type="supergroup", username=None)
    )
    app.bot.get_chat_administrators = AsyncMock(return_value=[])
    return app


def _sent(app: MagicMock) -> list[tuple[int, str]]:
    return [(c.kwargs["chat_id"], c.kwargs["text"]) for c in app.bot.send_message.await_args_list]


def _query(data: str, user_id: int, app: MagicMock) -> tuple[MagicMock, MagicMock]:
    update = MagicMock()
    query = update.callback_query
    query.data = data
    query.answer = AsyncMock()
    query.from_user.id = user_id
    query.message.reply_text = AsyncMock()
    query.get_bot.return_value = app.bot
    context = MagicMock()
    context.application = app
    context.bot = app.bot
    context.user_data = {}
    return update, context


def _replies(update: MagicMock) -> list[str]:
    return [c.args[0] for c in update.callback_query.message.reply_text.await_args_list]


def _markup_data(call) -> list[str]:
    return [b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row]


# --- 1: forged buttons ---------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        f"chatattach_ops_{CHANNEL_B}_{CHANNEL_A}",
        f"chatsetup_ops_{CHANNEL_B}",
        f"chatsetup_log_{CHANNEL_B}",
        f"chatsetup_skip_{CHANNEL_B}",
    ],
)
async def test_other_admin_cannot_change_a_protected_chat(db: AsyncSession, data: str) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _channel(CHANNEL_B, ADMIN_B))
    app = _app({(CHANNEL_A, ADMIN_A): "administrator"})
    update, context = _query(data, ADMIN_A, app)
    handler = (
        chat_setup.on_chat_attach_callback
        if data.startswith("chatattach_")
        else chat_setup.on_chat_setup_callback
    )

    await handler(update, context)

    row = await db.get(ChatRole, CHANNEL_B)
    assert row is not None
    assert (row.role, row.attached_channel_id) == ("channel", None)


@pytest.mark.parametrize("prefix", ["chatsetup_ops", "chatsetup_skip"])
async def test_own_protected_chat_is_not_changed_by_a_role_button(
    db: AsyncSession, prefix: str
) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _channel(CHANNEL_B, ADMIN_A))
    app = _app(
        {(CHANNEL_A, ADMIN_A): "administrator", (CHANNEL_B, ADMIN_A): "administrator"}
    )
    for data, handler in (
        (f"{prefix}_{CHANNEL_B}", chat_setup.on_chat_setup_callback),
        (f"chatattach_log_{CHANNEL_B}_{CHANNEL_A}", chat_setup.on_chat_attach_callback),
    ):
        await handler(*_query(data, ADMIN_A, app))
    row = await db.get(ChatRole, CHANNEL_B)
    assert row is not None and row.role == "channel"


@pytest.mark.parametrize(
    ("data", "admin_of"),
    [
        # Admin of the attached chat only.
        (f"chatattach_ops_-100900_{CHANNEL_A}", -100900),
        # Admin of the channel only.
        (f"chatattach_ops_-100900_{CHANNEL_A}", CHANNEL_A),
    ],
)
async def test_attach_needs_rights_on_both_chats(
    db: AsyncSession, data: str, admin_of: int
) -> None:
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        ChatRole(chat_id=-100900, role="pending", assigned_by=ADMIN_A),
    )
    update, context = _query(data, ADMIN_A, _app({(admin_of, ADMIN_A): "administrator"}))
    await chat_setup.on_chat_attach_callback(update, context)
    assert (await db.get(ChatRole, -100900)).role == "pending"


async def test_former_admin_cannot_attach_to_the_channel_they_installed(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), ChatRole(chat_id=-100900, role="pending"))
    update, context = _query(
        "chatsetup_ops_-100900", ADMIN_A, _app({(-100900, ADMIN_A): "creator"})
    )
    await chat_setup.on_chat_setup_callback(update, context)
    assert (await db.get(ChatRole, -100900)).role == "pending"


# --- 2: every banned account keeps its own evidence ----------------------------

IP1 = "0x" + "1" * 64
IP2 = "0x" + "2" * 64


async def _two_identical_phones(session: AsyncSession) -> None:
    await _add(
        session,
        _profile(1, ip_hash=IP1, device_token_hash="0x" + "a" * 64),
        _profile(2, ip_hash=IP2, device_token_hash="0x" + "b" * 64),
    )
    for user_id in (1, 2):
        await record_ban(
            session,
            telegram_user_id=user_id,
            channel_id=CHANNEL_A,
            category=BanCategory.SPAM,
        )


async def test_second_banned_phone_is_denied_from_its_own_network(db: AsyncSession) -> None:
    await _two_identical_phones(db)
    for ip in (IP1, IP2):
        result = await _check(
            db, CHANNEL_A, telegram_user_id=99, fingerprint_hash=FP, ip_hash=ip,
            device_token_hash=None,
        )
        assert result.decision.value == "block"
    assert {ban.fingerprint_hash for ban in await _bans(db)} == {FP}


async def test_unbanning_the_first_phone_leaves_the_second(db: AsyncSession) -> None:
    await _two_identical_phones(db)
    [first] = await _bans(db, Ban.telegram_user_id == 1)
    await local_unban(db, _chain(), ban_id=first.id)
    result = await _check(
        db, CHANNEL_A, telegram_user_id=99, fingerprint_hash=FP, ip_hash=IP2,
        device_token_hash=None,
    )
    assert result.decision.value == "block"


async def test_one_chain_write_per_fingerprint_and_community(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = AsyncMock(return_value=("0xaa", 0))
    monkeypatch.setattr("singulr.services.bans._chain.record_ban", write)
    monkeypatch.setattr(
        "singulr.services.bans.should_contribute_to_network", lambda *_: True
    )
    await _two_identical_phones(db)
    assert write.await_count == 1

    chain = _chain()
    chain.writes_available = True
    chain.record_ban = AsyncMock(return_value=("0xbb", 1))
    assert await reconcile_chain_writes(db, chain) == 0

    # The chain entry stays while another account's ban still stands.
    [first] = await _bans(db, Ban.telegram_user_id == 1)
    await local_unban(db, chain, ban_id=first.id)
    chain.overturn_ban.assert_not_awaited()
    [second] = await _bans(db, Ban.telegram_user_id == 2)
    assert second.chain_tx == "0xaa"
    await local_unban(db, chain, ban_id=second.id)
    chain.overturn_ban.assert_awaited_once_with(FP, 0, CHANNEL_A)


@pytest.mark.parametrize(
    "old_index",
    [
        "CREATE UNIQUE INDEX ix_bans_fingerprint_hash ON bans(fingerprint_hash)",
        "CREATE UNIQUE INDEX uq_bans_fingerprint_channel ON bans(fingerprint_hash, channel_id)",
    ],
)
async def test_unique_index_includes_the_account_after_migration(old_index: str) -> None:
    from singulr.db import _apply_schema_patches

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP INDEX IF EXISTS uq_bans_fingerprint_channel_user"))
            await conn.execute(text("DROP INDEX ix_bans_fingerprint_hash"))
            await conn.execute(text(old_index))
            await _apply_schema_patches(conn)
            await _apply_schema_patches(conn)
            rows = (await conn.execute(text("PRAGMA index_list(bans)"))).fetchall()
        unique = {row[1] for row in rows if row[2]}
        assert unique == {"uq_bans_fingerprint_channel_user"}
        async with AsyncSession(engine) as session:
            await _add(
                session,
                Ban(telegram_user_id=1, channel_id=CHANNEL_A, fingerprint_hash=FP),
                Ban(telegram_user_id=2, channel_id=CHANNEL_A, fingerprint_hash=FP),
            )
    finally:
        await engine.dispose()


# --- 3: an unban does not create members ---------------------------------------


async def test_unban_leaves_the_person_out_until_the_next_verification(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED, status="held"))
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    await local_unban(db, _chain(), telegram_user_id=BANNED)
    assert (await db.scalar(select(Profile.status))) == "left"


async def test_profile_stays_banned_while_another_ban_is_active(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED), _profile(BANNED, channel_id=CHANNEL_B))
    for channel_id in (CHANNEL_A, CHANNEL_B):
        await record_ban(db, telegram_user_id=BANNED, channel_id=channel_id)
    [ban_a] = await _bans(db, Ban.channel_id == CHANNEL_A)
    await local_unban(db, _chain(), ban_id=ban_a.id)
    rows = await db.execute(select(Profile.channel_id, Profile.status))
    assert dict(rows.all()) == {CHANNEL_A: "left", CHANNEL_B: "banned"}


async def test_verifying_after_an_unban_makes_a_member(db: AsyncSession) -> None:
    from singulr.api.verify import _store_profile

    await _add(db, _profile(BANNED, status="banned"))
    await _store_profile(
        db,
        SimpleNamespace(
            telegram_user_id=BANNED,
            channel_id=CHANNEL_A,
            join_username=None,
            join_display_name=None,
        ),
        status="approved",
        device_type="desktop",
        fingerprint_hash=FP,
        device_token_hash=TOKEN,
        keystroke_profile={},
        ip_hash=IP,
        fingerprint_confidence=None,
    )
    assert (await db.scalar(select(Profile.status))) == "approved"


# --- 4: a temporary ban is not a ban record ------------------------------------


def _temporary(old: type, new: type):
    update = _member_update(old, new)
    state = update.chat_member.new_chat_member
    banned = ChatMemberBanned(user=state.user, until_date=datetime.now(UTC) + timedelta(days=1))
    change = update.chat_member
    return SimpleNamespace(
        chat_member=SimpleNamespace(
            chat=change.chat,
            from_user=change.from_user,
            old_chat_member=change.old_chat_member,
            new_chat_member=banned,
        )
    )


def _context(app: MagicMock) -> MagicMock:
    context = MagicMock()
    context.application = app
    context.bot = app.bot
    context.bot.id = BOT_ID
    return context


async def test_temporary_ban_is_not_recorded(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED, status="held"))
    await handlers.on_chat_member(_temporary(ChatMemberMember, ChatMemberBanned), _context(_app()))
    assert await _bans(db) == []


async def test_telegram_ban_is_never_shared_or_mirrored(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = AsyncMock(return_value=("0xaa", 0))
    monkeypatch.setattr("singulr.services.bans._chain.record_ban", write)
    monkeypatch.setattr(
        "singulr.services.bans.should_contribute_to_network", lambda *_: True
    )
    await _add(db, _profile(BANNED))
    await handlers.on_chat_member(
        _member_update(ChatMemberMember, ChatMemberBanned), _context(_app())
    )
    [ban] = await _bans(db)
    assert ban.shared is False
    write.assert_not_awaited()
    chain = _chain()
    chain.writes_available = True
    chain.record_ban = AsyncMock(return_value=("0xbb", 1))
    assert await reconcile_chain_writes(db, chain) == 0
    result = await _check(db, CHANNEL_B, telegram_user_id=BANNED)
    assert result.decision.value == "approve"


async def test_held_user_kicked_for_a_while_is_no_longer_held(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED, status="held"))
    await handlers.on_chat_member(_temporary(ChatMemberMember, ChatMemberBanned), _context(_app()))
    await handlers.on_chat_member(
        _member_update(ChatMemberBanned, ChatMemberLeft), _context(_app())
    )
    assert (await db.scalar(select(Profile.status))) == "left"


# --- 5: no alert goes to another community -------------------------------------


async def test_removed_community_alerts_go_nowhere(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B))
    await chat_setup.purge_install_on_bot_departure(CHANNEL_B)
    app = _app()
    got = await telegram_actions.log_to_ops_channel(
        app, "ADMIT_FAILED", channel_id=CHANNEL_B, user_id=7, body="User 7"
    )
    await drain_alerts()
    assert got.result() is None
    assert _sent(app) == []


async def test_global_chat_attached_to_another_community_is_not_used(db: AsyncSession) -> None:
    await _add(
        db,
        ChatRole(chat_id=OPS_CHAT, role="ops", attached_channel_id=CHANNEL_B, assigned_by=ADMIN_B),
    )
    assert await telegram_actions.resolve_admin_ops_chat_id(CHANNEL_A) is None


@pytest.mark.parametrize("decision", ["approve", "flag", "pending", "block"])
async def test_verification_for_a_chat_without_the_bot_ends_quietly(
    db: AsyncSession, decision: str
) -> None:
    app = _app()
    app.bot.get_chat_member = AsyncMock(side_effect=Forbidden("bot was kicked"))
    result = await handlers.apply_verification_decision(
        app, decision=decision, telegram_user_id=OTHER, channel_id=CHANNEL_B
    )
    assert result == "unavailable"
    assert [chat for chat, _ in _sent(app)] == [OTHER]
    assert "could not be completed" in _sent(app)[0][1]
    app.bot.ban_chat_member.assert_not_awaited()


# --- 6: private fallback alerts ------------------------------------------------


async def test_informational_private_alerts_are_limited(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B))
    app = _app({(CHANNEL_B, ADMIN_B): "administrator"})
    for number in range(60):
        await telegram_actions.log_to_ops_channel(
            app, "ELEVATED_RISK", channel_id=CHANNEL_B, body=str(number)
        )
    await drain_alerts()
    assert len(_sent(app)) == 3

    for _ in range(5):
        await telegram_actions.log_to_ops_channel(
            app, "PENDING_REVIEW", channel_id=CHANNEL_B, user_id=7, reason="hold"
        )
    await drain_alerts()
    assert len(_sent(app)) == 8

    app.job_queue.run_once.assert_called_once()
    await app.job_queue.run_once.call_args.args[0](MagicMock())
    await drain_alerts()
    chat, summary = _sent(app)[-1]
    assert chat == ADMIN_B
    assert "57 more" in summary and "pick Alerts group" in summary


async def _refuse(app: MagicMock, user_id: int = 7, reason: str = "Known banned device") -> None:
    await handlers.apply_verification_decision(
        app, decision="block", telegram_user_id=user_id, channel_id=CHANNEL_B, reason=reason
    )


def _records(app: MagicMock, chat: int) -> list[str]:
    """The refusal cards sent to one chat."""
    return [t for c, t in _sent(app) if c == chat and ("BLOCKED" in t or "BAN EVASION" in t)]


@pytest.mark.parametrize("reason", ["Known banned device", "Ban evasion: known device"])
async def test_an_automatic_refusal_reaches_the_installer_without_an_alerts_chat(
    db: AsyncSession, reason: str
) -> None:
    await _add(
        db,
        _channel(CHANNEL_B, ADMIN_B),
        ChatRole(chat_id=-100901, role="log", attached_channel_id=CHANNEL_B),
    )
    app = _app({(CHANNEL_B, ADMIN_B): "administrator"})
    await _refuse(app, reason=reason)
    await drain_alerts()

    [card] = _records(app, ADMIN_B)
    assert "there is no alerts chat" in card
    [line] = [t for c, t in _sent(app) if c == -100901]
    assert "Refused" in line


async def test_an_automatic_refusal_reaches_the_installer_when_the_alerts_chat_fails(
    db: AsyncSession,
) -> None:
    await _add(
        db,
        _channel(CHANNEL_B, ADMIN_B),
        ChatRole(chat_id=-100900, role="ops", attached_channel_id=CHANNEL_B),
    )
    app = _app({(CHANNEL_B, ADMIN_B): "administrator"})

    async def send(**kwargs):
        if kwargs["chat_id"] == -100900:
            raise Forbidden("bot was kicked")

    app.bot.send_message.side_effect = send
    await _refuse(app)
    await drain_alerts()

    [card] = _records(app, ADMIN_B)
    assert "could not post in your alerts chat" in card


async def test_a_refusal_stays_in_a_working_alerts_chat(db: AsyncSession) -> None:
    await _add(
        db,
        _channel(CHANNEL_B, ADMIN_B),
        ChatRole(chat_id=-100900, role="ops", attached_channel_id=CHANNEL_B),
    )
    app = _app({(CHANNEL_B, ADMIN_B): "administrator"})
    await _refuse(app)
    await drain_alerts()

    assert len(_records(app, -100900)) == 1
    assert not [t for c, t in _sent(app) if c == ADMIN_B]


async def test_a_raid_of_refusals_does_not_flood_the_installer(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B))
    app = _app({(CHANNEL_B, ADMIN_B): "administrator"})
    for user_id in range(1000, 1020):
        await _refuse(app, user_id)
    await drain_alerts()
    assert len(_records(app, ADMIN_B)) == 3

    await app.job_queue.run_once.call_args.args[0](MagicMock())
    await drain_alerts()
    chat, summary = _sent(app)[-1]
    assert chat == ADMIN_B and "17 more" in summary


async def test_an_admission_is_not_sent_in_private(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B))
    app = _app({(CHANNEL_B, ADMIN_B): "administrator"})
    await handlers.apply_verification_decision(
        app, decision="approve", telegram_user_id=7, channel_id=CHANNEL_B
    )
    await drain_alerts()

    assert not [t for c, t in _sent(app) if c == ADMIN_B]


@pytest.mark.parametrize("unreachable", [(), (301,)])
async def test_former_installer_is_replaced_by_a_current_admin(
    db: AsyncSession, unreachable: tuple
) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B))
    app = _app({(CHANNEL_B, ADMIN_B): "left"})
    app.bot.get_chat_administrators.return_value = [
        SimpleNamespace(user=SimpleNamespace(id=user_id, is_bot=user_id == BOT_ID))
        for user_id in (BOT_ID, 301, 302, 303)
    ]

    async def send(**kwargs):
        if kwargs["chat_id"] in unreachable:
            raise Forbidden("bot can't initiate conversation")

    app.bot.send_message.side_effect = send
    got = await telegram_actions.log_to_ops_channel(
        app, "PENDING_REVIEW", channel_id=CHANNEL_B, user_id=7, reason="hold"
    )
    await drain_alerts()
    assert got.result() == (302 if unreachable else 301)
    assert ADMIN_B not in [chat for chat, _ in _sent(app)]


async def test_at_most_five_admins_are_tried_then_the_log_chat(db: AsyncSession) -> None:
    await _add(
        db,
        _channel(CHANNEL_B, ADMIN_B),
        ChatRole(chat_id=-100901, role="log", attached_channel_id=CHANNEL_B),
    )
    app = _app({(CHANNEL_B, ADMIN_B): "member"})
    app.bot.get_chat_administrators.return_value = [
        SimpleNamespace(user=SimpleNamespace(id=user_id, is_bot=False))
        for user_id in range(400, 409)
    ]

    async def send(**kwargs):
        if kwargs["chat_id"] > 0:
            raise Forbidden("bot can't initiate conversation")

    app.bot.send_message.side_effect = send
    got = await telegram_actions.log_to_ops_channel(
        app, "PENDING_REVIEW", channel_id=CHANNEL_B, user_id=7, reason="hold"
    )
    await drain_alerts()
    assert got.result() == -100901
    assert [chat for chat, _ in _sent(app)] == [400, 401, 402, 403, 404, -100901]


def _join_request(user_id: int = OTHER, *, age: timedelta = timedelta(), chat: int = CHANNEL_A):
    update = MagicMock()
    request = update.chat_join_request
    request.chat.id = chat
    request.chat.type = "supergroup"
    request.date = datetime.now(UTC) - age
    request.from_user.id = user_id
    request.from_user.first_name = f"Name{user_id}"
    request.from_user.last_name = None
    request.from_user.username = None
    request.from_user.language_code = "en"
    return update


async def test_rate_limit_dm_failure_alerts_the_admins(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from singulr.services.tokens import TokenRateLimitError

    monkeypatch.setattr(
        "singulr.bot.handlers.create_token",
        AsyncMock(side_effect=TokenRateLimitError("limit")),
    )
    app = _app()

    async def send(**kwargs):
        if kwargs["chat_id"] == OTHER:
            raise Forbidden("bot can't initiate conversation")

    app.bot.send_message.side_effect = send
    await handlers.on_join_request(_join_request(), _context(app))
    await drain_alerts()
    [alert] = [body for chat, body in _sent(app) if chat == OPS_CHAT]
    assert str(OTHER) in alert and "too many" in alert


# --- 7: join requests that queued while the app was down -----------------------


async def test_old_join_requests_make_one_alert_and_no_dm(db: AsyncSession) -> None:
    app = _app()
    for user_id in (6001, 6002, 6003):
        await handlers.on_join_request(
            _join_request(user_id, age=timedelta(minutes=6)), _context(app)
        )
    await drain_alerts()
    assert _sent(app) == []
    app.bot.restrict_chat_member.assert_not_awaited()

    await app.job_queue.run_once.call_args.args[0](MagicMock())
    await drain_alerts()
    [(chat, body)] = _sent(app)
    assert chat == OPS_CHAT
    for user_id in (6001, 6002, 6003):
        assert f"Name{user_id}" in body and f"user ID {user_id}" in body
    assert "join requests" in body and "Decline" in body


# --- 8: a banned account that asks again ---------------------------------------


@pytest.mark.parametrize("age", [timedelta(), timedelta(minutes=10)])
async def test_banned_account_is_declined_at_once(db: AsyncSession, age: timedelta) -> None:
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    app = _app()
    await handlers.on_join_request(_join_request(BANNED, age=age), _context(app))
    app.bot.decline_chat_join_request.assert_awaited_once_with(
        chat_id=CHANNEL_A, user_id=BANNED
    )
    # Only the banned person is told; no admin is alerted.
    assert _sent(app) == [(BANNED, BANNED_DM)]
    app.job_queue.run_once.assert_not_called()


async def test_ban_of_another_community_does_not_decline(db: AsyncSession) -> None:
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_B)
    app = _app()
    await handlers.on_join_request(_join_request(BANNED), _context(app))
    app.bot.decline_chat_join_request.assert_not_awaited()


# --- 9: buttons are idempotent and survive a restart ---------------------------


def _admin_app(user_status: str = "left") -> MagicMock:
    statuses = {(CHANNEL_A, ADMIN_A): "administrator", (CHANNEL_A, BANNED): user_status}
    app = _app(statuses)

    async def ban(**kwargs):
        statuses[(CHANNEL_A, kwargs["user_id"])] = "kicked"

    app.bot.ban_chat_member.side_effect = ban
    return app


async def test_second_deny_does_nothing(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED, status="held"), _profile(OTHER))
    app = _admin_app()
    first = _query(f"deny_{CHANNEL_A}_{BANNED}", ADMIN_A, app)
    await handlers.on_callback(*first)
    await drain_alerts()
    sent = len(_sent(app))
    second = _query(f"deny_{CHANNEL_A}_{BANNED}", ADMIN_A, app)
    await handlers.on_callback(*second)
    await drain_alerts()
    assert len(_sent(app)) == sent
    app.bot.ban_chat_member.assert_awaited_once()
    assert _replies(second[0]) == [f"Already done: user {BANNED} is already banned."]


@pytest.mark.parametrize("prefix", ["approve", "permit"])
async def test_approve_on_a_banned_account_is_refused(db: AsyncSession, prefix: str) -> None:
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    app = _admin_app("kicked")
    update, context = _query(f"{prefix}_{CHANNEL_A}_{BANNED}", ADMIN_A, app)
    await handlers.on_callback(update, context)
    assert _sent(app) == []
    app.bot.approve_chat_join_request.assert_not_awaited()
    [reply] = _replies(update)
    assert "Unban them first" in reply


@pytest.mark.parametrize("prefix", ["approve", "permit"])
async def test_approve_for_a_member_is_already_done(db: AsyncSession, prefix: str) -> None:
    await _add(db, _profile(BANNED, status="held"))
    app = _admin_app("member")
    update, context = _query(f"{prefix}_{CHANNEL_A}_{BANNED}", ADMIN_A, app)
    await handlers.on_callback(update, context)
    assert _sent(app) == []
    assert _replies(update) == [f"Already done: user {BANNED} is already in the chat."]
    assert (await db.scalar(select(Profile.status))) == "approved"


@pytest.mark.parametrize("data", [f"ban_{CHANNEL_A}_{BANNED}", "severity"])
async def test_ban_of_a_banned_account_is_already_done(db: AsyncSession, data: str) -> None:
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    app = _admin_app("kicked")
    if data == "severity":
        data = f"ban_sev_high_4_{CHANNEL_A}_{BANNED}"
    update, context = _query(data, ADMIN_A, app)
    await handlers.on_callback(update, context)
    assert _replies(update) == [f"Already done: user {BANNED} is already banned."]
    app.bot.ban_chat_member.assert_not_awaited()


async def test_ban_flow_needs_no_memory_between_steps(db: AsyncSession) -> None:
    """Each step is pressed with empty user_data, as after a restart or by another admin."""
    await _add(db, _profile(BANNED, channel_id=CHANNEL_B))
    data = f"ban_{CHANNEL_B}_{BANNED}"
    statuses = {(CHANNEL_B, ADMIN_A): "administrator"}
    app = _app(statuses)
    for pick in ("ban_cat_scam_fraud_", "ban_sev_high_"):
        update, context = _query(data, ADMIN_A, app)
        await handlers.on_callback(update, context)
        markup = update.callback_query.message.reply_text.await_args.kwargs["reply_markup"]
        buttons = [b.callback_data for row in markup.inline_keyboard for b in row]
        data = next(b for b in buttons if b.startswith(pick))
    await handlers.on_callback(*_query(data, ADMIN_A, app))
    [ban] = await _bans(db)
    assert (ban.telegram_user_id, ban.channel_id, ban.category, ban.severity) == (
        BANNED,
        CHANNEL_B,
        "scam_fraud",
        "high",
    )


async def test_forged_ban_step_for_another_community_is_refused(db: AsyncSession) -> None:
    app = _admin_app()
    for data in (
        f"ban_cat_spam_{CHANNEL_B}_{BANNED}",
        f"ban_sev_high_0_{CHANNEL_B}_{BANNED}",
        f"ban_cancel_{CHANNEL_B}",
    ):
        update, context = _query(data, ADMIN_A, app)
        await handlers.on_callback(update, context)
        assert _replies(update) == ["Only administrators can use this action."]
    assert await _bans(db) == []


def test_ban_callback_data_fits_in_64_bytes() -> None:
    from singulr.bot.ban_flow import category_keyboard, severity_keyboard

    chat, user = -1009999999999999, 9999999999999999
    keyboards = [category_keyboard(chat, user)]
    keyboards += [severity_keyboard(category, chat, user) for category in BanCategory]
    for keyboard in keyboards:
        for row in keyboard.inline_keyboard:
            for button in row:
                assert len(button.callback_data.encode()) <= 64


# --- 10: small ones ------------------------------------------------------------


async def test_watcher_marker_is_per_community(db: AsyncSession) -> None:
    await mark_watcher_alerted(db, OTHER, BANNED, CHANNEL_A)
    assert await _already_alerted(db, OTHER, BANNED, CHANNEL_A)
    assert not await _already_alerted(db, OTHER, BANNED, CHANNEL_B)


async def test_profiles_without_a_chat_are_listed_for_the_primary_only(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED), _profile(OTHER, channel_id=None))
    assert await find_linked_members(db, BANNED, CHANNEL_B) == []
    assert [row[0] for row in await find_linked_members(db, BANNED, CHANNEL_A)] == [OTHER]


async def test_watcher_note_has_ban_and_details_and_plain_words(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B))
    match = {
        "user_id": OTHER,
        "channel_id": CHANNEL_B,
        "ban_fingerprint": FP,
        "score": 0.99,
        "reason": "stylometry_match",
        "alert_key": BANNED,
    }
    monkeypatch.setattr(
        "singulr.bot.handlers.find_watcher_matches", AsyncMock(return_value=[match])
    )
    app = _app({(CHANNEL_B, ADMIN_B): "administrator"})
    await handlers.run_watcher_job(_context(app))
    await drain_alerts()
    [call] = app.bot.send_message.await_args_list
    assert call.kwargs["chat_id"] == ADMIN_B
    assert _markup_data(call) == [f"ban_{CHANNEL_B}_{OTHER}", f"details_{CHANNEL_B}_{OTHER}"]
    assert "stylometry_match" not in call.kwargs["text"]
    assert "writing" in call.kwargs["text"]
    assert await db.scalar(select(MessageLog.channel_id)) == CHANNEL_B
    await drain_alerts()
    assert await db.scalar(select(StylometryProfile)) is None
    await drain_alerts()


@pytest.mark.parametrize(("ban_channel", "shown"), [(CHANNEL_A, True), (CHANNEL_B, False)])
async def test_matched_ban_id_is_shown_for_own_bans_only(
    db: AsyncSession, ban_channel: int, shown: bool
) -> None:
    await _add(db, Ban(id=41, channel_id=ban_channel, fingerprint_hash=OTHER_FP, ip_hash=OTHER_IP,
                       device_token_hash=OTHER_TOKEN))
    app = _app()
    await handlers.apply_verification_decision(
        app,
        decision="pending",
        telegram_user_id=OTHER,
        channel_id=CHANNEL_A,
        matched_ban_id=41,
    )
    await drain_alerts()
    card = next(body for chat, body in _sent(app) if chat == OPS_CHAT)
    assert ("Matched ban ID: 41" in card) is shown
