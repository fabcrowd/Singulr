"""Five small leftovers: timeout message, link wait, rights text, approve reply, appeals."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram.error import BadRequest, Forbidden, NetworkError

from singulr.bot import handlers
from singulr.bot.install_help import rights_text
from singulr.models import AppealRecord
from singulr.services import retention, waiting
from singulr.services.bans import record_ban
from singulr.services.reinstatement import local_unban
from tests import test_review_findings
from tests.test_ban_scoping import BANNED, CHANNEL_A, _add, _bans, _profile, _SessionContext
from tests.test_e2e_findings import _appeal, _banned_in_a, _cards, _private
from tests.test_review_findings import ADMIN_A, _app, _channel, _sent
from tests.test_waiting import (
    JOINER,
    _admin_app,
    _join_request,
    _no_dm,
    _press,
    _rows,
    _wait_row,
)
from tests.verify_helpers import drain_alerts

db = test_review_findings.db


# --- 1: "timed out" is said once ------------------------------------------------


@pytest.mark.parametrize(
    ("decline", "told"),
    [(NetworkError("down"), 0), (None, 1), (BadRequest("Hide_requester_missing"), 1)],
    ids=["failing", "declined", "gone"],
)
async def test_timed_out_is_said_only_once_the_request_is_closed(
    db: AsyncSession, decline: Exception | None, told: int
) -> None:
    await _wait_row(db, created_at=datetime.now(UTC) - timedelta(days=15))
    app = _admin_app()
    app.bot.get_chat.return_value = SimpleNamespace(title="Harbor")
    app.bot.decline_chat_join_request.side_effect = decline

    await retention.close_old_requests(app, lambda: _SessionContext(db))

    text = "Your request to join Harbor timed out. Ask to join again to get a new link."
    assert _sent(app) == [(JOINER, text)] * told


# --- 2: a link from /start ends the "no link" wait -------------------------------


@pytest.mark.parametrize("delivered", [True, False])
async def test_a_link_from_start_ends_the_link_wait(db: AsyncSession, delivered: bool) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A))
    app = _admin_app()
    _no_dm(app)
    await handlers.on_join_request(*_join_request(app))
    await drain_alerts()
    [row] = await _rows(db)
    assert row.kind == waiting.LINK_NOT_SENT
    update, context = _private(JOINER, app)
    if not delivered:
        update.message.reply_text.side_effect = Forbidden("blocked")

    if delivered:
        await handlers.start_command(update, context)
    else:
        with pytest.raises(Forbidden):
            await handlers.start_command(update, context)

    assert "/verify?token=" in update.message.reply_text.await_args.args[0]
    kind = waiting.LINK_SENT if delivered else waiting.LINK_NOT_SENT
    assert [row.kind for row in await _rows(db)] == [kind]


# --- 3: the rights text ----------------------------------------------------------


def test_only_ban_users_missing_says_what_still_works() -> None:
    text = rights_text("Harbor", ["Ban Users"])

    assert text.splitlines()[1] == "Without this I can check new members but cannot ban anyone."


@pytest.mark.parametrize(
    "missing", [["Invite Users via Link"], ["Invite Users via Link", "Ban Users"]]
)
def test_invite_users_missing_says_members_cannot_be_checked(missing: list[str]) -> None:
    text = rights_text("Harbor", missing)

    assert text.splitlines()[1] == "Without this I cannot check new members."


# --- 4: the reply after Approve --------------------------------------------------


async def test_the_approve_reply_names_the_chat(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handlers, "grant_access", AsyncMock())
    await _wait_row(db)
    app = _admin_app()
    app.bot.get_chat.return_value = SimpleNamespace(title="Harbor")

    replies = await _press(f"letin_{CHANNEL_A}_{JOINER}", app)

    assert replies == ["Approved. They are in Harbor."]


# --- 5: the appeal limit is per ban ----------------------------------------------


async def _ban_again(db: AsyncSession, channel_id: int) -> None:
    """Age the appeal made so far, lift the ban and make it again."""
    [appeal] = (await db.scalars(select(AppealRecord))).all()
    appeal.created_at = datetime.now(UTC) - timedelta(days=1)
    await db.commit()
    for ban in await _bans(db):
        await local_unban(db, AsyncMock(), ban_id=ban.id)
    await record_ban(db, telegram_user_id=BANNED, channel_id=channel_id)


async def test_an_appeal_about_an_old_ban_does_not_block_the_new_one(db: AsyncSession) -> None:
    app, _ = await _banned_in_a(db)
    await _ban_again(db, CHANNEL_A)

    assert await _appeal(app) == [
        "Your request was sent to the admins of Harbor. You will hear from me when they decide."
    ]
    assert len(_cards(app)) == 2
    [limited] = await _appeal(app)
    assert limited.startswith("The admins already have your request.")


async def test_the_operator_limit_is_per_ban_too(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED))
    await record_ban(db, telegram_user_id=BANNED, channel_id=0)
    app = _app()
    await _appeal(app)
    await _ban_again(db, 0)

    [answer] = await _appeal(app)

    assert "I saved your request for them." in answer
    assert len((await db.scalars(select(AppealRecord))).all()) == 2
