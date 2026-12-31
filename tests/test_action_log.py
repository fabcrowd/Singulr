"""The action log: one row for each thing the bot, an admin or the operator did."""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import ChatMemberBanned, ChatMemberLeft, ChatMemberMember
from telegram.error import BadRequest

from singulr import db as app_database
from singulr.api import admin
from singulr.bot import handlers, runtime
from singulr.bot.inbox import JoinQueue
from singulr.config import get_settings
from singulr.domain.ban_taxonomy import DEVICE_MATCH_REASONS, BanCategory
from singulr.models import ActionLog, AppealRecord, Ban, ChatRole, WaitingPerson
from singulr.services import action_log, retention
from singulr.services.action_log import Action, person_name, record_action
from singulr.services.bans import record_ban
from singulr.services.chat_migration import forget_moves, move_chat
from singulr.services.tokens import TokenRateLimitError
from singulr.services.waiting import (
    DECIDING,
    LINK_SENT,
    NOT_REMOVED,
    REFUSING,
    record_waiting,
)
from tests import test_review_findings
from tests.test_ban_scoping import (
    ADMIN,
    BANNED,
    CHANNEL_A,
    CHANNEL_B,
    FP,
    IP,
    TOKEN,
    _add,
    _bot_context,
    _member_update,
    _profile,
    _SessionContext,
)
from tests.test_e2e_findings import _banned_in_a, _decide
from tests.test_review_findings import ADMIN_A, ADMIN_B, _app, _channel, _query
from tests.test_waiting import JOINER, _admin_app, _join_request, _no_dm, _wait_row
from tests.verify_helpers import drain_alerts

db = test_review_findings.db

JOINER_NAME = "Jo Doe (@jo)"


async def _log(session: AsyncSession) -> list[ActionLog]:
    result = await session.scalars(
        select(ActionLog).order_by(ActionLog.id).execution_options(populate_existing=True)
    )
    return list(result.all())


def _facts(row: ActionLog) -> tuple:
    return (row.action, row.channel_id, row.subject_id, row.actor_kind, row.actor_id)


async def _press(data: str, app: MagicMock) -> None:
    update, context = _query(data, ADMIN_A, app)
    admin_user = update.callback_query.from_user
    admin_user.first_name, admin_user.last_name, admin_user.username = "Ada", None, "ada"
    await handlers.on_callback(update, context)
    await drain_alerts()


# --- the recorder ----------------------------------------------------------------


async def test_a_row_is_committed_with_the_chat_title(app_db: None) -> None:
    async with app_database.SessionLocal() as session:
        await _add(session, _channel(CHANNEL_A, ADMIN_A, "Harbor"))

    await record_action(Action.BANNED, channel_id=CHANNEL_A, subject_id=BANNED, reason="raid")

    async with app_database.SessionLocal() as session:
        [row] = await _log(session)
    assert (row.chat_title, row.reason, row.actor_kind) == ("Harbor", "raid", "bot")
    assert row.at is not None


async def test_a_given_session_stores_the_row_with_the_callers_commit(
    db_session: AsyncSession,
) -> None:
    await record_action(Action.HELD, channel_id=CHANNEL_A, session=db_session)
    await db_session.rollback()
    assert await _log(db_session) == []

    await record_action(Action.HELD, channel_id=CHANNEL_A, session=db_session)
    await db_session.commit()
    [row] = await _log(db_session)
    assert row.chat_title is None


async def test_chat_zero_is_no_chat_and_long_texts_are_trimmed(db_session: AsyncSession) -> None:
    await record_action(
        Action.BANNED,
        channel_id=0,
        subject_name="s" * 300,
        actor_name="a" * 300,
        reason="r" * 1500,
        session=db_session,
    )
    await db_session.commit()

    [row] = await _log(db_session)
    assert row.channel_id is None
    assert (len(row.subject_name), len(row.actor_name), len(row.reason)) == (256, 256, 1000)


async def test_a_row_that_cannot_be_written_is_only_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(app_database, "SessionLocal", MagicMock(side_effect=RuntimeError("down")))

    await record_action(Action.BANNED, channel_id=CHANNEL_A)

    [record] = [r for r in caplog.records if r.name == "singulr.services.action_log"]
    assert record.levelno == logging.ERROR
    assert "banned" in record.getMessage() and str(CHANNEL_A) in record.getMessage()


@pytest.mark.parametrize(
    ("name", "username", "shown"),
    [
        ("Ann Lee", "ann", "Ann Lee (@ann)"),
        ("Ann Lee", None, "Ann Lee"),
        (None, "ann", "@ann"),
        ("", "", None),
    ],
)
def test_person_name(name: str | None, username: str | None, shown: str | None) -> None:
    assert person_name(name, username) == shown


# --- clean-up and chat moves ------------------------------------------------------


async def test_rows_older_than_a_year_are_removed(app_db: None) -> None:
    now = datetime.now(UTC)
    async with app_database.SessionLocal() as session:
        await _add(
            session,
            ActionLog(action="held", subject_id=1, at=now - timedelta(days=366)),
            ActionLog(action="held", subject_id=2, at=now - timedelta(days=364)),
        )

    removed = await retention.purge_old_data(app_database.SessionLocal)

    assert removed["action_log"] == 1
    async with app_database.SessionLocal() as session:
        assert [row.subject_id for row in await _log(session)] == [2]


async def test_the_rows_follow_a_chat_to_its_new_id(app_db: None) -> None:
    async with app_database.SessionLocal() as session:
        await _add(
            session,
            _channel(-500, ADMIN_A),
            ActionLog(action="held", channel_id=-500),
        )

    await move_chat(-500, -100500)
    forget_moves()

    async with app_database.SessionLocal() as session:
        rows = await _log(session)
        assert [row.channel_id for row in rows if row.action == "held"] == [-100500]
        [moved] = [row for row in rows if row.action == "chat_moved"]
        assert moved.channel_id == -100500 and "-500" in moved.reason
        assert await session.get(ChatRole, -100500) is not None


# --- each place that writes a row -------------------------------------------------


@pytest.mark.parametrize(
    ("decision", "action"),
    [
        ("approve", "admitted"),
        ("flag", "flagged"),
        ("pending", "held"),
        ("block", "denied"),
    ],
)
async def test_a_verification_outcome(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, decision: str, action: str
) -> None:
    monkeypatch.setattr(handlers, "_admit_and_tell", AsyncMock())

    await handlers.apply_verification_decision(
        _admin_app(),
        decision=decision,
        telegram_user_id=JOINER,
        channel_id=CHANNEL_A,
        reason="known_ban_match",
        display_name="Jo Doe",
        username="jo",
    )
    await drain_alerts()

    [row] = await _log(db)
    assert _facts(row) == (action, CHANNEL_A, JOINER, "bot", None)
    assert (row.subject_name, row.reason) == (JOINER_NAME, "known ban match.")


async def test_a_refusal_telegram_will_not_carry_out_is_a_hold(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handlers, "_removal_refusal", AsyncMock(return_value="No rights."))

    await handlers.apply_verification_decision(
        _admin_app(),
        decision="block",
        telegram_user_id=JOINER,
        channel_id=CHANNEL_A,
        reason="known_ban_match",
    )
    await drain_alerts()

    [row] = await _log(db)
    assert _facts(row) == ("held", CHANNEL_A, JOINER, "bot", None)
    assert row.reason == "Could not be removed: known ban match."


@pytest.mark.parametrize("decision", ["block", "pending"])
async def test_a_hold_that_has_its_row_writes_no_second_one(
    db: AsyncSession, decision: str
) -> None:
    outcome = await handlers.keep_for_admins(
        None, CHANNEL_A, JOINER, decision, "Jo Doe", "jo", write_row=False
    )

    assert outcome == decision
    [waiting_person] = list(await db.scalars(select(WaitingPerson)))
    assert waiting_person.telegram_user_id == JOINER
    assert await _log(db) == []


async def test_an_admit_that_fails_is_one_hold(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        handlers, "_admit_and_tell", AsyncMock(side_effect=BadRequest("Not enough rights"))
    )

    outcome = await handlers.apply_verification_decision(
        _admin_app(), decision="approve", telegram_user_id=JOINER, channel_id=CHANNEL_A
    )
    await drain_alerts()

    assert outcome == "pending"
    [row] = await _log(db)
    assert _facts(row) == ("held", CHANNEL_A, JOINER, "bot", None)


async def test_a_request_kept_after_a_failure(db: AsyncSession) -> None:
    await handlers.keep_for_admins(None, CHANNEL_A, JOINER, "pending", "Jo Doe", "jo")

    [row] = await _log(db)
    assert _facts(row) == ("held", CHANNEL_A, JOINER, "bot", None)
    assert row.subject_name == JOINER_NAME


async def test_a_join_request_of_a_banned_account(db: AsyncSession) -> None:
    await record_ban(db, telegram_user_id=JOINER, channel_id=CHANNEL_A)

    await handlers.on_join_request(*_join_request(_admin_app()))
    await drain_alerts()

    [row] = await _log(db)
    assert _facts(row) == ("denied", CHANNEL_A, JOINER, "bot", None)
    assert (row.subject_name, row.reason) == (JOINER_NAME, "Account is banned in this chat")


@pytest.mark.parametrize(("button", "action"), [("letin", "approved"), ("decline", "declined")])
async def test_an_admin_answers_a_waiting_person(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, button: str, action: str
) -> None:
    monkeypatch.setattr(handlers, "grant_access", AsyncMock())
    await _wait_row(db)

    await _press(f"{button}_{CHANNEL_A}_{JOINER}", _admin_app())

    [row] = await _log(db)
    assert _facts(row) == (action, CHANNEL_A, JOINER, "admin", ADMIN_A)
    assert (row.subject_name, row.actor_name) == (JOINER_NAME, "Ada (@ada)")


async def test_deny_and_ban_from_a_card(db: AsyncSession) -> None:
    await _add(db, _profile(JOINER, status="held"))
    await _wait_row(db)

    await _press(f"deny_{CHANNEL_A}_{JOINER}", _admin_app())

    [row] = await _log(db)
    assert _facts(row) == ("banned", CHANNEL_A, JOINER, "admin", ADMIN_A)
    assert row.subject_name == JOINER_NAME
    assert row.reason.endswith("Category: other.")


async def test_ban_with_a_category_from_a_card(db: AsyncSession) -> None:
    await _add(db, _profile(JOINER, status="held"))
    await _wait_row(db)
    scam = list(BanCategory).index(BanCategory.SCAM_FRAUD)

    await _press(f"ban_sev_high_{scam}_{CHANNEL_A}_{JOINER}", _admin_app())

    [row] = await _log(db)
    assert _facts(row) == ("banned", CHANNEL_A, JOINER, "admin", ADMIN_A)
    assert row.reason == "Category: scam fraud (high)."


async def test_a_ban_made_in_telegram(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED))

    await handlers.on_chat_member(
        _member_update(ChatMemberMember, ChatMemberBanned), _bot_context()
    )
    await drain_alerts()

    [row] = await _log(db)
    assert _facts(row) == ("banned", CHANNEL_A, BANNED, "admin", ADMIN)
    assert (row.subject_name, row.actor_name, row.chat_title) == ("Target", "Actor", "Harbor")


async def test_a_category_for_a_ban_made_in_telegram_adds_no_row(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED))
    await handlers.on_chat_member(
        _member_update(ChatMemberMember, ChatMemberBanned), _bot_context()
    )
    await drain_alerts()
    scam = list(BanCategory).index(BanCategory.SCAM_FRAUD)

    await _press(f"ban_sev_high_{scam}_{CHANNEL_A}_{BANNED}", _admin_app())

    categories = list(await db.scalars(select(Ban.category).where(Ban.telegram_user_id == BANNED)))
    assert set(categories) == {BanCategory.SCAM_FRAUD.value}
    [row] = await _log(db)
    assert (row.action, row.channel_id, row.subject_id) == ("banned", CHANNEL_A, BANNED)


async def test_an_unban_made_in_telegram(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED))
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A)

    await handlers.on_chat_member(
        _member_update(ChatMemberBanned, ChatMemberLeft), _bot_context()
    )
    await drain_alerts()

    [row] = await _log(db)
    assert _facts(row) == ("unbanned", CHANNEL_A, BANNED, "admin", ADMIN)


@pytest.mark.parametrize(("chat_id", "stored"), [(CHANNEL_A, CHANNEL_A), (0, None)])
async def test_a_ban_by_the_operator(
    db: AsyncSession,
    api_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    chat_id: int,
    stored: int | None,
) -> None:
    monkeypatch.setenv("ADMIN_API_KEY", "secret-internal-key")
    get_settings.cache_clear()
    await _add(db, _profile(BANNED, display_name_snapshot="Sam"))

    response = await api_client.post(
        "/api/internal/ban",
        json={"telegram_user_id": BANNED, "channel_id": chat_id, "reason": "raid"},
        headers={"X-Admin-Key": "secret-internal-key"},
    )

    assert response.status_code == 200
    [row] = await _log(db)
    assert _facts(row) == ("banned", stored, BANNED, "operator", None)
    assert (row.subject_name, row.reason) == ("Sam", "raid")


async def test_an_unban_by_the_operator(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED, display_name_snapshot="Sam"))
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    app = _admin_app()
    app.bot.unban_chat_member = AsyncMock()
    monkeypatch.setattr(runtime, "_application", app)

    await admin.unban_user(admin.UnbanBody(telegram_user_id=BANNED), None, db)
    await drain_alerts()

    [row] = await _log(db)
    assert _facts(row) == ("unbanned", CHANNEL_A, BANNED, "operator", None)
    assert row.subject_name == "Sam"


async def test_an_appeal_is_filed(db: AsyncSession) -> None:
    await _banned_in_a(db)

    [appeal] = list(await db.scalars(select(AppealRecord)))
    [row] = await _log(db)
    assert _facts(row) == ("appeal_filed", CHANNEL_A, BANNED, "member", BANNED)
    assert row.reason == appeal.reason


@pytest.mark.parametrize(
    ("button", "action", "reason"),
    [("no", "appeal_refused", ""), ("ok", "unbanned", "Appeal accepted")],
)
async def test_an_admin_decides_an_appeal(
    db: AsyncSession, button: str, action: str, reason: str
) -> None:
    app, _ = await _banned_in_a(db)
    [appeal] = list(await db.scalars(select(AppealRecord)))
    before = len(await _log(db))

    await _decide(f"apl_{button}_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)

    [row] = (await _log(db))[before:]
    assert _facts(row) == (action, CHANNEL_A, BANNED, "admin", ADMIN_A)
    assert (row.actor_name, row.reason) == ("Ada (@ada)", reason)


async def test_a_request_that_waited_too_long(db: AsyncSession) -> None:
    await _wait_row(db, created_at=datetime.now(UTC) - timedelta(days=20))

    closed = await retention.close_old_requests(_admin_app(), lambda: _SessionContext(db))
    await drain_alerts()

    assert closed == 1
    [row] = await _log(db)
    assert _facts(row) == ("expired", CHANNEL_A, JOINER, "bot", None)
    assert (row.subject_name, row.reason) == (JOINER_NAME, "Waited 14 days")


# --- people who come to wait for an admin ------------------------------------------


async def test_a_request_that_arrived_while_the_bot_was_away_is_a_hold(db: AsyncSession) -> None:
    app = _admin_app()

    await handlers.on_join_request(*_join_request(app, age=timedelta(hours=1)))
    await drain_alerts()

    [row] = await _log(db)
    assert _facts(row) == ("held", CHANNEL_A, JOINER, "bot", None)
    assert (row.subject_name, row.reason) == (
        JOINER_NAME,
        "Asked to join while the bot was not running.",
    )


async def test_a_link_that_cannot_be_sent_is_a_hold(db: AsyncSession) -> None:
    app = _admin_app()
    _no_dm(app)

    await handlers.on_join_request(*_join_request(app))
    await drain_alerts()

    [row] = await _log(db)
    assert _facts(row) == ("held", CHANNEL_A, JOINER, "bot", None)
    assert row.reason == "The verification link could not be sent."


async def test_too_many_links_and_no_message_is_a_hold(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        handlers, "create_token", AsyncMock(side_effect=TokenRateLimitError("limit"))
    )
    app = _admin_app()
    _no_dm(app)

    await handlers.on_join_request(*_join_request(app))
    await drain_alerts()

    [row] = await _log(db)
    assert _facts(row) == ("held", CHANNEL_A, JOINER, "bot", None)
    assert row.reason == (
        "Asked too many times today. No link was sent and they could not be told."
    )


async def test_a_card_ban_that_cannot_remove_the_person_is_also_a_hold(
    db: AsyncSession,
) -> None:
    await _add(db, _profile(JOINER, status="held"))
    await _wait_row(db)
    app = _admin_app()
    app.bot.ban_chat_member.side_effect = BadRequest("Not enough rights")

    await _press(f"deny_{CHANNEL_A}_{JOINER}", app)

    banned, held = await _log(db)
    assert _facts(banned) == ("banned", CHANNEL_A, JOINER, "admin", ADMIN_A)
    assert _facts(held) == ("held", CHANNEL_A, JOINER, "bot", None)
    assert held.reason == "Banned, but could not be removed from the chat"


async def test_a_second_tap_on_a_ban_that_is_stored_writes_no_rows(db: AsyncSession) -> None:
    await _add(db, _profile(JOINER, status="held"))
    await _wait_row(db)
    app = _admin_app()
    app.bot.ban_chat_member.side_effect = BadRequest("Not enough rights")

    await _press(f"deny_{CHANNEL_A}_{JOINER}", app)
    await _press(f"deny_{CHANNEL_A}_{JOINER}", app)

    assert app.bot.ban_chat_member.await_count == 2
    assert [row.action for row in await _log(db)] == ["banned", "held"]


@pytest.mark.parametrize("banned_by", [CHANNEL_B, 0])
async def test_the_first_ban_here_is_logged_when_another_ban_already_applies(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, banned_by: int
) -> None:
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", str(CHANNEL_B))
    get_settings.cache_clear()
    await _add(db, _channel(CHANNEL_B, ADMIN_B), _profile(JOINER, status="held"))
    await record_ban(db, telegram_user_id=JOINER, channel_id=banned_by)
    # Held here again after the other ban, so the card's button is still open.
    await _wait_row(db)
    assert await handlers._has_active_ban(JOINER, CHANNEL_A)

    await _press(f"deny_{CHANNEL_A}_{JOINER}", _admin_app())

    [row] = await _log(db)
    assert _facts(row) == ("banned", CHANNEL_A, JOINER, "admin", ADMIN_A)


async def test_a_tap_on_the_bots_own_refusal_writes_no_row(db: AsyncSession) -> None:
    await _add(db, _profile(JOINER, status="held"))
    await record_ban(
        db, telegram_user_id=JOINER, channel_id=CHANNEL_A, reason=DEVICE_MATCH_REASONS[0]
    )
    await record_waiting(CHANNEL_A, JOINER, NOT_REMOVED, "Jo Doe", "jo")
    app = _admin_app()

    await _press(f"deny_{CHANNEL_A}_{JOINER}", app)

    app.bot.ban_chat_member.assert_awaited_once()
    assert await _log(db) == []


# --- decisions a restart interrupted -------------------------------------------------


async def test_a_start_up_logs_each_interrupted_decision_once(app_db: None) -> None:
    for user_id, kind in ((1, DECIDING), (2, REFUSING), (3, LINK_SENT)):
        await record_waiting(CHANNEL_A, user_id, kind, "Jo Doe", "jo")
    queue = JoinQueue(SimpleNamespace(token="1:x"))

    await queue.restore()
    await queue.restore()

    async with app_database.SessionLocal() as session:
        rows = await _log(session)
    assert [(_facts(row), row.subject_name, row.reason) for row in rows] == [
        (
            ("held", CHANNEL_A, 1, "bot", None),
            JOINER_NAME,
            "A decision was interrupted by a restart.",
        ),
        (
            ("held", CHANNEL_A, 2, "bot", None),
            JOINER_NAME,
            "A refusal was interrupted by a restart.",
        ),
    ]


async def test_a_start_up_with_nothing_to_recover_writes_no_row(app_db: None) -> None:
    await JoinQueue(SimpleNamespace(token="1:x")).restore()

    async with app_database.SessionLocal() as session:
        assert await _log(session) == []


@pytest.mark.parametrize("waiting_here", [True, False])
async def test_approving_someone_already_in_the_chat(
    db: AsyncSession, waiting_here: bool
) -> None:
    await _add(db, _profile(JOINER))
    if waiting_here:
        await _wait_row(db)
    app = _app({(CHANNEL_A, ADMIN_A): "administrator", (CHANNEL_A, JOINER): "member"})
    app.job_queue = None

    await _press(f"approve_{CHANNEL_A}_{JOINER}", app)

    expected = [("approved", CHANNEL_A, JOINER, "admin", ADMIN_A)] if waiting_here else []
    assert [_facts(row) for row in await _log(db)] == expected


# --- unbans and the operator -------------------------------------------------------


async def test_a_refusal_lifted_with_its_ban_is_logged_in_its_own_chat(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", str(CHANNEL_A))
    get_settings.cache_clear()
    other = BANNED + 1
    await _add(
        db,
        _channel(CHANNEL_A, ADMIN_A),
        _channel(CHANNEL_B, ADMIN_B),
        _profile(BANNED),
    )
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    await record_ban(
        db,
        telegram_user_id=other,
        channel_id=CHANNEL_B,
        reason=DEVICE_MATCH_REASONS[0],
        fingerprint_hash=FP,
        device_token_hash=TOKEN,
        ip_hash=IP,
        further=True,
    )
    app = _admin_app()
    app.bot.unban_chat_member = AsyncMock()
    monkeypatch.setattr(runtime, "_application", app)

    await admin.unban_user(admin.UnbanBody(telegram_user_id=BANNED), None, db)
    await drain_alerts()

    [row] = [row for row in await _log(db) if row.channel_id == CHANNEL_B]
    assert _facts(row) == ("unbanned", CHANNEL_B, other, "bot", None)
    assert row.reason == "Lifted with the ban it came from"


async def test_an_unban_goes_on_when_its_row_cannot_be_read_for(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app, _ = await _banned_in_a(db)
    [appeal] = list(await db.scalars(select(AppealRecord)))
    monkeypatch.setattr(runtime, "_application", app)
    scalars = db.scalars

    def failing(*args, **kwargs):
        if sys._getframe(1).f_code.co_name == "_record_unbanned":
            raise OperationalError("SELECT", {}, Exception("down"))
        return scalars(*args, **kwargs)

    monkeypatch.setattr(db, "scalars", failing)

    body = await admin.unban_user(admin.UnbanBody(ban_id=appeal.ban_id), None, db)
    await drain_alerts()

    assert (body["ok"], body["ban_id"], body["status"]) == (True, appeal.ban_id, "overturned")
    assert (body["appeals_closed"], body["person_told"]) == ([appeal.id], True)
    assert "Could not log the unban" in caplog.text
    assert [row.action for row in await _log(db)] == ["appeal_filed"]


async def test_the_operators_reason_is_stored_without_private_details(
    db: AsyncSession, api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_API_KEY", "secret-internal-key")
    get_settings.cache_clear()

    response = await api_client.post(
        "/api/internal/ban",
        json={
            "telegram_user_id": BANNED,
            "channel_id": CHANNEL_A,
            "reason": f"raid from 203.0.113.7 device {'ab' * 32}",
        },
        headers={"X-Admin-Key": "secret-internal-key"},
    )

    assert response.status_code == 200
    [row] = await _log(db)
    assert row.reason == "raid from [removed] device [removed]"


async def test_a_decline_goes_through_when_its_row_cannot_be_written(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = SimpleNamespace(SessionLocal=MagicMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr(action_log, "db", broken)
    await _wait_row(db)
    app = _admin_app()

    await _press(f"decline_{CHANNEL_A}_{JOINER}", app)

    broken.SessionLocal.assert_called_once_with()
    app.bot.decline_chat_join_request.assert_awaited_once_with(chat_id=CHANNEL_A, user_id=JOINER)
    assert list(await db.scalars(select(WaitingPerson))) == []
    assert await _log(db) == []


# --- nothing happened, nothing written --------------------------------------------


async def test_a_request_that_is_gone_writes_no_row(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        handlers, "_admit_and_tell", AsyncMock(side_effect=BadRequest("Hide_requester_missing"))
    )

    outcome = await handlers.apply_verification_decision(
        _admin_app(), decision="approve", telegram_user_id=JOINER, channel_id=CHANNEL_A
    )

    assert outcome == "request_gone"
    assert await _log(db) == []


async def test_an_unban_that_lifts_nothing_writes_no_row(db: AsyncSession) -> None:
    with pytest.raises(HTTPException):
        await admin.unban_user(admin.UnbanBody(telegram_user_id=BANNED), None, db)

    assert await _log(db) == []
