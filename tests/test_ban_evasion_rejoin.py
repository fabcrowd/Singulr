"""Ban → rejoin journey: admin deny/ban must block the same device."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.bot.handlers import apply_verification_decision, on_callback
from singulr.config import get_settings
from singulr.models import Ban, Profile
from singulr.services.hashing import hash_device_token, hash_fingerprint
from singulr.services.matching import Decision, check_known_bad
from singulr.services.telegram_actions import (
    _humanize_risk_factor,
    format_ban_evasion_body,
)


def _mock_app() -> MagicMock:
    app = MagicMock()
    app.bot.send_message = AsyncMock()
    return app


def _ops_admin_query(data: str) -> MagicMock:
    query = MagicMock()
    query.data = data
    query.answer = AsyncMock()
    query.from_user = MagicMock()
    query.from_user.id = 1
    query.get_bot = MagicMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=MagicMock(status="administrator")
    )
    query.message = MagicMock()
    query.message.reply_text = AsyncMock()
    return query


@pytest.mark.asyncio
async def test_deny_persists_profile_device_hashes_for_rejoin(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deny & Ban must store Profile device hashes so the same browser is blocked."""
    monkeypatch.setenv("CHANNEL_ID", "42")
    get_settings.cache_clear()
    fp = hash_fingerprint("deny-rejoin-visitor")
    token = hash_device_token("deny-rejoin-device-token")
    db_session.add(
        Profile(
            telegram_user_id=8801,
            fingerprint_hash=fp,
            device_token_hash=token,
            ip_hash="ip-deny-rejoin",
            keystroke_profile={"rhythm": [1.0]},
            device_type="mobile",
            channel_id=42,
        )
    )
    await db_session.commit()

    ban_member = AsyncMock()
    notify_denied = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.ban_member", ban_member)
    monkeypatch.setattr("singulr.bot.handlers.notify_user_denied", notify_denied)

    update = MagicMock()
    update.callback_query = _ops_admin_query("deny_42_8801")
    context = MagicMock()
    context.application = _mock_app()

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_callback(update, context)

    ban = await db_session.scalar(select(Ban).where(Ban.telegram_user_id == 8801))
    assert ban is not None
    assert ban.fingerprint_hash == fp
    assert ban.device_token_hash == token
    assert ban.status == "active"

    chain = AsyncMock()
    chain.is_banned = AsyncMock(return_value=False)
    chain.get_reputation = AsyncMock(return_value={"active_bans": 0, "score": 0})
    result = await check_known_bad(
        db_session,
        chain,
        telegram_user_id=8802,
        fingerprint_hash=hash_fingerprint("brand-new-visitor"),
        ip_hash=None,
        channel_id=42,
        device_token_hash=token,
    )
    assert result.decision == Decision.BLOCK
    assert "exact_device_token_match" in result.risk_factors


@pytest.mark.asyncio
async def test_admin_ban_sev_blocks_same_fingerprint_rejoin(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual ban flow stores Profile fingerprint used by matching."""
    from singulr.bot.ban_flow import (
        PENDING_BAN_CATEGORY_KEY,
        PENDING_BAN_USER_KEY,
    )
    from singulr.domain.ban_taxonomy import BanCategory

    monkeypatch.setenv("CHANNEL_ID", "100")
    get_settings.cache_clear()
    fp = hash_fingerprint("ban-sev-visitor")
    token = hash_device_token("ban-sev-token")
    db_session.add(
        Profile(
            telegram_user_id=8901,
            fingerprint_hash=fp,
            device_token_hash=token,
            keystroke_profile={"rhythm": [1.0]},
            device_type="desktop",
            channel_id=100,
        )
    )
    await db_session.commit()

    update = MagicMock()
    update.callback_query = _ops_admin_query("ban_sev_high")
    context = MagicMock()
    context.application = _mock_app()
    context.user_data = {
        PENDING_BAN_USER_KEY: 8901,
        PENDING_BAN_CATEGORY_KEY: BanCategory.SCAM_FRAUD.value,
    }

    ban_member = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.ban_member", ban_member)
    monkeypatch.setattr("singulr.bot.handlers.notify_user_result", notify)

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_callback(update, context)

    ban = await db_session.scalar(select(Ban).where(Ban.telegram_user_id == 8901))
    assert ban is not None
    assert ban.fingerprint_hash == fp
    assert ban.device_token_hash == token

    chain = AsyncMock()
    chain.is_banned = AsyncMock(return_value=False)
    chain.get_reputation = AsyncMock(return_value={"active_bans": 0, "score": 0})
    result = await check_known_bad(
        db_session,
        chain,
        telegram_user_id=8902,
        fingerprint_hash=fp,
        ip_hash=None,
        channel_id=100,
    )
    assert result.decision == Decision.PENDING
    assert "exact_fingerprint_match" in result.risk_factors


@pytest.mark.asyncio
async def test_deny_without_profile_uses_ipsession_fingerprint(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PENDING Deny & Ban must ban the verify-session fingerprint from IPSession."""
    from singulr.models import IPSession

    monkeypatch.setenv("CHANNEL_ID", "42")
    get_settings.cache_clear()
    fp = hash_fingerprint("pending-deny-visitor")
    db_session.add(
        IPSession(
            ip_hash="ip-pending-deny",
            telegram_user_id=8810,
            channel_id=42,
            action="pending",
            fingerprint_hash=fp,
        )
    )
    await db_session.commit()

    ban_member = AsyncMock()
    notify_denied = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.ban_member", ban_member)
    monkeypatch.setattr("singulr.bot.handlers.notify_user_denied", notify_denied)

    update = MagicMock()
    update.callback_query = _ops_admin_query("deny_42_8810")
    context = MagicMock()
    context.application = _mock_app()

    with patch("singulr.bot.handlers.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        await on_callback(update, context)

    ban = await db_session.scalar(select(Ban).where(Ban.telegram_user_id == 8810))
    assert ban is not None
    assert ban.fingerprint_hash == fp

    chain = AsyncMock()
    chain.is_banned = AsyncMock(return_value=False)
    chain.get_reputation = AsyncMock(return_value={"active_bans": 0, "score": 0})
    result = await check_known_bad(
        db_session,
        chain,
        telegram_user_id=8811,
        fingerprint_hash=fp,
        ip_hash=None,
        channel_id=42,
    )
    assert result.decision == Decision.PENDING
    assert "exact_fingerprint_match" in result.risk_factors

    """Auto-BLOCK ops cards must include humanized risk factors."""
    monkeypatch.setenv("ADMIN_OPS_CHAT_ID", "-100888777")
    get_settings.cache_clear()
    app = _mock_app()
    ban_member = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.ban_member", ban_member)
    monkeypatch.setattr("singulr.bot.handlers.notify_user_result", notify)

    await apply_verification_decision(
        app,
        decision="block",
        telegram_user_id=9101,
        channel_id=42,
        reason="Known banned device fingerprint",
        risk_factors=["exact_device_token_match", "evasion_score:72"],
        fingerprint_hash=None,
    )

    app.bot.send_message.assert_awaited()
    text = app.bot.send_message.await_args.kwargs["text"]
    assert "Signals:" in text
    assert "Browser device token matches a banned user" in text
    assert "Ban-evasion evidence score: 72/100" in text


def test_format_ban_evasion_includes_signals() -> None:
    """Ban-evasion body lists humanized signals when factors are present."""
    body = format_ban_evasion_body(
        user_id=1,
        reason="block",
        fingerprint_hash="0x" + "b" * 64,
        risk_factors=["exact_fingerprint_match", "ip_hash_match"],
    )
    assert "Signals:" in body
    assert "Device fingerprint matches a banned user" in body
    assert "IP address matches an active ban" in body


def test_humanize_device_token_and_multi_account_labels() -> None:
    """New device-match factors have dedicated admin labels."""
    assert "device token" in (_humanize_risk_factor("exact_device_token_match") or "").lower()
    assert "another telegram account" in (
        _humanize_risk_factor("multi_account_fingerprint") or ""
    ).lower()
    assert "ip address matches" in (_humanize_risk_factor("ip_hash_match") or "").lower()
