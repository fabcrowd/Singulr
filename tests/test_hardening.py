"""Hardening tests for token claim and admin callbacks."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.bot.handlers import on_callback
from singulr.config import get_settings
from singulr.domain.ban_taxonomy import BanCategory, BanSeverity
from singulr.models import Ban, Profile
from singulr.services.tokens import claim_verification_token, create_token, validate_token
from tests.verify_helpers import drain_alerts


def _admin_query(data: str, *, clicker_id: int = 5) -> MagicMock:
    """Callback query whose sender is an admin of whatever channel is checked."""
    query = MagicMock()
    query.data = data
    query.answer = AsyncMock()
    query.from_user = MagicMock()
    query.from_user.id = clicker_id
    query.get_bot = MagicMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=MagicMock(status="administrator")
    )
    query.message = MagicMock()
    query.message.reply_text = AsyncMock()
    return query


@pytest.mark.asyncio
async def test_claim_token_prevents_second_submit(db_session: AsyncSession) -> None:
    """Atomic claim allows only one consume per verification token."""
    token = await create_token(db_session, telegram_user_id=9100, channel_id=42)
    first = await claim_verification_token(db_session, token)
    assert first is not None
    second = await claim_verification_token(db_session, token)
    assert second is None
    assert await validate_token(db_session, token) is None


@pytest.mark.asyncio
async def test_permit_callback_rejects_non_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-admin cannot permit a pending user via callback."""
    query = MagicMock()
    query.data = "permit_42_701"
    query.answer = AsyncMock()
    query.from_user = MagicMock()
    query.from_user.id = 999
    query.get_bot = MagicMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=MagicMock(status="member")
    )
    query.message = MagicMock()
    query.message.reply_text = AsyncMock()
    update = MagicMock()
    update.callback_query = query
    context = MagicMock()
    context.application = MagicMock()

    grant = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.grant_access", grant)
    await on_callback(update, context)

    grant.assert_not_awaited()
    query.message.reply_text.assert_awaited_once()
    assert "administrator" in query.message.reply_text.await_args.args[0].lower()


@pytest.fixture
def known_person(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests have no database: the chat has a record of whoever is pressed on."""
    monkeypatch.setattr("singulr.bot.handlers.is_known_in_chat", AsyncMock(return_value=True))


@pytest.mark.usefixtures("app_db")
@pytest.mark.asyncio
async def test_approve_callback_grants_into_alert_channel(monkeypatch: pytest.MonkeyPatch, known_person: None) -> None:
    """F1: Approve acts on the channel encoded in the alert, not the global channel."""
    monkeypatch.setenv("CHANNEL_ID", "100")
    get_settings.cache_clear()
    grant = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.grant_access", grant)
    monkeypatch.setattr("singulr.bot.handlers.notify_user_result", notify)
    monkeypatch.setattr("singulr.bot.handlers.notify_letting_in", AsyncMock())

    query = _admin_query("approve_-1005_701")
    update = MagicMock()
    update.callback_query = query
    context = MagicMock()
    context.application = MagicMock()

    await on_callback(update, context)

    grant.assert_awaited_once_with(context.application, -1005, 701)
    # Authorization was checked against the alert's channel, not settings.channel_id (100).
    query.get_bot.return_value.get_chat_member.assert_awaited_with(-1005, 5)


@pytest.mark.asyncio
async def test_ban_flow_bans_in_alert_channel(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1: the multi-step ban flow bans in the alert's channel, not the global one."""
    monkeypatch.setenv("CHANNEL_ID", "100")
    get_settings.cache_clear()
    db_session.add(
        Profile(
            telegram_user_id=9001,
            channel_id=-1005,
            fingerprint_hash="0x" + "9" * 64,
            keystroke_profile={"rhythm": [1.0]},
            device_type="desktop",
        )
    )
    await db_session.commit()

    ban_member = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.ban_member", ban_member)
    monkeypatch.setattr("singulr.bot.handlers.notify_user_result", notify)

    context = MagicMock()
    context.application = MagicMock()
    context.user_data = {}

    start = MagicMock()
    start.callback_query = _admin_query("ban_-1005_9001")
    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_callback(start, context)

    category = MagicMock()
    category.callback_query = _admin_query("ban_cat_scam_fraud_-1005_9001")
    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_callback(category, context)

    scam = list(BanCategory).index(BanCategory.SCAM_FRAUD)
    severity = MagicMock()
    severity.callback_query = _admin_query(f"ban_sev_high_{scam}_-1005_9001")
    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_callback(severity, context)

    ban_member.assert_awaited_once_with(context.application, -1005, 9001)
    ban = await db_session.scalar(select(Ban).where(Ban.telegram_user_id == 9001))
    assert ban is not None
    assert ban.severity == BanSeverity.HIGH.value
    assert ban.channel_id == -1005


@pytest.mark.asyncio
async def test_log_channel_buttons_encode_tenant_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F1: ELEVATED_RISK approve/ban buttons carry the channel so review is per-tenant."""
    from singulr.services.telegram_actions import log_to_channel

    monkeypatch.setenv("CHANNEL_ID", "-1005")
    monkeypatch.setenv("LOG_CHANNEL_ID", "-901")
    get_settings.cache_clear()
    app = MagicMock()
    app.bot.send_message = AsyncMock()

    with patch(
        "singulr.bot.chat_setup.get_log_chat_for_channel",
        new_callable=AsyncMock,
        return_value=None,
    ):
        await log_to_channel(
            app, "ELEVATED_RISK", channel_id=-1005, user_id=701, reason="hold"
        )

    await drain_alerts()
    markup = app.bot.send_message.await_args.kwargs["reply_markup"]
    callbacks = {btn.callback_data for row in markup.inline_keyboard for btn in row}
    assert callbacks == {"approve_-1005_701", "ban_-1005_701"}


@pytest.mark.asyncio
async def test_approve_callback_rejects_non_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-admin cannot approve via legacy approve_ callback."""
    query = MagicMock()
    query.data = "approve_701"
    query.answer = AsyncMock()
    query.from_user = MagicMock()
    query.from_user.id = 999
    query.get_bot = MagicMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=MagicMock(status="member")
    )
    query.message = MagicMock()
    query.message.reply_text = AsyncMock()
    update = MagicMock()
    update.callback_query = query
    context = MagicMock()
    context.application = MagicMock()

    grant = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.grant_access", grant)
    await on_callback(update, context)

    grant.assert_not_awaited()
    query.message.reply_text.assert_awaited_once()
