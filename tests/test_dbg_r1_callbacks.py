"""Round 1 deep debugging: admin buttons, admission confirmation and writing profiles."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from telegram.error import BadRequest, RetryAfter, TimedOut

from singulr import db
from singulr.bot import handlers
from singulr.config import get_settings
from singulr.copy.member import ADMIT_FAILED_DM
from singulr.models import Profile, StylometryProfile
from singulr.services.bans import record_ban
from singulr.services.outbound import sender
from singulr.services.stylometry import extract_features

CHAT = -1001234567890
ADMIN = 1


@pytest.fixture(autouse=True)
def _chat_settings(monkeypatch):
    monkeypatch.setattr(get_settings(), "channel_id", CHAT)


def _app() -> MagicMock:
    app = MagicMock()
    app.bot = AsyncMock()
    app.bot.id = 999
    app.bot_data = {}
    app.job_queue = None
    app.bot.get_chat.return_value = SimpleNamespace(title="T", username=None)
    return app


def _press(data: str, app):
    query = MagicMock()
    query.data = data
    query.answer = AsyncMock()
    query.from_user = SimpleNamespace(id=ADMIN, first_name="Ada", last_name=None, username=None)
    query.message.reply_text = AsyncMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="administrator")
    )
    update = SimpleNamespace(callback_query=query)
    context = SimpleNamespace(application=app, bot=app.bot)
    return update, context, query


async def _add_profile(user_id: int, status: str, fingerprint: str) -> None:
    async with db.SessionLocal() as session:
        session.add(
            Profile(
                telegram_user_id=user_id,
                channel_id=CHAT,
                device_type="desktop",
                keystroke_profile={},
                status=status,
                fingerprint_hash=fingerprint,
            )
        )
        await session.commit()


def _member(status: str):
    user = SimpleNamespace(username="x", first_name="x", last_name=None, language_code=None)
    return SimpleNamespace(status=status, user=user)


@pytest.mark.asyncio
async def test_view_profile_with_a_long_ban_history_still_answers(app_db):
    fingerprint = "f" * 64
    async with db.SessionLocal() as session:
        for n in range(45):
            await record_ban(
                session,
                telegram_user_id=5000 + n,
                channel_id=CHAT,
                reason="admin_ban",
                fingerprint_hash=fingerprint,
                username_snapshot=f"throwaway_account_{n}",
                display_name_snapshot=f"Throwaway Account {n}",
            )
    await _add_profile(5000, "banned", fingerprint)
    app = _app()
    app.bot.get_chat_member.return_value = _member("left")
    update, context, query = _press(f"details_{CHAT}_5000", app)

    await handlers.on_callback(update, context)

    body = query.message.reply_text.await_args.args[0]
    assert len(body) <= 4096
    # The newest bans are the ones listed, and the rest are counted.
    assert "@throwaway_account_44 " in body
    assert "@throwaway_account_0 " not in body
    assert "and 35 more" in body


@pytest.mark.asyncio
async def test_view_profile_cuts_a_reply_that_is_still_too_long(app_db, monkeypatch):
    await _add_profile(5000, "pending", "c" * 64)
    # Counted as Telegram counts: an emoji is two units.
    monkeypatch.setattr(
        handlers, "format_admin_profile_details", AsyncMock(return_value="\U0001F600" * 3000)
    )
    app = _app()
    app.bot.get_chat_member.return_value = _member("left")
    update, context, query = _press(f"details_{CHAT}_5000", app)

    await handlers.on_callback(update, context)

    body = query.message.reply_text.await_args.args[0]
    assert len(body.encode("utf-16-le")) // 2 <= 4096


def _approving_app(read_failures: int, approve_error: Exception | None = None):
    """The approval takes effect; the next ``read_failures`` membership reads time out."""
    app = _app()
    state = {"in": False, "failures": read_failures}

    async def member(*args, **kwargs):
        user_id = kwargs.get("user_id", args[1] if len(args) > 1 else None)
        if user_id == app.bot.id:
            return _member("administrator")
        if state["in"] and state["failures"]:
            state["failures"] -= 1
            raise TimedOut()
        return _member("member" if state["in"] else "left")

    async def approve(**_kwargs):
        state["in"] = True
        if approve_error:
            raise approve_error

    app.bot.get_chat_member.side_effect = member
    app.bot.approve_chat_join_request.side_effect = approve
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read_failures", "approve_error"),
    [(1, None), (2, None), (0, TimedOut())],
    ids=["confirming-read-times-out", "retry-needed", "approve-reply-lost"],
)
async def test_timeout_after_the_approval_still_admits(
    app_db, monkeypatch, read_failures, approve_error
):
    monkeypatch.setattr(handlers, "ADMIT_CHECK_DELAYS", (0, 0), raising=False)
    await _add_profile(77, "approved", "a" * 64)
    app = _approving_app(read_failures, approve_error)

    decision = await handlers.apply_verification_decision(
        app, decision="approve", telegram_user_id=77, channel_id=CHAT
    )
    await sender.drain()

    assert decision == "approve"
    sent = [call.kwargs["text"] for call in app.bot.send_message.await_args_list]
    assert ADMIT_FAILED_DM not in sent
    assert not any("could not let them in" in text for text in sent)


@pytest.mark.asyncio
async def test_approval_that_did_not_happen_still_fails(app_db, monkeypatch):
    monkeypatch.setattr(handlers, "ADMIT_CHECK_DELAYS", (0, 0), raising=False)
    await _add_profile(77, "approved", "a" * 64)
    app = _app()

    async def member(*args, **kwargs):
        user_id = kwargs.get("user_id", args[1] if len(args) > 1 else None)
        return _member("administrator" if user_id == app.bot.id else "left")

    app.bot.get_chat_member.side_effect = member
    app.bot.approve_chat_join_request.side_effect = TimedOut()

    decision = await handlers.apply_verification_decision(
        app, decision="approve", telegram_user_id=77, channel_id=CHAT
    )
    await sender.drain()

    assert decision == "pending"
    sent = [call.kwargs["text"] for call in app.bot.send_message.await_args_list]
    assert ADMIT_FAILED_DM in sent


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["deny_{chat}_88", "ban_sev_high_0_{chat}_88"])
@pytest.mark.parametrize("error", [RetryAfter(30), TimedOut(), BadRequest("nope")])
async def test_failed_confirmation_reply_still_lists_linked_accounts(
    app_db, monkeypatch, data, error
):
    await _add_profile(88, "pending", "b" * 64)
    listed = AsyncMock()
    monkeypatch.setattr(handlers, "notify_linked_accounts", listed)
    app = _app()
    app.bot.get_chat_member.return_value = _member("left")
    update, context, query = _press(data.format(chat=CHAT), app)
    query.message.reply_text.side_effect = error

    await handlers.on_callback(update, context)

    listed.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_refusal_reply_still_leaves_the_person_listed(app_db, monkeypatch):
    await _add_profile(88, "pending", "b" * 64)
    listed = AsyncMock()
    monkeypatch.setattr(handlers, "notify_linked_accounts", listed)
    waiting = AsyncMock()
    monkeypatch.setattr(handlers, "record_waiting", waiting)
    app = _app()
    app.bot.get_chat_member.return_value = _member("left")
    app.bot.ban_chat_member.side_effect = BadRequest("not enough rights")
    update, context, query = _press(f"deny_{CHAT}_88", app)
    query.message.reply_text.side_effect = RetryAfter(30)

    await handlers.on_callback(update, context)

    waiting.assert_awaited_once()
    listed.assert_awaited_once()


@pytest.mark.asyncio
async def test_writing_profile_is_the_average_of_every_message(app_db, monkeypatch):
    monkeypatch.setattr(handlers, "_is_watched_chat", AsyncMock(return_value=True))
    texts = ["This is a fairly long message about the meeting we had on Tuesday evening."] * 10
    texts.append("OK")
    context = MagicMock()
    context.application.bot_data = {}
    for number, text in enumerate(texts, 1):
        update = SimpleNamespace(
            effective_message=SimpleNamespace(text=text, message_id=number),
            effective_user=SimpleNamespace(
                id=42, username="u", first_name="U", last_name=None
            ),
            effective_chat=SimpleNamespace(id=CHAT),
        )
        await handlers.on_channel_message(update, context)

    async with db.SessionLocal() as session:
        row = await session.scalar(select(StylometryProfile))
    features = [extract_features(text) for text in texts]
    assert row.message_count == 11
    for key, value in row.feature_vector.items():
        assert value == pytest.approx(sum(f[key] for f in features) / len(features)), key
