"""Round 10: a community with a log chat gets one line there for every decision."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import ChatMemberBanned, ChatMemberLeft, ChatMemberMember

from singulr.api import admin
from singulr.bot import handlers, runtime
from singulr.config import get_settings
from singulr.domain.ban_taxonomy import DEVICE_MATCH_REASONS, BanCategory
from singulr.models import AppealRecord, Ban, WaitingPerson
from singulr.services import retention, waiting
from singulr.services.bans import record_ban
from tests import test_review_findings
from tests.test_ban_scoping import (
    BANNED,
    CHANNEL_A,
    CHANNEL_B,
    _add,
    _member_update,
    _profile,
    _SessionContext,
)
from tests.test_e2e_findings import _appeal, _decide
from tests.test_review_findings import (
    ADMIN_A,
    ADMIN_B,
    OPS_CHAT,
    _admin_app,
    _channel,
    _query,
    _sent,
)
from tests.verify_helpers import drain_alerts

db = test_review_findings.db

LOG = -100444
NAMES = {"display_name_snapshot": "Sam", "username_snapshot": "sam"}
SAM = f"Sam (@sam), user ID {BANNED}"
# Telegram's own events carry the name the account has now.
TARGET = f"Target, user ID {BANNED}"


@pytest.fixture
def logged(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
    """The primary chat, with an alerts group and a log chat."""
    monkeypatch.setenv("LOG_CHANNEL_ID", str(LOG))
    get_settings.cache_clear()
    return db


def _log(app: MagicMock) -> list[str]:
    return [text for chat, text in _sent(app) if chat == LOG]


async def _setup(db: AsyncSession, **profile) -> MagicMock:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED, **{**NAMES, **profile}))
    app = _admin_app()
    app.job_queue = None
    app.bot.unban_chat_member = AsyncMock()
    return app


async def _tap(data: str, app: MagicMock) -> None:
    update, context = _query(data, ADMIN_A, app)
    who = update.callback_query.from_user
    who.first_name, who.last_name, who.username = "Ada", None, "ada"
    await handlers.on_callback(update, context)
    await drain_alerts()


async def _decision(app: MagicMock, decision: str, reason: str = "Social profile review") -> None:
    await handlers.apply_verification_decision(
        app,
        decision=decision,
        telegram_user_id=BANNED,
        channel_id=CHANNEL_A,
        reason=reason,
        fingerprint_hash="0x" + "a1" * 32,
    )
    await drain_alerts()


@pytest.mark.parametrize(
    ("decision", "line"),
    [
        ("approve", f"✅ VERIFIED and let in: {SAM}. Passed the check."),
        ("flag", f"⚠️ Let in with a note: {SAM}. Social profile review."),
        ("pending", f"⏳ Held for review: {SAM}. Social profile review."),
        ("block", f"🛑 Refused: {SAM}. Social profile review."),
    ],
)
async def test_each_automatic_decision_is_logged(
    logged: AsyncSession, decision: str, line: str
) -> None:
    app = await _setup(logged, status="held" if decision == "pending" else "approved")

    await _decision(app, decision)

    assert _log(app) == [line]
    [logged_call] = [c for c in app.bot.send_message.await_args_list if c.kwargs["chat_id"] == LOG]
    assert logged_call.kwargs.get("reply_markup") is None


async def test_without_a_log_chat_nothing_extra_is_posted(db: AsyncSession) -> None:
    app = await _setup(db, status="held")

    await _decision(app, "pending")
    await _tap(f"decline_{CHANNEL_A}_{BANNED}", app)

    # The hold card, the joiner's own message, and the admin's answer (a reply, not a send).
    assert sorted(chat for chat, _ in _sent(app)) == [OPS_CHAT, BANNED]


@pytest.mark.parametrize("decision", ["block", "pending", "flag"])
async def test_a_card_that_lands_in_the_log_chat_is_not_followed_by_a_line(
    logged: AsyncSession, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    monkeypatch.setenv("ADMIN_OPS_CHAT_ID", str(LOG))
    get_settings.cache_clear()
    app = await _setup(logged, status="held" if decision == "pending" else "approved")

    await _decision(app, decision)

    assert len(_log(app)) == 1


async def test_a_join_request_refused_for_a_ban_is_logged(logged: AsyncSession) -> None:
    app = await _setup(logged)
    await record_ban(logged, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    update = MagicMock()
    update.chat_join_request.chat.id = CHANNEL_A
    update.chat_join_request.from_user = SimpleNamespace(
        id=BANNED, first_name="Sam", last_name=None, username="sam", language_code="en"
    )
    context = MagicMock()
    context.application = app

    await handlers.on_join_request(update, context)
    await drain_alerts()

    assert _log(app) == [
        f"🛑 Refused: {SAM}. Their join request was declined because a ban applies to this "
        "account."
    ]


@pytest.mark.parametrize("button", ["permit", "letin"])
async def test_an_admin_letting_someone_in_is_logged(logged: AsyncSession, button: str) -> None:
    app = await _setup(logged, status="held")

    await _tap(f"{button}_{CHANNEL_A}_{BANNED}", app)

    assert _log(app) == [f"✅ Approved by Ada (@ada): {SAM}. Let in."]


async def test_a_held_person_let_in_by_hand_is_logged(logged: AsyncSession) -> None:
    app = await _setup(logged, status="held")
    context = MagicMock()
    context.application = app
    context.bot = app.bot

    await handlers.on_chat_member(
        _member_update(ChatMemberLeft, ChatMemberMember), context
    )
    await drain_alerts()

    assert _log(app) == [
        f"✅ Let in by Actor in Telegram: {TARGET}. They were waiting for a decision."
    ]


async def test_an_admin_declining_is_logged(logged: AsyncSession) -> None:
    app = await _setup(logged, status="held")

    await _tap(f"decline_{CHANNEL_A}_{BANNED}", app)

    assert _log(app) == [f"❌ Declined by Ada (@ada): {SAM}. Not banned."]


@pytest.mark.parametrize(
    ("data", "detail"),
    [
        (f"deny_{CHANNEL_A}_{BANNED}", "They denied the verification request. Category: other."),
        (
            f"ban_sev_high_{BanCategory.SPAM.value}_{CHANNEL_A}_{BANNED}",
            "Category: spam (high).",
        ),
    ],
)
async def test_an_admin_ban_is_logged_with_its_category(
    logged: AsyncSession, data: str, detail: str
) -> None:
    app = await _setup(logged, status="held")
    if data.startswith("ban_sev_"):
        from singulr.bot.ban_flow import severity_keyboard

        keyboard = severity_keyboard(BanCategory.SPAM, CHANNEL_A, BANNED)
        data = next(
            b.callback_data
            for row in keyboard.inline_keyboard
            for b in row
            if "high" in b.text.lower()
        )

    await _tap(data, app)

    assert _log(app) == [f"🚫 Banned by Ada (@ada): {SAM}. {detail}"]


async def _member_change(app: MagicMock, old: type, new: type) -> None:
    context = MagicMock()
    context.application = app
    context.bot = app.bot
    await handlers.on_chat_member(_member_update(old, new), context)
    await drain_alerts()


async def test_a_ban_and_an_unban_made_in_telegram_are_logged(logged: AsyncSession) -> None:
    app = await _setup(logged)

    await _member_change(app, ChatMemberMember, ChatMemberBanned)
    await _member_change(app, ChatMemberBanned, ChatMemberLeft)

    assert _log(app) == [
        f"🚫 Banned by Actor in Telegram: {TARGET}. "
        "An admin banned or removed them in Telegram. No category chosen.",
        f"✅ Unbanned by Actor in Telegram: {TARGET}.",
    ]


async def test_an_api_unban_is_logged(
    logged: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await _setup(logged)
    await record_ban(logged, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    monkeypatch.setattr(runtime, "_application", app)
    [ban] = (await logged.scalars(select(Ban))).all()

    await admin.unban_user(admin.UnbanBody(ban_id=ban.id), None, logged)
    await drain_alerts()

    assert _log(app) == [f"✅ Unbanned by the person who runs this bot: {SAM}."]


@pytest.mark.parametrize(
    ("action", "line"),
    [
        ("ok", f"✅ Unbanned by Ada (@ada) on appeal: {SAM}."),
        ("no", f"✋ Ban kept by Ada (@ada) on appeal: {SAM}."),
    ],
)
async def test_an_appeal_and_its_answer_are_logged(
    logged: AsyncSession, action: str, line: str
) -> None:
    app = await _setup(logged)
    await record_ban(logged, telegram_user_id=BANNED, channel_id=CHANNEL_A)

    await _appeal(app)
    [appeal] = (await logged.scalars(select(AppealRecord))).all()
    await _decide(f"apl_{action}_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)

    assert _log(app) == [
        f"✋ Appeal opened: {SAM}. They ask for their ban to be lifted.",
        line,
    ]


@pytest.mark.parametrize("kind", ["held", "link"])
async def test_a_request_closed_after_14_days_is_logged(logged: AsyncSession, kind: str) -> None:
    old = datetime.now(UTC) - timedelta(days=15)
    app = await _setup(logged, status="held" if kind == "held" else "approved", created_at=old)
    if kind == "link":
        app = _admin_app()
        app.job_queue = None
        await _add(
            logged,
            WaitingPerson(
                channel_id=CHANNEL_A,
                telegram_user_id=BANNED + 1,
                kind=waiting.LINK_NOT_SENT,
                name="Jo Doe",
                username="jo",
                created_at=old,
            ),
        )
    who = SAM if kind == "held" else f"Jo Doe (@jo), user ID {BANNED + 1}"

    await retention.close_old_requests(app, lambda: _SessionContext(logged))
    await drain_alerts()

    assert _log(app) == [
        f"⌛ Join request closed: {who}. It waited 14 days without a decision."
    ]


async def test_a_name_is_kept_to_one_short_line(logged: AsyncSession) -> None:
    app = await _setup(logged, display_name_snapshot="Sam\nBanned by: nobody " + "x" * 200)

    await _decision(app, "approve")

    [line] = _log(app)
    assert "\n" not in line
    assert "x" * 65 not in line


async def test_another_communitys_ban_is_not_described(logged: AsyncSession) -> None:
    await _add(
        logged,
        _channel(CHANNEL_B, ADMIN_B, "Secret Club"),
        _profile(BANNED, channel_id=CHANNEL_B, display_name_snapshot="Other Name"),
    )
    await record_ban(
        logged, telegram_user_id=BANNED, channel_id=CHANNEL_B, category=BanCategory.SPAM
    )
    app = await _setup(logged, status="held")

    await _decision(app, "pending", "Banned by another community")

    assert _log(app) == [f"⏳ Held for review: {SAM}. Banned by another community."]


async def test_a_held_joiner_who_is_only_counted_still_gets_a_line(
    logged: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("singulr.services.telegram_actions.HELD_CARDS_BEFORE_DIGEST", 0)
    app = await _setup(logged, status="held")

    await _decision(app, "pending")

    assert _log(app) == [f"\u23f3 Held for review: {SAM}. Social profile review."]


async def test_counted_holds_add_no_lines_when_their_count_lands_in_the_log_chat(
    logged: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_OPS_CHAT_ID", str(LOG))
    get_settings.cache_clear()
    monkeypatch.setattr("singulr.services.telegram_actions.HELD_CARDS_BEFORE_DIGEST", 0)
    app = await _setup(logged, status="held")

    await _decision(app, "pending")

    [count] = _log(app)
    assert not count.startswith("\u23f3 Held for review:")


KEPT_OUT = "This chat's record was removed, but {} still applies."
OPERATOR = KEPT_OUT.format("a ban by the person who runs this bot")
ANOTHER = KEPT_OUT.format("a ban by another community")


@pytest.mark.parametrize(("source", "note"), [(0, OPERATOR), (CHANNEL_B, ANOTHER)])
@pytest.mark.parametrize("path", ["api", "telegram"])
async def test_an_unban_that_leaves_a_ban_says_so(
    logged: AsyncSession, monkeypatch: pytest.MonkeyPatch, path: str, source: int, note: str
) -> None:
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", str(CHANNEL_B))
    get_settings.cache_clear()
    app = await _setup(logged)
    await _add(logged, _channel(CHANNEL_B, ADMIN_B, "Secret Club"))
    await record_ban(logged, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    await record_ban(logged, telegram_user_id=BANNED, channel_id=source)

    if path == "api":
        monkeypatch.setattr(runtime, "_application", app)
        ban = (await logged.scalars(select(Ban).where(Ban.channel_id == CHANNEL_A))).one()
        await admin.unban_user(admin.UnbanBody(ban_id=ban.id), None, logged)
        await drain_alerts()
        who = f"the person who runs this bot: {SAM}"
    else:
        await _member_change(app, ChatMemberBanned, ChatMemberLeft)
        who = f"Actor in Telegram: {TARGET}"

    assert _log(app) == [f"\u2705 Unbanned by {who}. {note}"]


@pytest.mark.parametrize("path", ["appeal", "api", "telegram"])
async def test_a_refusal_lifted_with_the_ban_behind_it_is_logged(
    logged: AsyncSession, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    app = await _setup(logged)
    device = "d" * 64
    await record_ban(
        logged, telegram_user_id=BANNED, channel_id=CHANNEL_A, device_token_hash=device
    )
    await record_ban(
        logged,
        telegram_user_id=BANNED + 1,
        channel_id=CHANNEL_A,
        device_token_hash=device,
        reason=DEVICE_MATCH_REASONS[0],
    )

    if path == "appeal":
        await _appeal(app)
        [appeal] = (await logged.scalars(select(AppealRecord))).all()
        await _decide(f"apl_ok_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)
    elif path == "api":
        monkeypatch.setattr(runtime, "_application", app)
        ban = (await logged.scalars(select(Ban).where(Ban.telegram_user_id == BANNED))).first()
        await admin.unban_user(admin.UnbanBody(ban_id=ban.id), None, logged)
        await drain_alerts()
    else:
        await _member_change(app, ChatMemberBanned, ChatMemberLeft)

    refused = (
        f"\u2705 Unbanned: user ID {BANNED + 1}. The ban that had refused them was lifted."
    )
    assert _log(app).count(refused) == 1
