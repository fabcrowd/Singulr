"""Round 4 deep debugging: people who share a machine, and bans left behind."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import select
from telegram.error import TelegramError

from singulr.api import admin
from singulr.bot import chat_setup
from singulr.bot.appeals import NO_BAN_TEXT, appeal_command, on_appeal_callback
from singulr.bot.ban_flow import severity_keyboard
from singulr.bot.handlers import on_callback, on_chat_member
from singulr.config import VERIFICATION_SENTENCE, get_settings
from singulr.db import SessionLocal
from singulr.domain.ban_taxonomy import BanCategory
from singulr.main import app as web
from singulr.models import AppealRecord, Ban, ChatRole, Profile
from singulr.services.bans import record_ban
from singulr.services.reinstatement import create_appeal
from singulr.services.reverification import require_reverification
from singulr.services.tokens import create_token
from singulr.services.verify_session import compute_challenge_proof
from tests.test_dbg_r2_joinflow import CHAT, _bot_app, file_db  # noqa: F401
from tests.verify_helpers import drain_alerts

MEMBER, BANNED, ALICE, BROTHER, OTHER = 5001, 5002, 5003, 5004, 5005


def _keys(seed: int) -> list[dict]:
    """Different people type differently: no copied-sample hold between them."""
    keys, at = [], 0
    for index in range(60):
        at += 100 + ((index * (37 + seed * 12) + seed * 101) % 211)
        keys.append({"key": "abcdefgh"[index % 8], "down": at, "up": at + 60 + index % 40})
    return keys


async def _submit(client, user: int, visitor: str, device: str, seed: int) -> dict:
    async with SessionLocal() as session:
        token = await create_token(
            session,
            user,
            CHAT,
            join_display_name=f"Person {user}",
            join_username=f"person{user}",
            join_has_profile_photo=True,
        )
    pre = (
        await client.post(
            "/api/verify/precheck",
            json={"token": token, "visitor_id": visitor, "device_token": device},
        )
    ).json()
    if not pre.get("allowed"):
        await drain_alerts()
        return {"precheck": pre}
    proof = compute_challenge_proof(pre["challenge_secret"], token=token, visitor_id=visitor)
    response = await client.post(
        "/api/verify/submit",
        json={
            "token": token,
            "visitor_id": visitor,
            "device_token": device,
            "device_type": "desktop",
            "typed_text": VERIFICATION_SENTENCE,
            "keystrokes": _keys(seed),
            "privacy_accepted": True,
            "env_flags": {"plugins_count": 3, "languages_count": 2},
            "challenge_proof": proof,
        },
    )
    await drain_alerts()
    return response.json()


def _client():
    return httpx.AsyncClient(transport=ASGITransport(app=web), base_url="http://t")


@pytest.fixture
def bot(monkeypatch):
    app = _bot_app()
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: app)
    return app


async def _bans(user: int | None = None) -> list[tuple[int, str]]:
    async with SessionLocal() as session:
        rows = (await session.scalars(select(Ban).order_by(Ban.id))).all()
    return [(b.telegram_user_id, b.status) for b in rows if user in (None, b.telegram_user_id)]


async def _status(user: int) -> str:
    async with SessionLocal() as session:
        return await session.scalar(select(Profile.status).where(Profile.telegram_user_id == user))


async def _admin_bans(user: int) -> None:
    async with SessionLocal() as session:
        await record_ban(session, telegram_user_id=user, channel_id=CHAT)


# role-innocent-shared:0


async def _member_and_banned_colleague(client) -> None:
    """Two identical office machines on one address; the second one's user is banned."""
    await _submit(client, MEMBER, "office-pc", "a" * 32, 1)
    await _submit(client, BANNED, "office-pc", "b" * 32, 2)
    assert await _status(MEMBER) == await _status(BANNED) == "approved"
    await _admin_bans(BANNED)


async def test_reverifying_member_is_held_not_banned_for_their_own_machine(file_db, bot) -> None:  # noqa: F811
    async with _client() as client:
        await _member_and_banned_colleague(client)
        async with SessionLocal() as session:
            await require_reverification(session, MEMBER)
        await _submit(client, MEMBER, "office-pc", "a" * 32, 1)

    assert await _bans(MEMBER) == []
    bot.bot.ban_chat_member.assert_not_awaited()


async def test_banned_persons_second_account_on_that_machine_is_denied(file_db, bot) -> None:  # noqa: F811
    async with _client() as client:
        await _submit(client, BANNED, "office-pc", "b" * 32, 2)
        await _admin_bans(BANNED)
        # Storage cleared, so only the fingerprint and address are left.
        answer = await _submit(client, OTHER, "office-pc", "f" * 32, 3)

    assert answer["precheck"]["allowed"] is False
    assert await _bans(OTHER) == [(OTHER, "active")]


# role-innocent-shared:1


async def _relative_tried_during_the_ban(client) -> None:
    await _submit(client, ALICE, "home-pc", "c" * 32, 1)
    await _admin_bans(ALICE)
    refused = await _submit(client, BROTHER, "home-pc", "c" * 32, 2)
    assert refused["precheck"]["allowed"] is False


async def _active_ban_id(user: int) -> int:
    async with SessionLocal() as session:
        return await session.scalar(
            select(Ban.id).where(Ban.telegram_user_id == user, Ban.status == "active")
        )


async def _unban_by_api(app, monkeypatch) -> list[int]:
    monkeypatch.setattr(admin, "get_application", lambda: app)
    ban_id = await _active_ban_id(ALICE)
    async with SessionLocal() as session:
        body = await admin.unban_user(admin.UnbanBody(ban_id=ban_id), None, session)
    return body["telegram_unban_failed"]


async def _unban_in_telegram(app, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "channel_id", CHAT)
    user = SimpleNamespace(id=ALICE, username=None, first_name="x", last_name=None)
    change = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT),
        from_user=SimpleNamespace(id=1),
        old_chat_member=SimpleNamespace(status="kicked", user=user, until_date=None),
        new_chat_member=SimpleNamespace(status="left", user=user, until_date=None),
    )
    await on_chat_member(
        SimpleNamespace(chat_member=change), SimpleNamespace(application=app, bot=app.bot)
    )


async def _unban_on_appeal_card(app, monkeypatch) -> None:
    ban_id = await _active_ban_id(ALICE)
    async with SessionLocal() as session:
        appeal = await create_appeal(session, telegram_user_id=ALICE, reason="x", ban_id=ban_id)
    query = MagicMock()
    query.data = f"apl_ok_{CHAT}_{appeal.id}"
    query.answer = AsyncMock()
    query.from_user = SimpleNamespace(
        id=1, username=None, first_name="Ada", last_name=None, full_name="Ada"
    )
    query.message.text = "card"
    query.message.reply_text = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="administrator")
    )
    await on_appeal_callback(
        SimpleNamespace(callback_query=query), SimpleNamespace(application=app, bot=app.bot)
    )


@pytest.mark.parametrize("unban", [_unban_by_api, _unban_in_telegram, _unban_on_appeal_card])
async def test_lifting_a_ban_lifts_the_refusal_it_caused(file_db, bot, monkeypatch, unban) -> None:  # noqa: F811
    bot.bot.unban_chat_member = AsyncMock()
    async with _client() as client:
        await _relative_tried_during_the_ban(client)
        await unban(bot, monkeypatch)
        assert await _bans() == [(ALICE, "overturned"), (BROTHER, "overturned")]
        answer = await _submit(client, ALICE, "home-pc", "c" * 32, 1)

    assert answer.get("precheck", {}).get("allowed", True)
    assert await _bans(ALICE) == [(ALICE, "overturned")]
    assert BROTHER in [c.kwargs["user_id"] for c in bot.bot.unban_chat_member.await_args_list]


async def _tap(app, data: str) -> list[str]:
    """An admin taps a button; returns what the bot replied."""
    query = MagicMock()
    query.data = data
    query.answer = AsyncMock()
    query.from_user = SimpleNamespace(
        id=1, username=None, first_name="Ada", last_name=None, full_name="Ada"
    )
    query.message.reply_text = AsyncMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="administrator")
    )
    await on_callback(
        SimpleNamespace(callback_query=query), SimpleNamespace(application=app, bot=app.bot)
    )
    return [c.args[0] for c in query.message.reply_text.await_args_list]


@pytest.mark.parametrize(
    "data",
    [f"deny_{CHAT}_{BROTHER}", f"ban_{CHAT}_{BROTHER}", "severity"],
    ids=["deny and ban", "ban", "severity step"],
)
async def test_a_refusal_an_admin_confirmed_stays(file_db, bot, monkeypatch, data) -> None:  # noqa: F811
    bot.bot.unban_chat_member = AsyncMock()
    async with _client() as client:
        await _relative_tried_during_the_ban(client)
    # The refusal removed them, so Telegram lists them as banned.
    bot.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="kicked"))
    severity = severity_keyboard(BanCategory.SPAM, CHAT, BROTHER).inline_keyboard[0][0]

    replies = await _tap(bot, severity.callback_data if data == "severity" else data)
    assert not any("Already done" in reply for reply in replies)
    if data.startswith("ban_"):
        # The Ban button only asks for the category; the severity step records.
        await _tap(bot, severity.callback_data)
    async with SessionLocal() as session:
        confirmed = await session.scalar(select(Ban).where(Ban.telegram_user_id == BROTHER))
    assert confirmed.reason in ("admin_ban", "admin_deny")
    if data != f"deny_{CHAT}_{BROTHER}":
        assert confirmed.severity == severity.callback_data.split("_")[2]
    # Once it is the admin's ban, a second tap has nothing to do.
    assert "Already done" in (await _tap(bot, f"deny_{CHAT}_{BROTHER}"))[0]

    await _unban_by_api(bot, monkeypatch)

    assert set(await _bans(BROTHER)) == {(BROTHER, "active")}
    assert await _bans(ALICE) == [(ALICE, "overturned")]


async def test_a_refusal_with_another_banned_account_behind_it_stays(file_db, bot, monkeypatch) -> None:  # noqa: F811
    bot.bot.unban_chat_member = AsyncMock()
    async with _client() as client:
        await _submit(client, OTHER, "home-pc", "c" * 32, 3)
        await _admin_bans(OTHER)
        await _submit(client, ALICE, "other-pc", "d" * 32, 1)
        await _admin_bans(ALICE)
        async with SessionLocal() as session:
            await record_ban(
                session,
                telegram_user_id=ALICE,
                channel_id=CHAT,
                fingerprint_hash="0x" + "1" * 64,
                device_token_hash=(
                    await session.scalar(
                        select(Ban.device_token_hash).where(Ban.telegram_user_id == OTHER)
                    )
                ),
            )
        await _submit(client, BROTHER, "home-pc", "c" * 32, 2)

    await _unban_by_api(bot, monkeypatch)

    assert await _bans(BROTHER) == [(BROTHER, "active")]


async def test_a_refusal_stays_when_telegram_refuses_the_unban(file_db, bot, monkeypatch) -> None:  # noqa: F811
    async def refuse(chat_id, user_id, **kwargs):
        if user_id == BROTHER:
            raise TelegramError("not enough rights")

    bot.bot.unban_chat_member = AsyncMock(side_effect=refuse)
    async with _client() as client:
        await _relative_tried_during_the_ban(client)

    failed = await _unban_by_api(bot, monkeypatch)

    assert failed == [CHAT]
    assert await _bans() == [(ALICE, "overturned"), (BROTHER, "active")]


@pytest.mark.parametrize("unban", [_unban_in_telegram, _unban_on_appeal_card])
async def test_admins_are_told_when_the_refusal_could_not_be_lifted(
    file_db, bot, monkeypatch, unban  # noqa: F811
) -> None:
    async def refuse(chat_id, user_id, **kwargs):
        if user_id == BROTHER:
            raise TelegramError("not enough rights")

    bot.bot.unban_chat_member = AsyncMock(side_effect=refuse)
    alerts = AsyncMock()
    async with _client() as client:
        await _relative_tried_during_the_ban(client)
    monkeypatch.setattr("singulr.services.telegram_actions.log_to_ops_channel", alerts)

    await unban(bot, monkeypatch)

    told = [c for c in alerts.await_args_list if c.args[1] == "UNBAN_FAILED"]
    assert [c.kwargs["channel_id"] for c in told] == [CHAT]
    assert str(BROTHER) in told[0].kwargs["body"]


# role-rival-admin:1

GONE = -1002000000002


async def _appeal(user: int) -> str:
    message = MagicMock()
    message.reply_text = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(
            id=user, username=None, first_name="Al", last_name=None, full_name="Al"
        ),
        effective_chat=SimpleNamespace(type="private"),
        message=message,
    )
    await appeal_command(update, MagicMock())
    return message.reply_text.await_args.args[0]


async def _ban_then_leave(monkeypatch, *, shared: bool) -> None:
    monkeypatch.setattr(get_settings(), "channel_id", CHAT)
    async with SessionLocal() as session:
        session.add(ChatRole(chat_id=CHAT, role="channel", title="A", assigned_by=1))
        session.add(ChatRole(chat_id=GONE, role="channel", title="B", assigned_by=2))
        session.add(
            Ban(
                telegram_user_id=ALICE,
                fingerprint_hash="0x" + "2" * 64,
                reason="admin_ban",
                channel_id=GONE,
                shared=shared,
            )
        )
        await session.commit()
    await chat_setup.purge_install_on_bot_departure(GONE)


async def _appeals() -> int:
    async with SessionLocal() as session:
        return len((await session.scalars(select(AppealRecord))).all())


async def test_appeal_about_a_departed_communitys_ban_goes_to_the_operator(file_db, monkeypatch) -> None:  # noqa: F811
    await _ban_then_leave(monkeypatch, shared=True)

    first = await _appeal(ALICE)
    second = await _appeal(ALICE)

    assert "I saved your request" in first
    assert "no longer uses this bot" in first
    assert "already has your request" in second
    assert await _appeals() == 1


async def test_a_departed_communitys_private_ban_is_no_ban(file_db, monkeypatch) -> None:  # noqa: F811
    await _ban_then_leave(monkeypatch, shared=False)

    assert await _appeal(ALICE) == NO_BAN_TEXT
    assert await _appeals() == 0


@pytest.mark.parametrize("shared", [True, False], ids=["shared", "unshared"])
async def test_appeal_about_a_departed_trusted_chats_ban_goes_to_the_operator(
    file_db, monkeypatch, shared  # noqa: F811
) -> None:
    monkeypatch.setattr(get_settings(), "trusted_channel_ids", str(GONE))
    await _ban_then_leave(monkeypatch, shared=shared)
    cards = AsyncMock()
    monkeypatch.setattr("singulr.bot.appeals.log_to_ops_channel", cards)

    reply = await _appeal(ALICE)

    assert "I saved your request" in reply
    assert "no longer uses this bot" in reply
    cards.assert_not_awaited()
