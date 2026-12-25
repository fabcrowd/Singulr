"""Defects found by the end-to-end suite: appeals, used links, size cap, rate limit,
honest admission, removed bot and small leftovers."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import ChatMemberLeft, ChatMemberMember
from telegram.constants import ChatType
from telegram.error import BadRequest

from singulr.bot import chat_setup, handlers
from singulr.config import VERIFICATION_SENTENCE, get_settings
from singulr.models import AppealRecord, Profile, VerificationToken
from singulr.services.bans import record_ban
from singulr.services.rate_limit import reset_verify_limiter
from singulr.services.telegram_actions import grant_access, send_to_admins
from singulr.services.tokens import create_token
from tests import telegram_fake as fake
from tests import test_review_findings
from tests.test_ban_scoping import (
    BANNED,
    CHANNEL_A,
    CHANNEL_B,
    FP,
    IP,
    OTHER_FP,
    OTHER_IP,
    OTHER_TOKEN,
    TOKEN,
    _add,
    _bans,
    _member_update,
    _profile,
)
from tests.test_review_findings import (
    ADMIN_A,
    ADMIN_B,
    _admin_app,
    _app,
    _channel,
    _context,
    _markup_data,
    _query,
    _replies,
    _sent,
)
from tests.verify_helpers import challenge_proof_for, drain_alerts

db = test_review_findings.db

APPEAL_HINT = "If you think this is a mistake, send /appeal to me in a private chat."


def _private(user_id: int, app: MagicMock) -> tuple[MagicMock, MagicMock]:
    update = MagicMock()
    update.effective_chat.id = user_id
    update.effective_chat.type = ChatType.PRIVATE
    update.effective_user.id = user_id
    update.effective_user.first_name = "Sam"
    update.effective_user.last_name = None
    update.effective_user.username = "sam"
    update.effective_user.language_code = "en"
    update.message.reply_text = AsyncMock()
    return update, _context(app)


def _answers(update: MagicMock) -> list[str]:
    return [c.args[0] for c in update.message.reply_text.await_args_list]


async def _appeal(app: MagicMock, user_id: int = BANNED) -> list[str]:
    from singulr.bot.appeals import appeal_command

    update, context = _private(user_id, app)
    await appeal_command(update, context)
    await drain_alerts()
    return _answers(update)


async def _decide(data: str, user_id: int, app: MagicMock) -> MagicMock:
    from singulr.bot.appeals import on_appeal_callback

    update, context = _query(data, user_id, app)
    update.callback_query.from_user.first_name = "Ada"
    update.callback_query.from_user.last_name = None
    update.callback_query.from_user.username = "ada"
    update.callback_query.message.text = "CARD"
    update.callback_query.edit_message_text = AsyncMock()
    await on_appeal_callback(update, context)
    await drain_alerts()
    return update


async def _banned_in_a(db: AsyncSession) -> tuple[MagicMock, list[str]]:
    """A ban in chat A, and the app on which its owner then appealed."""
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED))
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    app = _admin_app("kicked")
    app.bot.unban_chat_member = AsyncMock()
    return app, await _appeal(app)


def _cards(app: MagicMock) -> list:
    return [c for c in app.bot.send_message.await_args_list if c.kwargs.get("reply_markup")]


# --- 1: appeals ------------------------------------------------------------------


async def test_the_denied_message_says_how_to_appeal() -> None:
    from singulr.copy.member import RESTRICTED_DM

    assert RESTRICTED_DM == f"This verification could not be completed. {APPEAL_HINT}"


async def test_appeal_sends_one_card_to_the_admins(db: AsyncSession) -> None:
    app, answers = await _banned_in_a(db)

    assert answers == [
        "Your request was sent to the admins of Harbor. You will hear from me when they decide."
    ]
    [card] = _cards(app)
    [appeal] = (await db.scalars(select(AppealRecord))).all()
    assert _markup_data(card) == [
        f"apl_ok_{CHANNEL_A}_{appeal.id}",
        f"apl_no_{CHANNEL_A}_{appeal.id}",
    ]
    text = card.kwargs["text"]
    for part in ("Sam (@sam)", str(BANNED), "other", f"{datetime.now(UTC):%Y-%m-%d}"):
        assert part in text


async def test_appeal_with_no_ban(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A))
    app = _app()
    assert await _appeal(app) == ["I have no ban on record for you."]
    assert app.bot.mock_calls == []


async def test_a_second_appeal_within_the_cooldown_waits(db: AsyncSession) -> None:
    app, _ = await _banned_in_a(db)
    [answer] = await _appeal(app)
    until = datetime.now(UTC) + timedelta(days=7)
    assert answer == (
        "The admins already have your request. You can ask again after "
        f"{until.day} {until:%B %Y}."
    )
    assert len(_cards(app)) == 1


async def test_an_operator_ban_is_saved_for_the_operator(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A))
    await record_ban(db, telegram_user_id=BANNED, channel_id=0)
    app = _app()

    [answer] = await _appeal(app)

    assert answer.startswith(
        "This ban was set by the person who runs this bot, so chat admins cannot lift it. "
        "I saved your request for them. You can ask again after "
    )
    assert _cards(app) == []
    assert len((await db.scalars(select(AppealRecord))).all()) == 1


async def test_unban_lifts_the_ban_once(db: AsyncSession) -> None:
    app, _ = await _banned_in_a(db)
    [appeal] = (await db.scalars(select(AppealRecord))).all()

    update = await _decide(f"apl_ok_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)

    app.bot.unban_chat_member.assert_awaited_once_with(
        chat_id=CHANNEL_A, user_id=BANNED, only_if_banned=True
    )
    assert {ban.status for ban in await _bans(db)} == {"overturned"}
    assert (await db.scalars(select(Profile.status))).all() == ["left"]
    assert appeal.status == "approved"
    assert (BANNED, "The admins lifted your ban in Harbor. Ask to join again to get a new link.") in (
        _sent(app)
    )
    update.callback_query.edit_message_text.assert_awaited_once_with(
        "CARD\n\nUnbanned by Ada (@ada)."
    )

    second = await _decide(f"apl_ok_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)
    assert _replies(second) == ["Already done: this request was already decided."]
    app.bot.unban_chat_member.assert_awaited_once()


async def test_keep_ban(db: AsyncSession) -> None:
    app, _ = await _banned_in_a(db)
    [appeal] = (await db.scalars(select(AppealRecord))).all()

    update = await _decide(f"apl_no_{CHANNEL_A}_{appeal.id}", ADMIN_A, app)

    assert appeal.status == "denied"
    assert {ban.status for ban in await _bans(db)} == {"active"}
    assert (BANNED, "The admins looked again and the ban stays.") in _sent(app)
    app.bot.unban_chat_member.assert_not_awaited()
    update.callback_query.edit_message_text.assert_awaited_once_with(
        "CARD\n\nBan kept by Ada (@ada)."
    )


@pytest.mark.parametrize(
    ("chat", "presser", "reply"),
    [
        (CHANNEL_A, ADMIN_B, "Only channel administrators can use this action."),
        (
            CHANNEL_B,
            ADMIN_B,
            # CHANNEL_B is not stored here, so it may be an upgraded group's old id.
            "I have no record of that person in this chat. "
            "Send /held to see everyone who is waiting.",
        ),
    ],
    ids=["not_an_admin", "forged_chat"],
)
async def test_appeal_buttons_are_checked(
    db: AsyncSession, chat: int, presser: int, reply: str
) -> None:
    app, _ = await _banned_in_a(db)
    [appeal] = (await db.scalars(select(AppealRecord))).all()
    app.bot.get_chat_member = AsyncMock(
        side_effect=lambda c, u: SimpleNamespace(
            status="administrator" if (c, u) == (CHANNEL_B, ADMIN_B) else "left"
        )
    )

    update = await _decide(f"apl_ok_{chat}_{appeal.id}", presser, app)

    assert _replies(update) == [reply]
    assert {ban.status for ban in await _bans(db)} == {"active"}


async def test_help_mentions_appeal() -> None:
    from singulr.bot.tenant_reset import help_command

    update, context = _private(BANNED, _app())
    update.message.chat = update.effective_chat
    context.bot.get_me = AsyncMock(return_value=MagicMock(username="bot"))
    await help_command(update, context)
    assert [line for line in _answers(update)[0].splitlines() if "/appeal" in line] == [
        "\u2022 /appeal \u2014 banned by mistake? Ask the admins to look again"
    ]


def test_appeal_is_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    from telegram.ext import CommandHandler

    monkeypatch.setenv("BOT_TOKEN", "123456:TEST-token")
    get_settings.cache_clear()
    app = handlers.build_bot_application()
    get_settings.cache_clear()
    commands = {c for h in app.handlers[0] if isinstance(h, CommandHandler) for c in h.commands}
    assert "appeal" in commands


def test_the_page_says_how_to_appeal() -> None:
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1] / "static" / "verify.html").read_text("utf-8")
    assert (
        "If you think this is a mistake, send /appeal to the bot that sent you this link, "
        "in a private chat." in html
    )


# --- 2: a used link --------------------------------------------------------------


async def _precheck(client: httpx.AsyncClient, token: str) -> httpx.Response:
    return await client.post("/api/verify/precheck", json={"token": token, "visitor_id": "v"})


async def test_a_used_link_says_so(
    api_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    token = await create_token(db_session, telegram_user_id=1, channel_id=42)
    row = await db_session.get(VerificationToken, token)
    row.used = True
    await db_session.commit()

    response = await _precheck(api_client, token)

    assert response.status_code == 410
    assert response.json()["detail"]["code"] == "link_used"
    assert response.json()["detail"]["message"] == (
        ("This link was already used. To get a new one, "
        "send /verify to the bot that sent you this link, in a private chat.")
    )


async def test_a_replaced_link_reads_as_expired(
    api_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    first = await create_token(db_session, telegram_user_id=1, channel_id=42)
    await create_token(db_session, telegram_user_id=1, channel_id=42)

    detail = (await _precheck(api_client, first)).json()["detail"]

    assert detail["code"] == "link_expired"
    assert detail["message"] == "This verification link is no longer valid."


# --- 3: oversize requests --------------------------------------------------------


def _key_events(count: int) -> list[dict]:
    """Events shaped like verify.js sends them, with full-length float timings."""
    return [
        {
            "key": "Backspace",
            "down": 123456.70000000298 + i,
            "up": 123556.60000000149 + i,
            "flight": 1234.3999999985099,
        }
        for i in range(count)
    ]


def _real_body(events: int) -> dict:
    return {
        "token": "t" * 43,
        "visitor_id": "a" * 32,
        "request_id": "1700000000000.abcdef",
        "fingerprint_confidence": 0.9949999999999999,
        "device_token": "123e4567-e89b-12d3-a456-426614174000",
        "device_type": "desktop",
        "capture_method": "key_events",
        "typed_text": VERIFICATION_SENTENCE,
        "keystrokes": _key_events(events),
        "wpm": 47,
        "error_count": 12,
        "privacy_accepted": True,
        "env_flags": {
            "webdriver": False,
            "headless_ua": False,
            "plugins_count": 5,
            "languages_count": 2,
            "webgl_renderer": "ANGLE (NVIDIA, NVIDIA GeForce RTX 4090 (0x00002684) "
            "Direct3D11 vs_5_0 ps_5_0, D3D11)",
            "outer_dims_zero": False,
        },
        "challenge_proof": "f" * 64,
    }


def test_the_cap_is_generous_for_a_real_submission() -> None:
    from singulr.middleware.body_limit import MAX_VERIFY_BODY_BYTES

    # Every character of the sentence, plus ten typos put right with Backspace.
    keys = list(VERIFICATION_SENTENCE) + ["Backspace", "x"] * 10
    body = _real_body(len(keys))
    for event, key in zip(body["keystrokes"], keys, strict=True):
        event["key"] = key
    largest = len(json.dumps(body, separators=(",", ":")).encode())
    print(f"largest real body: {largest} bytes, cap: {MAX_VERIFY_BODY_BYTES}")
    assert 4 * largest <= MAX_VERIFY_BODY_BYTES


@pytest.mark.parametrize("path", ["/api/verify/precheck", "/api/verify/submit"])
@pytest.mark.parametrize("chunked", [False, True], ids=["content_length", "chunked"])
async def test_an_oversize_body_is_refused(
    api_client: httpx.AsyncClient, path: str, chunked: bool
) -> None:
    payload = json.dumps({"token": "t", "visitor_id": "v", "junk": "x" * 2_000_000}).encode()

    async def chunks():
        for start in range(0, len(payload), 8192):
            yield payload[start : start + 8192]

    response = await api_client.post(
        path,
        content=chunks() if chunked else payload,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert response.json() == {"detail": "payload_too_large"}


async def test_an_oversize_content_length_is_refused_without_reading() -> None:
    from singulr.middleware.body_limit import VerifyBodyLimitMiddleware

    app, receive, send = AsyncMock(), AsyncMock(), AsyncMock()
    scope = {
        "type": "http",
        "path": "/api/verify/submit",
        "headers": [(b"content-length", b"9999999")],
    }
    await VerifyBodyLimitMiddleware(app)(scope, receive, send)
    receive.assert_not_awaited()
    app.assert_not_awaited()
    assert send.await_args_list[0].args[0]["status"] == 413


@pytest.mark.parametrize(
    "change",
    [
        {"keystrokes": _key_events(10_000)},
        {"typed_text": "x" * 1_000_000},
    ],
    ids=["ten_thousand_events", "megabyte_of_text"],
)
async def test_huge_submissions_are_refused_not_crashed(
    api_client: httpx.AsyncClient, change: dict
) -> None:
    response = await api_client.post("/api/verify/submit", json={**_real_body(3), **change})
    assert 400 <= response.status_code < 500


@pytest.mark.parametrize(
    "change",
    [
        {"token": "t" * 129},
        {"visitor_id": "v" * 129},
        {"request_id": "r" * 129},
        {"challenge_proof": "f" * 129},
        {"env_flags": {"webgl_renderer": "g" * 513}},
        {"keystrokes": [{"key": "k" * 33, "down": 0}]},
        {"keystrokes": [{"key": "k", "down": 0, "extra": ["x"]}]},
        {"keystrokes": [{str(i): 0 for i in range(9)}]},
        {"keystrokes": _key_events(501)},
    ],
)
async def test_every_string_and_list_has_a_maximum(
    api_client: httpx.AsyncClient, change: dict
) -> None:
    response = await api_client.post("/api/verify/submit", json={**_real_body(3), **change})
    assert response.status_code == 422


# --- 4: the rate limit -----------------------------------------------------------


async def test_fifteen_phones_on_one_address_are_not_limited(
    api_client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_verify_limiter()
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: None)
    statuses = []
    for user_id in range(1, 16):
        token = await create_token(db_session, telegram_user_id=user_id, channel_id=42)
        body = {**_real_body(0), "token": token, "visitor_id": f"phone-{user_id}"}
        body["keystrokes"] = [{"key": "a", "down": i * 300, "flight": 100 + i} for i in range(30)]
        # The page asks twice before the form, then submits.
        statuses.append((await _precheck_as(api_client, token, f"phone-{user_id}")).status_code)
        proof = await challenge_proof_for(api_client, token, visitor_id=f"phone-{user_id}")
        response = await api_client.post(
            "/api/verify/submit", json={**body, "challenge_proof": proof}
        )
        statuses.append(response.status_code)
    assert statuses == [200] * 30


async def _precheck_as(client: httpx.AsyncClient, token: str, visitor: str) -> httpx.Response:
    return await client.post(
        "/api/verify/precheck", json={"token": token, "visitor_id": visitor}
    )


@pytest.mark.parametrize("path", ["precheck", "submit"])
async def test_guessing_links_from_one_address_is_limited(
    api_client: httpx.AsyncClient, path: str
) -> None:
    reset_verify_limiter()
    statuses = []
    for guess in range(get_settings().verify_rate_limit_per_minute + 1):
        body = {**_real_body(3), "token": f"guess-{guess}"}
        statuses.append((await api_client.post(f"/api/verify/{path}", json=body)).status_code)
    assert statuses == [410] * (len(statuses) - 1) + [429]


@pytest.mark.parametrize("path", ["precheck", "submit"])
async def test_one_link_is_limited_on_its_own(
    api_client: httpx.AsyncClient, db_session: AsyncSession, path: str
) -> None:
    reset_verify_limiter()
    token = await create_token(db_session, telegram_user_id=1, channel_id=42)
    limit = get_settings().verify_precheck_per_token_per_minute
    body = {**_real_body(3), "token": token, "typed_text": "wrong"}
    statuses = [
        (await api_client.post(f"/api/verify/{path}", json=body)).status_code
        for _ in range(limit + 1)
    ]
    assert statuses[-1] == 429
    assert 429 not in statuses[:-1]


# --- 5: "you are in" only when the person can take part --------------------------


def _stateful_app(before: str, after: str, *, is_member: bool = True, invite: bool = True):
    """A supergroup where approving the request changes the joiner from before to after."""
    state = {"status": before}
    app = MagicMock()
    app.bot.id = 999

    async def member(chat_id, user_id):
        if user_id == 999:
            return SimpleNamespace(status="administrator", can_invite_users=invite)
        status = state["status"]
        return SimpleNamespace(status=status, is_member=is_member and status == "restricted")

    async def approve(**_kwargs):
        state["status"] = after

    app.bot.get_chat_member = AsyncMock(side_effect=member)
    app.bot.approve_chat_join_request = AsyncMock(side_effect=approve)
    app.bot.restrict_chat_member = AsyncMock()
    app.bot.get_chat = AsyncMock(
        return_value=SimpleNamespace(type=ChatType.SUPERGROUP, username=None, title="Harbor")
    )
    app.bot.send_message = AsyncMock()
    return app


async def test_an_unrestricted_member_needs_no_restriction_call() -> None:
    app = _stateful_app("left", "member")
    await grant_access(app, CHANNEL_A, 1)
    app.bot.restrict_chat_member.assert_not_awaited()


async def test_a_restricted_member_is_admitted_as_they_are() -> None:
    app = _stateful_app("left", "restricted")
    await grant_access(app, CHANNEL_A, 1)
    app.bot.restrict_chat_member.assert_not_awaited()


async def test_a_person_not_in_the_chat_after_approval_is_not_admitted() -> None:
    with pytest.raises(BadRequest):
        await grant_access(_stateful_app("left", "left"), CHANNEL_A, 1)


def _dms(app: MagicMock, user_id: int) -> list[str]:
    return [
        c.kwargs["text"]
        for c in app.bot.send_message.await_args_list
        if c.kwargs["chat_id"] == user_id
    ]


async def _auto_admit(app: MagicMock) -> str:
    result = await handlers.apply_verification_decision(
        app, decision="approve", telegram_user_id=1, channel_id=CHANNEL_A
    )
    await drain_alerts()
    return result


async def test_nobody_is_told_you_are_in_before_it_is_sure(db: AsyncSession) -> None:
    app = _stateful_app("left", "member", invite=False)
    app.bot.approve_chat_join_request.side_effect = BadRequest("Not enough rights")

    assert await _auto_admit(app) == "pending"

    early, followup = _dms(app, 1)
    assert early.startswith("You passed the check. I am letting you into Harbor now.")
    assert followup == "I could not let you in yet. The admins have been told and will sort it out."


async def test_the_sure_admission_is_told_while_telegram_still_delivers(
    db: AsyncSession,
) -> None:
    app = _stateful_app("left", "member")
    order = MagicMock()
    order.attach_mock(app.bot.send_message, "send")
    order.attach_mock(app.bot.approve_chat_join_request, "approve")

    assert await _auto_admit(app) == "approve"

    assert [c[0] for c in order.mock_calls][:2] == ["send", "approve"]


async def test_join_request_does_not_restrict(db: AsyncSession) -> None:
    app = _app()
    app.job_queue = None
    app.bot.get_user_profile_photos = AsyncMock(return_value=SimpleNamespace(total_count=1))
    request = MagicMock()
    request.chat.id = CHANNEL_A
    request.chat.type = ChatType.SUPERGROUP
    request.from_user = SimpleNamespace(
        id=1, first_name="J", last_name=None, username=None, language_code="en"
    )
    request.date = datetime.now(UTC)
    update = MagicMock(chat_join_request=request)

    await handlers.on_join_request(update, _context(app))

    app.bot.restrict_chat_member.assert_not_awaited()
    assert _sent(app)[0][0] == 1


# --- 6: the bot is removed -------------------------------------------------------


def _bot_update(chat_id: int, new: str) -> MagicMock:
    update = MagicMock()
    cmu = update.my_chat_member
    cmu.chat.id = chat_id
    cmu.chat.type = "supergroup"
    cmu.chat.title = "Harbor"
    cmu.old_chat_member.status = "administrator"
    cmu.new_chat_member.status = new
    cmu.from_user.id = 5
    return update


@pytest.mark.parametrize("status", ["left", "kicked"])
async def test_removal_tells_only_that_installer_once(db: AsyncSession, status: str) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _channel(CHANNEL_B, ADMIN_B, "Other"))
    app = _app()

    await chat_setup.on_my_chat_member(_bot_update(CHANNEL_A, status), _context(app))
    await chat_setup.on_my_chat_member(_bot_update(CHANNEL_A, status), _context(app))
    await drain_alerts()

    assert _sent(app) == [
        (
            ADMIN_A,
            "I was removed from Harbor. People who ask to join are no longer checked. "
            "Add me back as an administrator to continue.",
        )
    ]


async def test_a_pending_check_ends_when_the_bot_is_gone(db: AsyncSession) -> None:
    app = _app({(CHANNEL_A, test_review_findings.BOT_ID): "kicked"})

    result = await handlers.apply_verification_decision(
        app, decision="approve", telegram_user_id=1, channel_id=CHANNEL_A
    )

    assert result == "unavailable"
    assert _sent(app) == [(1, "Your request to join could not be completed.")]


# --- 7: small leftovers ----------------------------------------------------------


async def test_a_held_person_let_in_through_telegram_is_approved(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    admitted = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.record_admission", admitted)
    await _add(db, _profile(BANNED, status="held"))

    await handlers.on_chat_member(
        _member_update(ChatMemberLeft, ChatMemberMember), _context(_app())
    )

    assert (await db.scalars(select(Profile.status))).all() == ["approved"]
    assert await handlers._held_people([CHANNEL_A]) == []
    admitted.assert_awaited_once()


async def test_a_member_who_leaves_becomes_left(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED), _profile(BANNED, channel_id=CHANNEL_B))

    await handlers.on_chat_member(
        _member_update(ChatMemberMember, ChatMemberLeft), _context(_app())
    )

    rows = (await db.execute(select(Profile.channel_id, Profile.status))).all()
    assert set(rows) == {(CHANNEL_A, "left"), (CHANNEL_B, "approved")}


async def test_approving_a_vanished_request_never_says_they_are_in(
    db: AsyncSession,
) -> None:
    await _add(db, _profile(BANNED, status="held"))
    app = _admin_app()
    app.bot.approve_chat_join_request.side_effect = BadRequest("Hide_requester_missing")
    update, context = _query(f"permit_{CHANNEL_A}_{BANNED}", ADMIN_A, app)

    await handlers.on_callback(update, context)

    # The request is only known to be gone once the approval fails.
    assert [text for chat, text in _sent(app) if chat == BANNED] == [
        "An admin approved your request. I am letting you into Harbor now.",
        "Your request to join is no longer open. Ask to join the chat again.",
    ]


async def test_a_denial_records_the_attempts_own_device(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED))

    await record_ban(
        db,
        telegram_user_id=BANNED,
        channel_id=CHANNEL_A,
        fingerprint_hash=OTHER_FP,
        device_token_hash=OTHER_TOKEN,
        ip_hash=OTHER_IP,
    )

    rows = {(b.fingerprint_hash, b.device_token_hash, b.ip_hash) for b in await _bans(db)}
    assert rows == {(FP, TOKEN, IP), (OTHER_FP, OTHER_TOKEN, OTHER_IP)}


async def test_a_denial_on_the_same_device_model_keeps_the_new_token(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED))

    await record_ban(
        db,
        telegram_user_id=BANNED,
        channel_id=CHANNEL_A,
        fingerprint_hash=FP,
        device_token_hash=OTHER_TOKEN,
        ip_hash=OTHER_IP,
    )

    [ban] = await _bans(db)
    assert (ban.device_token_hash, ban.ip_hash) == (OTHER_TOKEN, OTHER_IP)


async def test_a_member_mention_gets_nothing_and_costs_nothing(
    app_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, calls = await fake.built_app(monkeypatch)
    calls.clear()
    update = fake.command(app, "hi @bot", chat_id=fake.GROUP, user_id=fake.MEMBER)
    data = update.to_dict()
    data["message"]["entities"] = [{"type": "mention", "offset": 3, "length": 4}]
    from telegram import Update

    await app.process_update(Update.de_json(data, app.bot))

    assert [name for name, _ in calls if name != "getChatAdministrators"] == []
    await app.shutdown()


async def test_private_held_serves_an_admin_who_got_a_card(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A))
    other = 4321
    app = _app({(CHANNEL_A, other): "administrator"})
    app.bot.get_chat_administrators = AsyncMock(
        return_value=[SimpleNamespace(user=SimpleNamespace(id=other, is_bot=False))]
    )
    get_settings().admin_ops_chat_id = 0

    await send_to_admins(app, CHANNEL_A, "card")
    await drain_alerts()
    update, context = _private(other, app)
    await handlers.held_command(update, context)

    assert [chat for chat, _ in _sent(app)] == [other]
    assert _answers(update) == ["Nobody is held right now."]
