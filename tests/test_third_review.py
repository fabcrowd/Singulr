"""Findings of the third cold review: lost alerts, strangers, floods and dead ends."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import ChatMemberBanned, ChatMemberLeft, ChatMemberMember
from telegram.error import Forbidden
from telegram.ext import Application

from singulr.bot import handlers
from singulr.config import VERIFICATION_SENTENCE, get_settings
from singulr.models import (
    Ban,
    ChannelSecuritySettings,
    ChatRole,
    IPSession,
    MessageLog,
    Profile,
    VerificationToken,
)
from singulr.services import telegram_actions
from singulr.services.bans import record_ban
from singulr.services.matching import check_known_bad
from singulr.services.network_reputation import compute_network_score
from singulr.services.reinstatement import local_unban
from tests import test_review_findings
from tests.test_ban_scoping import (
    BANNED,
    CHANNEL_A,
    CHANNEL_B,
    FP,
    IP,
    OTHER,
    OTHER_FP,
    OTHER_IP,
    OTHER_TOKEN,
    TOKEN,
    _add,
    _bans,
    _chain,
    _member_update,
    _policy,
    _profile,
)
from tests.test_review_findings import (
    ADMIN_A,
    ADMIN_B,
    _admin_app,
    _app,
    _channel,
    _context,
    _join_request,
    _query,
    _replies,
    _sent,
)
from tests.verify_helpers import delivered_alerts, drain_alerts, challenge_proof_for

LOG_B = -100901
OPS_B = -100902
NO_RECORD = "I have no record of that person in this chat."
STRANGER = 555

db = test_review_findings.db


def _log_chat() -> ChatRole:
    return ChatRole(chat_id=LOG_B, role="log", attached_channel_id=CHANNEL_B)


def _ops_chat() -> ChatRole:
    return ChatRole(chat_id=OPS_B, role="ops", attached_channel_id=CHANNEL_B)


def _admin_of_b() -> MagicMock:
    return _app({(CHANNEL_B, ADMIN_B): "administrator"})


async def _press(data: str, user_id: int, app: MagicMock) -> MagicMock:
    update, context = _query(data, user_id, app)
    await handlers.on_callback(update, context)
    return update


# --- 1: a waiting joiner is never dropped --------------------------------------


@pytest.mark.parametrize("log_chat", [False, True])
async def test_every_waiting_joiner_reaches_an_admin(db: AsyncSession, log_chat: bool) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B), *([_log_chat()] if log_chat else []))
    app = _admin_of_b()
    for number in range(10):
        await telegram_actions.log_to_ops_channel(
            app, "VERIFY_DM_FAILED", channel_id=CHANNEL_B, body=f"joiner{number}"
        )
    await drain_alerts()
    sent = _sent(app)
    assert [chat for chat, _ in sent] == [ADMIN_B] * 10
    assert all(f"joiner{number}" in sent[number][1] for number in range(10))


async def test_informational_alert_over_the_limit_goes_to_the_log_chat(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B), _log_chat())
    app = _admin_of_b()
    got = [
        await telegram_actions.log_to_ops_channel(
            app, "ELEVATED_RISK", channel_id=CHANNEL_B, user_id=number + 1
        )
        for number in range(5)
    ]
    await drain_alerts()
    assert [sent.result() for sent in got] == [ADMIN_B] * 3 + [LOG_B] * 2
    assert telegram_actions._not_shown == {}
    app.job_queue.run_once.assert_not_called()


# --- 2: a blocked installer is not a dead end ----------------------------------


def _other_admins(app: MagicMock, *ids: int) -> None:
    app.bot.get_chat_administrators.return_value = [
        SimpleNamespace(user=SimpleNamespace(id=user_id, is_bot=False)) for user_id in ids
    ]


def _refuse(app: MagicMock, *chats: int) -> None:
    async def send(**kwargs):
        if kwargs["chat_id"] in chats:
            raise Forbidden("blocked")

    app.bot.send_message.side_effect = send


async def test_blocked_installer_is_followed_by_the_other_admins(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B))
    app = _admin_of_b()
    _other_admins(app, ADMIN_B, 301)
    _refuse(app, ADMIN_B)
    got = await telegram_actions.log_to_ops_channel(
        app, "PENDING_REVIEW", channel_id=CHANNEL_B, user_id=7
    )
    await drain_alerts()
    assert got.result() == 301
    assert [chat for chat, _ in _sent(app)] == [ADMIN_B, 301]


async def test_five_tries_in_all_with_the_installer_then_the_log_chat(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B), _log_chat())
    app = _admin_of_b()
    _other_admins(app, *range(400, 409))
    _refuse(app, ADMIN_B, *range(400, 409))
    got = await telegram_actions.log_to_ops_channel(
        app, "PENDING_REVIEW", channel_id=CHANNEL_B, user_id=7
    )
    await drain_alerts()
    assert got.result() == LOG_B
    assert [chat for chat, _ in _sent(app)] == [ADMIN_B, 400, 401, 402, 403, LOG_B]


# --- 3: an admin acts only on people who came to their chat --------------------


def _actions(user_id: int) -> list[str]:
    return [
        f"approve_{CHANNEL_A}_{user_id}",
        f"permit_{CHANNEL_A}_{user_id}",
        f"deny_{CHANNEL_A}_{user_id}",
        f"ban_{CHANNEL_A}_{user_id}",
        f"ban_cat_spam_{CHANNEL_A}_{user_id}",
        f"ban_sev_high_0_{CHANNEL_A}_{user_id}",
        f"details_{CHANNEL_A}_{user_id}",
    ]


@pytest.mark.parametrize("data", _actions(STRANGER))
async def test_admin_cannot_act_on_a_stranger(db: AsyncSession, data: str) -> None:
    await _add(db, _profile(STRANGER, channel_id=CHANNEL_B))
    await record_ban(db, telegram_user_id=STRANGER, channel_id=CHANNEL_B)
    before = [(ban.id, ban.channel_id, ban.status) for ban in await _bans(db)]
    app = _admin_app()
    update = await _press(data, ADMIN_A, app)
    # This chat is not stored, so it may be an upgraded group's old id.
    assert _replies(update) == [f"{NO_RECORD} Send /held to see everyone who is waiting."]
    assert [(ban.id, ban.channel_id, ban.status) for ban in await _bans(db)] == before
    assert _sent(app) == []
    app.bot.ban_chat_member.assert_not_awaited()
    app.bot.approve_chat_join_request.assert_not_awaited()


@pytest.mark.parametrize(
    "record",
    [
        lambda: VerificationToken(
            token="t1", telegram_user_id=BANNED, channel_id=CHANNEL_A, expires_at=None
        ),
        lambda: _profile(BANNED),
        lambda: IPSession(ip_hash=IP, telegram_user_id=BANNED, channel_id=CHANNEL_A, action="opened"),
        lambda: MessageLog(telegram_user_id=BANNED, channel_id=CHANNEL_A, message_features={}),
    ],
    ids=["link", "profile", "request", "message"],
)
async def test_any_record_in_this_chat_is_enough(db: AsyncSession, record) -> None:
    row = record()
    if isinstance(row, VerificationToken):
        row.expires_at = datetime.now(UTC)
    await _add(db, row)
    update = await _press(f"ban_{CHANNEL_A}_{BANNED}", ADMIN_A, _admin_app())
    assert "choose category" in _replies(update)[0]


@pytest.mark.parametrize("step", ["deny", "severity", "telegram"])
async def test_a_ban_uses_this_chats_evidence_only(db: AsyncSession, step: str) -> None:
    await _add(
        db,
        IPSession(
            ip_hash=IP,
            telegram_user_id=BANNED,
            channel_id=CHANNEL_A,
            action="pending",
            fingerprint_hash=FP,
        ),
        _profile(
            BANNED,
            channel_id=CHANNEL_B,
            fingerprint_hash=OTHER_FP,
            ip_hash=OTHER_IP,
            device_token_hash=OTHER_TOKEN,
        ),
    )
    app = _admin_app()
    if step == "deny":
        await _press(f"deny_{CHANNEL_A}_{BANNED}", ADMIN_A, app)
    elif step == "severity":
        await _press(f"ban_sev_high_0_{CHANNEL_A}_{BANNED}", ADMIN_A, app)
    else:
        await handlers.on_chat_member(
            _member_update(ChatMemberMember, ChatMemberBanned), _context(app)
        )
    [ban] = await _bans(db)
    assert (ban.channel_id, ban.fingerprint_hash, ban.ip_hash, ban.device_token_hash) == (
        CHANNEL_A,
        FP,
        IP,
        None,
    )
    assert (await db.scalar(select(Profile.status))) == "approved"


# --- 4: details shows nothing about strangers ----------------------------------


async def test_details_lists_only_what_this_chat_knows(db: AsyncSession) -> None:
    await _add(
        db,
        _profile(BANNED, identity_id="idX"),
        _profile(701, identity_id="idX"),
        _profile(702, identity_id="idX", channel_id=CHANNEL_B, fingerprint_hash=FP),
        Ban(telegram_user_id=702, channel_id=CHANNEL_B, fingerprint_hash=FP, category="spam"),
    )
    update = await _press(f"details_{CHANNEL_A}_{BANNED}", ADMIN_A, _admin_app())
    [card] = _replies(update)
    assert "Linked accounts: 2 (also: 701)" in card
    assert "702" not in card
    assert "Banned in 1 other community: spam" in card


async def test_details_history_uses_this_chats_fingerprint(db: AsyncSession) -> None:
    await _add(
        db,
        IPSession(ip_hash=IP, telegram_user_id=BANNED, channel_id=CHANNEL_A, action="opened"),
        _profile(BANNED, channel_id=CHANNEL_B),
        Ban(telegram_user_id=702, channel_id=CHANNEL_B, fingerprint_hash=FP, category="spam"),
    )
    update = await _press(f"details_{CHANNEL_A}_{BANNED}", ADMIN_A, _admin_app())
    [card] = _replies(update)
    assert "other community" not in card


# --- 5: a ban learned from Telegram can be finished ----------------------------


async def test_admin_finishes_a_ban_learned_from_telegram(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = AsyncMock(return_value=("0xaa", 0))
    monkeypatch.setattr("singulr.services.bans._chain.record_ban", write)
    monkeypatch.setattr("singulr.services.bans.should_contribute_to_network", lambda *_: True)
    await _add(
        db,
        _profile(BANNED),
        ChannelSecuritySettings(channel_id=CHANNEL_A, share_bans_to_network=True),
    )
    await handlers.on_chat_member(
        _member_update(ChatMemberMember, ChatMemberBanned), _context(_app())
    )
    [learned] = await _bans(db)
    learned_id = learned.id
    write.assert_not_awaited()

    app = _admin_app("kicked")
    update = await _press(f"ban_{CHANNEL_A}_{BANNED}", ADMIN_A, app)
    assert "choose category" in _replies(update)[0]
    await _press(f"ban_cat_spam_{CHANNEL_A}_{BANNED}", ADMIN_A, app)
    await _press(f"ban_sev_high_0_{CHANNEL_A}_{BANNED}", ADMIN_A, app)

    [ban] = await _bans(db)
    await db.refresh(ban)
    assert (ban.id, ban.category, ban.severity, ban.shared, ban.chain_tx) == (
        learned_id,
        list(handlers.BanCategory)[0].value,
        "high",
        True,
        "0xaa",
    )
    write.assert_awaited_once()
    update = await _press(f"ban_{CHANNEL_A}_{BANNED}", ADMIN_A, app)
    assert _replies(update) == [f"Already done: user {BANNED} is already banned."]


# --- 6: a ban made again is written again --------------------------------------


async def test_a_reactivated_ban_is_written_to_the_chain_again(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = AsyncMock(return_value=("0xaa", 0))
    monkeypatch.setattr("singulr.services.bans._chain.record_ban", write)
    monkeypatch.setattr("singulr.services.bans.should_contribute_to_network", lambda *_: True)
    await _add(db, _profile(1), _profile(2))
    await record_ban(db, telegram_user_id=1, channel_id=CHANNEL_A)
    chain = _chain()
    chain.overturn_ban = AsyncMock(return_value="0xoverturn")
    [ban] = await _bans(db)
    await local_unban(db, chain, ban_id=ban.id)
    await record_ban(db, telegram_user_id=1, channel_id=CHANNEL_A)
    await record_ban(db, telegram_user_id=2, channel_id=CHANNEL_A)
    assert write.await_count == 2
    assert [(b.telegram_user_id, b.status, b.chain_tx) for b in await _bans(db)] == [
        (1, "active", "0xaa"),
        (2, "active", None),
    ]


# --- 7: a limited watcher note is counted once ---------------------------------


async def test_held_back_watcher_match_is_counted_once(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B))
    match = {
        "user_id": 999,
        "channel_id": CHANNEL_B,
        "ban_fingerprint": FP,
        "score": 0.99,
        "reason": "stylometry_match",
        "alert_key": BANNED,
    }
    monkeypatch.setattr(
        "singulr.bot.handlers.find_watcher_matches", AsyncMock(return_value=[match])
    )
    app = _admin_of_b()
    for number in range(3):
        await telegram_actions.log_to_ops_channel(
            app, "ELEVATED_RISK", channel_id=CHANNEL_B, user_id=number + 1
        )
    for _ in range(12):
        await handlers.run_watcher_job(_context(app))
    await app.job_queue.run_once.call_args.args[0](MagicMock())
    await drain_alerts()
    assert "1 more alerts" in _sent(app)[-1][1]
    for _ in range(3):
        await handlers.run_watcher_job(_context(app))
    await drain_alerts()
    assert telegram_actions._not_shown == {}


# --- 8: floods -----------------------------------------------------------------


def _built_app(monkeypatch: pytest.MonkeyPatch) -> Application:
    monkeypatch.setenv("BOT_TOKEN", "123456:TEST-token")
    get_settings.cache_clear()
    return handlers.build_bot_application()


def _numbered_messages(app: MagicMock) -> None:
    numbers = iter(range(1, 1000))

    async def send(**kwargs):
        return SimpleNamespace(message_id=next(numbers))

    app.bot.send_message.side_effect = send
    app.bot.edit_message_text = AsyncMock()


async def _hold(app: MagicMock, user_id: int) -> None:
    await telegram_actions.log_to_ops_channel(
        app, "PENDING_REVIEW", channel_id=CHANNEL_B, user_id=user_id, reason="hold"
    )


async def test_many_held_joiners_make_ten_cards_and_one_digest(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B), _ops_chat())
    app = _admin_of_b()
    _numbered_messages(app)
    for user_id in range(1, 201):
        await _hold(app, user_id)
        await drain_alerts()
    await drain_alerts()
    sent = _sent(app)
    assert len(sent) == 11
    assert sent[-1] == (
        OPS_B,
        "1 more person is held. They stay out until you decide. Send /held to go through them.\n11: hold",
    )
    edit = app.bot.edit_message_text.await_args.kwargs
    assert (edit["chat_id"], edit["message_id"]) == (OPS_B, 11)
    assert edit["text"] == (
        "190 more people are held. They stay out until you decide. "
        "Send /held to go through them." + "".join(f"\n{i}: hold" for i in range(11, 201))
    )


async def test_digest_edits_are_folded_while_one_is_waiting(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B))
    app = _admin_of_b()
    _numbered_messages(app)
    for user_id in range(1, 12):
        await _hold(app, user_id)
    await drain_alerts()
    release = asyncio.Event()

    async def edit(**kwargs):
        await release.wait()

    app.bot.edit_message_text.side_effect = edit
    tasks = [asyncio.create_task(_hold(app, user_id)) for user_id in range(12, 62)]
    await asyncio.sleep(0.2)
    release.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 5)
    await drain_alerts()
    assert app.bot.edit_message_text.await_count <= 2
    text = app.bot.edit_message_text.await_args.kwargs["text"]
    # The private note stays on the edited message.
    assert text.startswith('For "Harbor".') and "51 more people" in text


def _command(chat_id: int, user_id: int, app: MagicMock, *, private: bool) -> tuple:
    update = MagicMock()
    update.effective_chat.id = chat_id
    update.effective_chat.type = "private" if private else "supergroup"
    update.effective_user.id = user_id
    update.message.reply_text = AsyncMock()
    return update, _context(app)


async def _held_people(db: AsyncSession, count: int) -> None:
    start = datetime.now(UTC) - timedelta(days=1)
    await _add(
        db,
        _channel(CHANNEL_B, ADMIN_B),
        _ops_chat(),
        *[
            _profile(
                user_id,
                channel_id=CHANNEL_B,
                status="held",
                created_at=start + timedelta(minutes=user_id),
            )
            for user_id in range(1, count + 1)
        ],
    )


@pytest.mark.parametrize("private", [False, True])
async def test_held_shows_the_ten_oldest_with_buttons(db: AsyncSession, private: bool) -> None:
    await _held_people(db, 12)
    app = _admin_of_b()
    update, context = _command(ADMIN_B if private else OPS_B, ADMIN_B, app, private=private)
    await handlers.held_command(update, context)
    chat_id = ADMIN_B if private else OPS_B
    assert await delivered_alerts() == [chat_id] * 11
    calls = app.bot.send_message.await_args_list
    assert {call.kwargs["chat_id"] for call in calls} == {chat_id}
    cards = calls[:-1]
    assert len(cards) == 10
    for user_id, call in enumerate(cards, start=1):
        buttons = [
            button.callback_data
            for row in call.kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        assert buttons == [
            f"permit_{CHANNEL_B}_{user_id}",
            f"deny_{CHANNEL_B}_{user_id}",
            f"details_{CHANNEL_B}_{user_id}",
        ]
    assert calls[-1].kwargs["text"] == "2 more people are held. Decide these, then send /held again."


@pytest.mark.parametrize(
    ("chat_id", "user_id", "private", "reply"),
    [
        (OPS_B, 4242, False, "Only administrators can use this action."),
        (4242, 4242, True, "Only administrators can use this action."),
        (-100777, ADMIN_B, False, "Send /held in the alerts chat or in a private chat with me."),
    ],
)
async def test_held_is_for_admins_in_the_right_place(
    db: AsyncSession, chat_id: int, user_id: int, private: bool, reply: str
) -> None:
    await _held_people(db, 1)
    update, context = _command(chat_id, user_id, _admin_of_b(), private=private)
    await handlers.held_command(update, context)
    update.message.reply_text.assert_awaited_once_with(reply)


async def test_held_with_nobody_waiting(db: AsyncSession) -> None:
    await _held_people(db, 0)
    update, context = _command(OPS_B, ADMIN_B, _admin_of_b(), private=False)
    await handlers.held_command(update, context)
    update.message.reply_text.assert_awaited_once_with("Nobody is held right now.")


def test_held_is_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _built_app(monkeypatch)
    commands = {
        command
        for handler in app.handlers[0]
        for command in getattr(handler, "commands", ())
    }
    assert "held" in commands


@pytest.mark.parametrize("decision", ["approve", "flag", "pending", "block", "failed"])
async def test_joiner_does_not_wait_for_a_queued_alert(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B), _ops_chat(), _log_chat())
    app = _admin_of_b()
    release = asyncio.Event()
    delivered: list[int] = []

    async def send(**kwargs):
        if kwargs["chat_id"] < 0:
            await release.wait()
            delivered.append(kwargs["chat_id"])

    app.bot.send_message.side_effect = send
    if decision == "failed":
        app.bot.approve_chat_join_request.side_effect = Forbidden("no rights")
    result = await asyncio.wait_for(
        handlers.apply_verification_decision(
            app,
            decision="approve" if decision == "failed" else decision,
            telegram_user_id=OTHER,
            channel_id=CHANNEL_B,
        ),
        2,
    )
    assert result == ("pending" if decision == "failed" else decision)
    assert delivered == []
    release.set()
    await drain_alerts()
    assert delivered


# --- 9: a Telegram unban lifts the primary chat's old bans ---------------------


# Channel id 0 is the operator's ban, which a chat admin cannot lift.
@pytest.mark.parametrize(("old_chat", "status"), [(None, "overturned"), (0, "active")])
async def test_telegram_unban_lifts_bans_without_a_chat(
    db: AsyncSession, old_chat, status
) -> None:
    await _add(
        db,
        Ban(telegram_user_id=BANNED, channel_id=old_chat, fingerprint_hash=FP, status="active"),
    )
    app = _app()
    await handlers.on_chat_member(_member_update(ChatMemberBanned, ChatMemberLeft), _context(app))
    await handlers.on_join_request(_join_request(BANNED), _context(app))
    assert [ban.status for ban in await _bans(db)][0] == status
    assert app.bot.decline_chat_join_request.await_count == (status == "active")


async def test_telegram_unban_keeps_the_operators_ban_beside_an_old_one(
    db: AsyncSession,
) -> None:
    await _add(
        db,
        Ban(telegram_user_id=BANNED, channel_id=None, fingerprint_hash=FP, status="active"),
        Ban(telegram_user_id=BANNED, channel_id=0, fingerprint_hash=FP, status="active"),
    )
    await handlers.on_chat_member(
        _member_update(ChatMemberBanned, ChatMemberLeft), _context(_app())
    )
    assert {ban.channel_id: ban.status for ban in await _bans(db)} == {
        None: "overturned",
        0: "active",
    }


async def test_unban_elsewhere_leaves_the_old_bans(db: AsyncSession) -> None:
    await _add(
        db,
        _channel(CHANNEL_B, ADMIN_B),
        Ban(telegram_user_id=BANNED, channel_id=None, fingerprint_hash=FP, status="active"),
    )
    update = _member_update(ChatMemberBanned, ChatMemberLeft)
    change = update.chat_member
    update = SimpleNamespace(
        chat_member=SimpleNamespace(
            chat=SimpleNamespace(id=CHANNEL_B),
            from_user=change.from_user,
            old_chat_member=change.old_chat_member,
            new_chat_member=change.new_chat_member,
        )
    )
    await handlers.on_chat_member(update, _context(_app()))
    assert [ban.status for ban in await _bans(db)] == ["active"]


# --- 10: the late-request alert survives ---------------------------------------


async def test_queued_late_requests_are_sent_on_shutdown(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _built_app(monkeypatch)
    alert = AsyncMock()
    stop = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.log_to_ops_channel", alert)
    monkeypatch.setattr(Application, "stop", stop)
    for user_id in (6001, 6002):
        await handlers._queue_stale_request(app, CHANNEL_A, _join_request(user_id).chat_join_request.from_user)
    alert.assert_not_awaited()
    await app.stop()
    alert.assert_awaited_once()
    assert "user ID 6002" in alert.await_args.kwargs["body"]
    stop.assert_awaited_once()
    assert [job.name for job in app.job_queue.jobs() if job.name == "_flush"] == []


async def test_a_long_late_request_list_fits_one_message(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B, title="T" * 255))
    app = _admin_of_b()
    for user_id in range(1, 301):
        app.bot_data.setdefault(handlers._STALE_KEY, {}).setdefault(CHANNEL_B, {})[user_id] = (
            "\U0001F600" * 60
        )
    await handlers._alert_stale_requests(app, CHANNEL_B)
    await drain_alerts()
    [(_, text)] = _sent(app)
    listed = text.count("user ID ")
    assert len(text.encode("utf-16-le")) // 2 <= 4096
    assert listed > 0
    assert f"and {300 - listed} more" in text
    assert text.endswith("get a link.")


# --- 11: network score uses the right row --------------------------------------


@pytest.mark.parametrize("severities", [("low", "permanent"), ("permanent", "low")])
async def test_network_score_uses_the_most_severe_shared_ban(
    db: AsyncSession, severities: tuple[str, str]
) -> None:
    await _add(
        db,
        *[
            Ban(
                telegram_user_id=1,
                channel_id=CHANNEL_B,
                fingerprint_hash=OTHER_FP,
                category="spam",
                severity=severity,
                shared=True,
                status="active",
                device_token_hash=f"0x{number}",
            )
            if number == 0
            else Ban(
                telegram_user_id=2,
                channel_id=CHANNEL_B,
                fingerprint_hash=OTHER_FP,
                category="spam",
                severity=severity,
                shared=True,
                status="active",
            )
            for number, severity in enumerate(severities)
        ],
        Ban(
            telegram_user_id=3,
            channel_id=-100444,
            fingerprint_hash=OTHER_FP,
            category="scam_fraud",
            severity="permanent",
            shared=False,
        ),
    )
    chain = _chain()
    chain.get_reputation = AsyncMock(return_value={"score": 0, "active_bans": 2})
    policy = _policy(CHANNEL_A)
    result = await check_known_bad(
        db,
        chain,
        telegram_user_id=OTHER,
        fingerprint_hash=OTHER_FP,
        device_token_hash=None,
        ip_hash=OTHER_IP,
        channel_id=CHANNEL_A,
        policy=policy,
    )
    expected = compute_network_score(
        [{"category": "spam", "severity": "permanent"}], policy=policy
    )
    assert f"network_score:{expected}" in result.risk_factors


# --- 12: missing tests ---------------------------------------------------------


async def test_unban_then_join_and_verify_makes_a_member(
    db: AsyncSession, api_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(db, _profile(BANNED, device_token_hash=TOKEN))
    app = _app()
    await handlers.on_chat_member(
        _member_update(ChatMemberMember, ChatMemberBanned), _context(app)
    )
    await handlers.on_chat_member(_member_update(ChatMemberBanned, ChatMemberLeft), _context(app))
    assert (await db.scalar(select(Profile.status))) == "left"

    await handlers.on_join_request(_join_request(BANNED), _context(app))
    token = await db.scalar(select(VerificationToken.token))
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: app)
    proof = await challenge_proof_for(api_client, token)
    response = await api_client.post(
        "/api/verify/submit",
        json={
            "token": token,
            "visitor_id": "visitor-api-test",
            "device_type": "desktop",
            "typed_text": VERIFICATION_SENTENCE,
            "keystrokes": [
                {"key": "a", "down": step * 170 + step % 3 * 23, "up": step * 170 + 90}
                for step in range(40)
            ],
            "privacy_accepted": True,
            "env_flags": {},
            "challenge_proof": proof,
        },
    )
    assert response.json() == {"decision": "approve"}, response.text
    app.bot.approve_chat_join_request.assert_awaited_once_with(
        chat_id=CHANNEL_A, user_id=BANNED
    )
    statuses = (await db.scalars(select(Profile.status))).all()
    assert statuses and set(statuses) == {"approved"}


@pytest.mark.parametrize(
    "data",
    [
        "ban_",
        "ban_abc",
        f"ban_{CHANNEL_A}_{BANNED}_1",
        "ban_cat_",
        "ban_cat_spam",
        f"ban_cat_spam_{CHANNEL_A}",
        f"ban_cat_spam_x_{BANNED}",
        f"ban_cat_spam_{CHANNEL_A}_x",
        f"ban_cat_nothing_{CHANNEL_A}_{BANNED}",
        "ban_sev_",
        f"ban_sev_high_{CHANNEL_A}_{BANNED}",
        f"ban_sev_high_99_{CHANNEL_A}_{BANNED}",
        f"ban_sev_high_-1_{CHANNEL_A}_{BANNED}",
        f"ban_sev_extreme_0_{CHANNEL_A}_{BANNED}",
        f"ban_sev_high_0_x_{BANNED}",
        "ban_cancel_",
        "ban_cancel_x",
    ],
)
async def test_malformed_ban_buttons_are_answered(db: AsyncSession, data: str) -> None:
    await _add(db, _profile(BANNED))
    app = _admin_app()
    update = await _press(data, ADMIN_A, app)
    update.callback_query.answer.assert_awaited_once()
    assert await _bans(db) == []
    app.bot.ban_chat_member.assert_not_awaited()
