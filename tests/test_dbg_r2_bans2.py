"""Round 2 deep debugging: lifting bans."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from telegram.error import BadRequest

from singulr import db
from singulr.bot import runtime
from singulr.bot.appeals import on_appeal_callback
from singulr.bot.handlers import on_chat_member
from singulr.config import get_settings
from singulr.models import AppealRecord, Ban
from singulr.services.reinstatement import create_appeal, local_unban

CHAT = -1001000000001
OTHER = -1001000000002
ADMIN = 1
USER = 5000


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
    query.from_user = SimpleNamespace(
        id=ADMIN, username=None, first_name="Ada", last_name=None, full_name="Ada"
    )
    query.message.text = "card"
    query.message.reply_text = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="administrator")
    )
    update = SimpleNamespace(callback_query=query)
    context = SimpleNamespace(application=app, bot=app.bot)
    return update, context, query


async def _add_bans(*channel_ids: int | None, status: str = "active") -> list[int]:
    """One ban row per entry, each for another device of the same account."""
    async with db.SessionLocal() as session:
        rows = [
            Ban(
                telegram_user_id=USER,
                channel_id=channel_id,
                fingerprint_hash=f"0x{n:064d}",
                reason="admin_ban",
                status=status,
            )
            for n, channel_id in enumerate(channel_ids)
        ]
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


async def _statuses() -> list[tuple[int | None, str]]:
    async with db.SessionLocal() as session:
        rows = await session.scalars(select(Ban).order_by(Ban.id))
        return [(row.channel_id, row.status) for row in rows]


@pytest.mark.asyncio
async def test_a_telegram_unban_leaves_the_operator_ban(app_db):
    await _add_bans(0, CHAT, None)
    user = SimpleNamespace(id=USER, username=None, first_name="x", last_name=None)
    change = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT),
        from_user=SimpleNamespace(id=ADMIN),
        old_chat_member=SimpleNamespace(status="kicked", user=user, until_date=None),
        new_chat_member=SimpleNamespace(status="left", user=user, until_date=None),
    )
    app = _app()

    await on_chat_member(
        SimpleNamespace(chat_member=change), SimpleNamespace(application=app, bot=app.bot)
    )

    assert await _statuses() == [(0, "active"), (CHAT, "overturned"), (None, "overturned")]


@pytest.mark.asyncio
async def test_unban_by_id_lifts_the_accounts_other_devices_from_that_source(app_db):
    first, _, _ = await _add_bans(CHAT, CHAT, OTHER)
    chain = MagicMock()

    async with db.SessionLocal() as session:
        lifted = await local_unban(session, chain, ban_id=first)

    assert lifted.id == first
    assert await _statuses() == [(CHAT, "overturned"), (CHAT, "overturned"), (OTHER, "active")]


async def _api_unban(api_client, monkeypatch, body: dict) -> dict:
    monkeypatch.setattr(get_settings(), "admin_api_key", "k")
    response = await api_client.post("/api/admin/unban", json=body, headers={"X-Admin-Key": "k"})
    assert response.status_code == 200
    return response.json()


@pytest.mark.asyncio
async def test_api_unban_lifts_the_telegram_ban_in_each_chat(api_client, db_session, monkeypatch):
    third = -1001000000003
    for n, channel_id in enumerate((CHAT, OTHER, third)):
        db_session.add(
            Ban(
                telegram_user_id=USER,
                channel_id=channel_id,
                fingerprint_hash=f"0x{n:064d}",
                reason="admin_ban",
            )
        )
    await db_session.commit()
    calls: list[tuple[int, bool]] = []

    async def unban(*, chat_id, user_id, only_if_banned):
        assert not db_session.in_transaction()
        calls.append((chat_id, only_if_banned))
        if chat_id == OTHER:
            raise BadRequest("Not enough rights")

    app = _app()
    app.bot.unban_chat_member.side_effect = unban
    monkeypatch.setattr(runtime, "_application", app)

    body = await _api_unban(api_client, monkeypatch, {"telegram_user_id": USER})

    assert sorted(calls) == [(third, True), (OTHER, True), (CHAT, True)]
    assert body["telegram_unban_failed"] == [OTHER]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bans", "expected"),
    [
        # The operator's ban still stands, so the chat keeps its Telegram ban.
        ((CHAT, 0), []),
        # The operator's own record made no Telegram ban in any chat.
        ((0,), []),
    ],
    ids=["operator_ban_remains", "operator_record_only"],
)
async def test_api_unban_leaves_telegram_alone(
    api_client, db_session, monkeypatch, bans, expected
):
    rows = [
        Ban(telegram_user_id=USER, channel_id=c, fingerprint_hash="0x" + "1" * 64, reason="x")
        for c in bans
    ]
    db_session.add_all(rows)
    await db_session.commit()
    app = _app()
    monkeypatch.setattr(runtime, "_application", app)

    body = await _api_unban(api_client, monkeypatch, {"ban_id": rows[0].id})

    assert app.bot.unban_chat_member.await_args_list == expected
    assert body["telegram_unban_failed"] == []


@pytest.mark.asyncio
async def test_api_unban_names_the_chat_when_the_bot_is_not_running(
    api_client, db_session, monkeypatch
):
    db_session.add(
        Ban(telegram_user_id=USER, channel_id=OTHER, fingerprint_hash="0x" + "1" * 64, reason="x")
    )
    await db_session.commit()
    monkeypatch.setattr(runtime, "_application", None)

    body = await _api_unban(api_client, monkeypatch, {"telegram_user_id": USER})

    assert body["telegram_unban_failed"] == [OTHER]


@pytest.mark.asyncio
async def test_keep_ban_after_the_ban_was_lifted(app_db):
    [ban_id] = await _add_bans(CHAT, status="overturned")
    async with db.SessionLocal() as session:
        appeal = await create_appeal(session, telegram_user_id=USER, reason="x", ban_id=ban_id)
    app = _app()
    update, context, query = _press(f"apl_no_{CHAT}_{appeal.id}", app)

    await on_appeal_callback(update, context)

    app.bot.send_message.assert_not_awaited()
    query.message.reply_text.assert_awaited_once_with("This ban was already lifted.")
    query.edit_message_text.assert_awaited_once_with("card\n\nThis ban was already lifted.")
    async with db.SessionLocal() as session:
        assert (await session.get(AppealRecord, appeal.id)).status == "approved"
