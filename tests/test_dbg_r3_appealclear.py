"""Round 3 deep debugging: an approved appeal must last, and two follow-ups on lifting bans."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, update

from singulr import db
from singulr.api import admin
from singulr.bot import runtime
from singulr.bot.appeals import on_appeal_callback
from singulr.config import get_settings
from singulr.domain.ban_taxonomy import BanCategory, BanSeverity
from singulr.domain.chain_mapping import channel_id_to_chain
from singulr.models import Ban
from singulr.services import bans
from singulr.services.chain_reconcile import reconcile_chain_writes
from singulr.services.matching import Decision, check_known_bad
from singulr.services.reinstatement import create_appeal, local_unban

CHAT = -1001000000001
TRUSTED = -1002000000002
OTHER_CHAT = -1003000000003
ADMIN = 1
VILLAIN = 4000
USER = 5000
FP = "0x" + "a" * 64
IP = "0x" + "b" * 64
OWN_TOKEN = "0x" + "c" * 64
VILLAIN_TOKEN = "0x" + "d" * 64


@pytest.fixture(autouse=True)
def _chat_settings(monkeypatch):
    monkeypatch.setattr(get_settings(), "channel_id", CHAT)


def _chain() -> MagicMock:
    """A registry that is off: nothing is listed and nothing is written."""
    chain = MagicMock()
    chain.writes_available = False
    chain.is_banned = AsyncMock(return_value=False)
    chain.get_reputation = AsyncMock(return_value={"score": 0, "active_bans": 0})
    chain.get_ban_history = AsyncMock(return_value=[])
    chain.overturn_ban = AsyncMock(return_value=None)
    return chain


async def _ban(
    user: int, token: str, *, fingerprint: str = FP, ip: str = IP, chat: int | None = CHAT
) -> None:
    async with db.SessionLocal() as session:
        await bans.record_ban(
            session,
            telegram_user_id=user,
            channel_id=chat,
            category=BanCategory.SPAM,
            severity=BanSeverity.HIGH,
            fingerprint_hash=fingerprint,
            ip_hash=ip,
            device_token_hash=token,
            device_profile_hash="0x" + "e" * 64,
        )


async def _join(token: str | None, *, fingerprint: str = FP, ip: str = IP, chain=None):
    async with db.SessionLocal() as session:
        return await check_known_bad(
            session,
            chain or _chain(),
            telegram_user_id=USER,
            fingerprint_hash=fingerprint,
            ip_hash=ip,
            device_token_hash=token,
            device_profile_hash="0x" + "e" * 64,
            channel_id=CHAT,
        )


async def _unban_on_appeal() -> None:
    """The person appeals and the chat's admin taps Unban on the card."""
    async with db.SessionLocal() as session:
        ban_id = await session.scalar(
            select(Ban.id).where(Ban.telegram_user_id == USER, Ban.status == "active")
        )
        appeal = await create_appeal(session, telegram_user_id=USER, reason="x", ban_id=ban_id)
    app = MagicMock()
    app.bot = AsyncMock()
    app.bot.get_chat.return_value = SimpleNamespace(title="T", username=None)
    query = MagicMock()
    query.data = f"apl_ok_{CHAT}_{appeal.id}"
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
    await on_appeal_callback(
        SimpleNamespace(callback_query=query), SimpleNamespace(application=app, bot=app.bot)
    )


async def _refused_then_cleared(token: str) -> None:
    """USER is denied for VILLAIN's ban, as the verify page records it, then appeals."""
    await _ban(VILLAIN, VILLAIN_TOKEN)
    assert (await _join(token)).decision == Decision.BLOCK
    await _ban(USER, token)
    await _unban_on_appeal()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token, ip",
    [
        (OWN_TOKEN, IP),  # R3: identical machine on the same network
        (VILLAIN_TOKEN, IP),  # R2: the same browser
        (VILLAIN_TOKEN, "0x" + "9" * 64),  # R2 from another network: R4a is part of it
    ],
)
async def test_approved_appeal_lets_the_same_device_in_with_a_note(app_db, token, ip):
    await _refused_then_cleared(token)

    result = await _join(token, ip=ip)

    assert result.decision == Decision.FLAG, result
    assert "cleared_on_appeal" in result.risk_factors


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [0, None, TRUSTED])
@pytest.mark.parametrize("token", [OWN_TOKEN, VILLAIN_TOKEN])  # R3, R2
async def test_an_appeal_does_not_clear_a_ban_this_chat_did_not_make(
    app_db, monkeypatch, owner, token
):
    monkeypatch.setattr(get_settings(), "trusted_channel_ids", str(TRUSTED))
    await _ban(VILLAIN, VILLAIN_TOKEN, chat=owner)
    assert (await _join(token)).decision == Decision.BLOCK
    await _ban(USER, token)
    await _unban_on_appeal()

    result = await _join(token)

    assert result.decision == Decision.BLOCK, result
    assert "cleared_on_appeal" not in result.risk_factors


def _listed(*chats: int) -> MagicMock:
    """A registry with an active entry for the fingerprint from each of these chats."""
    chain = _chain()
    chain.is_banned = AsyncMock(return_value=True)
    chain.get_reputation = AsyncMock(return_value={"score": 60, "active_bans": len(chats)})
    chain.get_ban_history = AsyncMock(
        return_value=[
            {
                "category": "spam",
                "severity": "high",
                "status": "active",
                "channel_id": channel_id_to_chain(chat),
            }
            for chat in chats
        ]
    )
    return chain


async def _written_to_chain(user: int) -> None:
    async with db.SessionLocal() as session:
        await session.execute(update(Ban).where(Ban.telegram_user_id == user).values(chain_tx="0x1"))
        await session.commit()


@pytest.mark.asyncio
async def test_a_chain_entry_of_the_cleared_ban_does_not_hold(app_db):
    await _refused_then_cleared(OWN_TOKEN)
    await _written_to_chain(VILLAIN)

    result = await _join(OWN_TOKEN, chain=_listed(CHAT))

    assert result.decision == Decision.FLAG, result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "written, chats",
    [
        (False, (OTHER_CHAT,)),  # the cleared ban never reached the registry
        (True, (OTHER_CHAT,)),
        (True, (CHAT, OTHER_CHAT)),
    ],
)
async def test_a_chain_entry_of_another_ban_still_holds(app_db, written, chats):
    await _refused_then_cleared(OWN_TOKEN)
    if written:
        await _written_to_chain(VILLAIN)

    result = await _join(OWN_TOKEN, chain=_listed(*chats))

    assert result.decision == Decision.PENDING, result


@pytest.mark.asyncio
async def test_an_unreadable_chain_history_still_holds(app_db):
    await _refused_then_cleared(OWN_TOKEN)
    await _written_to_chain(VILLAIN)
    chain = _listed(CHAT)
    chain.get_ban_history = AsyncMock(return_value=[])

    assert (await _join(OWN_TOKEN, chain=chain)).decision == Decision.PENDING


@pytest.mark.asyncio
async def test_a_match_that_is_not_r2_or_r3_decides_as_before(app_db):
    await _refused_then_cleared(OWN_TOKEN)

    # Storage cleared and another network: the fingerprint alone (R4a) still holds.
    result = await _join(None, ip="0x" + "9" * 64)

    assert result.decision == Decision.PENDING, result


@pytest.mark.asyncio
async def test_a_ban_the_appeal_was_not_about_still_denies(app_db):
    await _refused_then_cleared(OWN_TOKEN)
    other = "0x" + "7" * 64
    await _ban(VILLAIN + 1, VILLAIN_TOKEN, fingerprint=other)

    result = await _join(OWN_TOKEN, fingerprint=other)

    assert result.decision == Decision.BLOCK, result


@pytest.mark.asyncio
async def test_a_new_ban_of_the_other_account_is_not_covered(app_db):
    await _refused_then_cleared(OWN_TOKEN)
    async with db.SessionLocal() as session:
        await local_unban(session, _chain(), telegram_user_id=VILLAIN)
    await _ban(VILLAIN, VILLAIN_TOKEN)

    assert (await _join(OWN_TOKEN)).decision == Decision.BLOCK


@pytest.mark.asyncio
async def test_the_clearance_ends_when_the_account_is_banned_again(app_db):
    await _refused_then_cleared(OWN_TOKEN)
    await _ban(USER, OWN_TOKEN, fingerprint="0x" + "6" * 64)
    # Lifted through the API, which records no clearance.
    async with db.SessionLocal() as session:
        await local_unban(session, _chain(), telegram_user_id=USER)

    assert (await _join(OWN_TOKEN)).decision == Decision.BLOCK


@pytest.mark.asyncio
async def test_ban_lifted_during_its_first_chain_write_is_overturned(app_db, monkeypatch):
    chain = _chain()
    chain.writes_available = True
    chain.overturn_ban = AsyncMock(return_value="0xbeef")

    async def record(*args, **kwargs):
        async with db.SessionLocal() as other:
            await local_unban(other, chain, telegram_user_id=USER)
        return "0xdead", 0

    chain.record_ban = AsyncMock(side_effect=record)
    monkeypatch.setattr(bans, "_chain", chain)
    monkeypatch.setattr(bans, "should_contribute_to_network", lambda *args: True)

    await _ban(USER, OWN_TOKEN)

    async with db.SessionLocal() as session:
        await reconcile_chain_writes(session, chain)
    chain.overturn_ban.assert_awaited_once_with(FP, 0, CHAT)


async def _operator_rows() -> list[int]:
    """The operator's ban of one account: a row with chat id 0 and one with no chat."""
    async with db.SessionLocal() as session:
        rows = [
            Ban(telegram_user_id=USER, channel_id=chat, fingerprint_hash="0x" + d * 64, reason="x")
            for chat, d in ((0, "1"), (None, "2"))
        ]
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize("by", [0, 1])
async def test_unban_by_id_lifts_both_forms_of_the_operators_ban(app_db, monkeypatch, by):
    ids = await _operator_rows()
    monkeypatch.setattr(runtime, "_application", None)

    async with db.SessionLocal() as session:
        body = await admin.unban_user(admin.UnbanBody(ban_id=ids[by]), None, session)

    async with db.SessionLocal() as session:
        statuses = set(await session.scalars(select(Ban.status)))
    assert statuses == {"overturned"}
    # The record with no chat stands for the primary chat, whichever id was named.
    assert body["telegram_unban_failed"] == [CHAT]
