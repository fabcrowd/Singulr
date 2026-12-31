"""An unban of a trusted chat's or the operator's ban lifts the refusals it caused, by any path.

The appeal path is already pinned by `tests/test_dbg_r1_misc.py`
(`test_a_trusted_chats_appeal_also_lifts_the_refusals_it_caused` and its neighbors).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from telegram.error import BadRequest

from singulr import db
from singulr.api import admin
from singulr.bot import handlers, runtime
from singulr.config import get_settings
from singulr.domain.ban_taxonomy import EXISTING_BAN_REASON
from singulr.models import Ban, ChatRole
from singulr.services.action_log import Action

CHAT = -1001000000001  # a chat like any other
TRUSTED = -1002000000002
SECOND = -1003000000003  # trusted as well, where a test says so
ADMIN = 1
USER = 5000


@pytest.fixture(autouse=True)
def _chat_settings(monkeypatch):
    monkeypatch.setattr(get_settings(), "channel_id", CHAT)
    monkeypatch.setattr(get_settings(), "trusted_channel_ids", f"{TRUSTED},{SECOND}")


@pytest.fixture
def actions(monkeypatch) -> list[tuple[str, int]]:
    """The action log rows written, as (action, chat)."""
    rows: list[tuple[str, int]] = []

    async def record(action, *, channel_id, **kwargs):
        rows.append((action, channel_id))

    monkeypatch.setattr(handlers, "record_action", record)
    monkeypatch.setattr(admin, "record_action", record)
    return rows


@pytest.fixture
def alerts(monkeypatch) -> AsyncMock:
    alert = AsyncMock()
    monkeypatch.setattr(handlers, "alert_failed_unbans", alert)
    return alert


def _app(refusing: int | None = None) -> MagicMock:
    """A running bot; Telegram refuses the unban in the chat `refusing`."""
    app = MagicMock()
    app.bot = AsyncMock()
    app.bot.id = 999
    app.bot_data = {}
    app.job_queue = None
    app.bot.get_chat.return_value = SimpleNamespace(title="T", username=None)

    async def unban(*, chat_id, **kwargs):
        if chat_id == refusing:
            raise BadRequest("Not enough rights")

    app.bot.unban_chat_member.side_effect = unban
    return app


def _unbanned_in(app) -> list[int]:
    return [call.kwargs["chat_id"] for call in app.bot.unban_chat_member.await_args_list]


async def _bans(*rows: tuple[int, str]) -> list[int]:
    """One active ban of USER per (chat, reason), and the three chats as set up."""
    async with db.SessionLocal() as session:
        for chat_id in (CHAT, TRUSTED, SECOND):
            session.add(ChatRole(chat_id=chat_id, role="channel", title="T", assigned_by=ADMIN))
        bans = [
            Ban(
                telegram_user_id=USER,
                channel_id=chat_id,
                fingerprint_hash=f"0x{n:064d}",
                reason=reason,
            )
            for n, (chat_id, reason) in enumerate(rows)
        ]
        session.add_all(bans)
        await session.commit()
        return [ban.id for ban in bans]


async def _still_banning() -> set[int]:
    async with db.SessionLocal() as session:
        return set(await session.scalars(select(Ban.channel_id).where(Ban.status == "active")))


async def _unban_in_telegram(chat_id: int, app) -> None:
    user = SimpleNamespace(id=USER, username=None, first_name="x", last_name=None)
    change = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(
            id=ADMIN, username=None, first_name="Ada", last_name=None, full_name="Ada"
        ),
        old_chat_member=SimpleNamespace(status="kicked", user=user, until_date=None),
        new_chat_member=SimpleNamespace(status="left", user=user, until_date=None),
    )
    await handlers.on_chat_member(
        SimpleNamespace(chat_member=change), SimpleNamespace(application=app, bot=app.bot)
    )


async def _unban_by_api(ban_id: int, app, monkeypatch) -> dict:
    monkeypatch.setattr(runtime, "_application", app)
    async with db.SessionLocal() as session:
        return await admin.unban_user(admin.UnbanBody(ban_id=ban_id), None, session)


async def test_a_telegram_list_unban_lifts_the_refusals_elsewhere(app_db, actions, alerts):
    await _bans((TRUSTED, "spam"), (CHAT, EXISTING_BAN_REASON))
    app = _app()

    await _unban_in_telegram(TRUSTED, app)

    assert await _still_banning() == set()
    assert _unbanned_in(app) == [CHAT]
    assert actions.count((Action.UNBANNED, CHAT)) == 1
    assert alerts.await_args.args[1] == {}


@pytest.mark.parametrize("source", [TRUSTED, 0], ids=["trusted_chat", "operator"])
async def test_an_api_unban_by_id_lifts_the_refusals_elsewhere(
    app_db, actions, monkeypatch, source
):
    ban_id, _ = await _bans((source, "spam"), (CHAT, EXISTING_BAN_REASON))
    app = _app()

    body = await _unban_by_api(ban_id, app, monkeypatch)

    assert await _still_banning() == set()
    assert CHAT in _unbanned_in(app)
    assert body["telegram_unban_failed"] == []
    # One action log row for the other chat, not one for each path that saw it lifted.
    assert actions.count((Action.UNBANNED, CHAT)) == 1


@pytest.mark.parametrize("other", [0, SECOND], ids=["operator", "second_trusted_chat"])
@pytest.mark.parametrize("path", ["telegram", "api"])
async def test_nothing_more_is_lifted_while_another_such_ban_stands(
    app_db, actions, alerts, monkeypatch, path, other
):
    ban_id, _, _ = await _bans((TRUSTED, "spam"), (CHAT, EXISTING_BAN_REASON), (other, "spam"))
    app = _app()

    if path == "telegram":
        await _unban_in_telegram(TRUSTED, app)
    else:
        await _unban_by_api(ban_id, app, monkeypatch)

    assert await _still_banning() == {CHAT, other}
    assert CHAT not in _unbanned_in(app)


@pytest.mark.parametrize("path", ["telegram", "api"])
async def test_a_chats_own_ban_stays(app_db, actions, alerts, monkeypatch, path):
    ban_id, _, _ = await _bans((TRUSTED, "spam"), (CHAT, EXISTING_BAN_REASON), (CHAT, "spam"))
    app = _app()

    if path == "telegram":
        await _unban_in_telegram(TRUSTED, app)
    else:
        await _unban_by_api(ban_id, app, monkeypatch)

    assert await _still_banning() == {CHAT}
    assert CHAT not in _unbanned_in(app)


@pytest.mark.parametrize("path", ["telegram", "api"])
async def test_an_unban_by_another_chat_lifts_nothing_elsewhere(
    app_db, actions, alerts, monkeypatch, path
):
    monkeypatch.setattr(get_settings(), "trusted_channel_ids", "")
    ban_id, _ = await _bans((TRUSTED, "spam"), (CHAT, EXISTING_BAN_REASON))
    app = _app()

    if path == "telegram":
        await _unban_in_telegram(TRUSTED, app)
    else:
        await _unban_by_api(ban_id, app, monkeypatch)

    assert await _still_banning() == {CHAT}
    assert CHAT not in _unbanned_in(app)


async def test_a_refused_unban_keeps_the_record_and_alerts(app_db, actions, alerts):
    await _bans((TRUSTED, "spam"), (CHAT, EXISTING_BAN_REASON))

    await _unban_in_telegram(TRUSTED, _app(refusing=CHAT))

    assert await _still_banning() == {CHAT}
    assert alerts.await_args.args[1] == {CHAT: [USER]}


async def test_a_refused_unban_keeps_the_record_and_is_in_the_api_answer(
    app_db, actions, monkeypatch
):
    ban_id, _ = await _bans((TRUSTED, "spam"), (CHAT, EXISTING_BAN_REASON))

    body = await _unban_by_api(ban_id, _app(refusing=CHAT), monkeypatch)

    assert await _still_banning() == {CHAT}
    assert body["telegram_unban_failed"] == [CHAT]


async def test_the_record_stays_when_the_bot_is_not_running(app_db, actions, monkeypatch):
    ban_id, _ = await _bans((0, "spam"), (CHAT, EXISTING_BAN_REASON))

    body = await _unban_by_api(ban_id, None, monkeypatch)

    assert await _still_banning() == {CHAT}
    assert body["telegram_unban_failed"] == [CHAT]
