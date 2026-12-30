"""Tests for /security setup wizard."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import Chat, Message, Update, User
from telegram.constants import ChatType

from singulr.bot import security_wizard
from singulr.bot.security_wizard import (
    WIZARD_CHANNEL_KEY,
    WIZARD_EVASION_KEY,
    WIZARD_INSTANT_BAN_KEY,
    WIZARD_NET_CATEGORIES_KEY,
    WIZARD_NETWORK_MODE_KEY,
    WIZARD_OPS_KEY,
    WIZARD_PRESET_KEY,
    WIZARD_SOCIAL_EXTERNAL_KEY,
    WIZARD_SOCIAL_PROFILING_KEY,
    WIZARD_AUTOMATION_MODE_KEY,
    WIZARD_AI_THRESHOLD_KEY,
    WizardState,
    automation_selected,
    confirm_selected,
    network_mode_selected,
    preset_selected,
    security_command,
    security_cancel,
    social_selected,
)
from singulr.config import get_settings
from singulr.models import ChannelSecuritySettings
from singulr.services.channel_policy import (
    format_policy_summary,
    resolve_wizard_thresholds,
    upsert_channel_security_settings,
)


@pytest.fixture(autouse=True)
def _wizard_channel_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Callback handlers require channel admin unless a test overrides this."""
    monkeypatch.setattr(
        "singulr.bot.security_wizard.is_channel_admin",
        AsyncMock(return_value=True),
    )


def _private_update(*, user_id: int = 4242) -> MagicMock:
    """Build a private-chat update with a mock message."""
    update = MagicMock()
    update.effective_user = User(id=user_id, is_bot=False, first_name="Admin")
    update.effective_chat = Chat(id=user_id, type=ChatType.PRIVATE)
    update.message = MagicMock()
    update.message.reply_text = AsyncMock()
    return update


def _callback_update(data: str, *, user_id: int = 4242) -> Update:
    """Build an update with callback_query."""
    user = User(id=user_id, is_bot=False, first_name="Admin")
    chat = Chat(id=user_id, type=ChatType.PRIVATE)
    query = MagicMock()
    query.data = data
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.from_user = user
    query.message = Message(message_id=2, date=MagicMock(), chat=chat)
    update = Update(update_id=2, callback_query=query)
    return update


@pytest.mark.asyncio
async def test_security_rejects_non_private_chat() -> None:
    """Wizard only runs in a private DM."""
    update = MagicMock()
    update.effective_chat = Chat(id=-100, type=ChatType.CHANNEL)
    update.message = MagicMock()
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.user_data = {}

    result = await security_command(update, context)

    assert result == -1
    update.message.reply_text.assert_awaited_once()
    assert "private" in update.message.reply_text.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_security_rejects_non_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-admins cannot start the wizard."""
    monkeypatch.setenv("CHANNEL_ID", "100")
    get_settings.cache_clear()
    update = _private_update()
    context = MagicMock()
    context.user_data = {}

    with patch("singulr.bot.security_wizard.is_channel_admin", new_callable=AsyncMock, return_value=False):
        result = await security_command(update, context)

    assert result == -1
    update.message.reply_text.assert_awaited_once()
    assert "administrator" in update.message.reply_text.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_wizard_state_transitions_to_confirm() -> None:
    """Level, sharing, name checks and automation reach confirm."""
    context = MagicMock()
    context.user_data = {WIZARD_CHANNEL_KEY: 100}

    state = await preset_selected(_callback_update("sec_preset_balanced"), context)
    assert state == WizardState.NETWORK_MODE

    state = await network_mode_selected(_callback_update("sec_net_read_write"), context)
    assert state == WizardState.SOCIAL
    assert context.user_data[WIZARD_NETWORK_MODE_KEY] == "read_write"

    state = await social_selected(_callback_update("sec_soc_done"), context)
    assert state == WizardState.AUTOMATION

    auto_update = _callback_update("sec_auto_pending")
    state = await automation_selected(auto_update, context)
    assert state == WizardState.CONFIRM
    summary = auto_update.callback_query.edit_message_text.await_args.args[0]
    assert "Share your bans: yes" in summary
    assert "Name checks: on" in summary
    assert "Automated browsers: held for you" in summary


@pytest.mark.asyncio
async def test_upsert_persists_wizard_completed_at(db_session: AsyncSession) -> None:
    """Confirm path persists settings with wizard_completed_at."""
    row = await upsert_channel_security_settings(
        db_session,
        channel_id=88001,
        preset="strict",
        evasion_mode="review_most",
        admin_ops_chat_id=-100555,
        network_registry_mode="read_write",
        network_auto_reject_categories=["scam_fraud", "raid_coordination"],
    )

    assert row.security_preset == "strict"
    assert row.wizard_completed_at is not None
    assert row.wizard_version == 4
    assert row.network_registry_mode == "read_write"
    assert row.share_bans_to_network is True
    assert row.network_auto_reject_categories == ["scam_fraud", "raid_coordination"]
    assert row.admin_ops_chat_id == -100555
    resolved = resolve_wizard_thresholds("strict", "review_most")
    assert row.ban_evasion_auto_deny_threshold == resolved.ban_evasion_auto_deny_threshold


@pytest.mark.asyncio
async def test_rerun_security_updates_existing_row(db_session: AsyncSession) -> None:
    """Re-running the wizard updates the same channel row."""
    await upsert_channel_security_settings(
        db_session,
        channel_id=88002,
        preset="open",
        evasion_mode="high_only",
        admin_ops_chat_id=None,
    )
    await upsert_channel_security_settings(
        db_session,
        channel_id=88002,
        preset="strict",
        evasion_mode="flag_medium",
        admin_ops_chat_id=-100777,
    )

    row = await db_session.scalar(
        select(ChannelSecuritySettings).where(ChannelSecuritySettings.channel_id == 88002)
    )
    assert row is not None
    assert row.security_preset == "strict"
    assert row.admin_ops_chat_id == -100777


@pytest.mark.asyncio
async def test_confirm_persists_settings(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Confirm callback writes ChannelSecuritySettings."""
    context = MagicMock()
    context.user_data = {
        WIZARD_CHANNEL_KEY: 88003,
        WIZARD_PRESET_KEY: "balanced",
        WIZARD_EVASION_KEY: "high_only",
        WIZARD_OPS_KEY: -100999,
        WIZARD_NETWORK_MODE_KEY: "read",
        WIZARD_NET_CATEGORIES_KEY: {"harassment", "scam_fraud"},
        WIZARD_INSTANT_BAN_KEY: {"impersonation", "bot_abuse"},
        WIZARD_SOCIAL_PROFILING_KEY: True,
        WIZARD_SOCIAL_EXTERNAL_KEY: False,
        WIZARD_AUTOMATION_MODE_KEY: "flag",
        WIZARD_AI_THRESHOLD_KEY: 50,
    }
    update = _callback_update("sec_confirm_yes")

    with patch("singulr.bot.security_wizard.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        result = await confirm_selected(update, context)

    assert result == -1
    row = await db_session.scalar(
        select(ChannelSecuritySettings).where(ChannelSecuritySettings.channel_id == 88003)
    )
    assert row is not None
    assert row.security_preset == "balanced"
    assert row.wizard_completed_at is not None
    assert row.wizard_version == 4
    assert row.network_registry_mode == "read"
    assert set(row.network_auto_reject_categories or []) == {"harassment", "scam_fraud"}


@pytest.mark.asyncio
async def test_confirm_rejects_non_admin(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-admin cannot persist security settings via confirm callback."""
    monkeypatch.setattr(
        "singulr.bot.security_wizard.is_channel_admin",
        AsyncMock(return_value=False),
    )
    context = MagicMock()
    context.user_data = {
        WIZARD_CHANNEL_KEY: 88004,
        WIZARD_PRESET_KEY: "balanced",
        WIZARD_EVASION_KEY: "high_only",
        WIZARD_OPS_KEY: None,
        WIZARD_NETWORK_MODE_KEY: "read",
        WIZARD_NET_CATEGORIES_KEY: set(),
        WIZARD_INSTANT_BAN_KEY: set(),
        WIZARD_SOCIAL_PROFILING_KEY: True,
        WIZARD_SOCIAL_EXTERNAL_KEY: False,
        WIZARD_AUTOMATION_MODE_KEY: "flag",
        WIZARD_AI_THRESHOLD_KEY: 50,
    }
    update = _callback_update("sec_confirm_yes")
    update.callback_query.message = MagicMock()
    update.callback_query.message.reply_text = AsyncMock()

    with patch("singulr.bot.security_wizard.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        result = await confirm_selected(update, context)

    assert result == -1
    row = await db_session.scalar(
        select(ChannelSecuritySettings).where(ChannelSecuritySettings.channel_id == 88004)
    )
    assert row is None
    update.callback_query.message.reply_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_category_toggle_updates_selection() -> None:
    """Tapping a type toggles membership in the refused set."""
    context = MagicMock()
    context.user_data = {WIZARD_CHANNEL_KEY: 100, WIZARD_INSTANT_BAN_KEY: {"scam_fraud"}}
    state = await social_selected(_callback_update("sec_ib_spam"), context)
    assert state == WizardState.SOCIAL
    assert context.user_data[WIZARD_INSTANT_BAN_KEY] == {"scam_fraud", "spam"}


@pytest.mark.asyncio
async def test_outdated_wizard_starts_at_step_one_and_keeps_saved_answers(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No delta prompt is left; answers that are no longer asked survive a re-run."""
    from datetime import UTC, datetime

    monkeypatch.setenv("CHANNEL_ID", "88010")
    get_settings.cache_clear()
    row = await upsert_channel_security_settings(
        db_session,
        channel_id=88010,
        preset="balanced",
        evasion_mode="high_only",
        admin_ops_chat_id=None,
        instant_ban_categories=["spam"],
    )
    row.wizard_version = 1
    row.wizard_completed_at = datetime.now(UTC)
    await db_session.commit()

    update = _private_update()
    context = MagicMock()
    context.user_data = {}

    with patch("singulr.bot.security_wizard.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        state = await security_command(update, context)

    assert state == WizardState.PRESET
    assert context.user_data[WIZARD_INSTANT_BAN_KEY] == {"spam"}


@pytest.mark.asyncio
async def test_security_cancel_does_not_persist_partial_policy(
    db_session: AsyncSession,
) -> None:
    """Cancel command exits without writing channel security settings."""
    channel_id = 88060
    update = _private_update()
    context = MagicMock()
    context.user_data = {
        WIZARD_CHANNEL_KEY: channel_id,
        WIZARD_PRESET_KEY: "strict",
        WIZARD_EVASION_KEY: "high_only",
    }

    result = await security_cancel(update, context)

    assert result == -1
    row = await db_session.get(ChannelSecuritySettings, channel_id)
    assert row is None
    assert WIZARD_CHANNEL_KEY not in context.user_data


@pytest.mark.asyncio
async def test_confirm_restart_does_not_persist_partial_policy(
    db_session: AsyncSession,
) -> None:
    """Start over from confirm keeps the previously saved policy unchanged."""
    channel_id = 88061
    await upsert_channel_security_settings(
        db_session,
        channel_id=channel_id,
        preset="balanced",
        evasion_mode="high_only",
        admin_ops_chat_id=None,
    )
    await db_session.commit()

    context = MagicMock()
    context.user_data = {
        WIZARD_CHANNEL_KEY: channel_id,
        WIZARD_PRESET_KEY: "strict",
        WIZARD_EVASION_KEY: "review_most",
        WIZARD_OPS_KEY: None,
        WIZARD_NETWORK_MODE_KEY: "off",
        WIZARD_NET_CATEGORIES_KEY: set(),
        WIZARD_INSTANT_BAN_KEY: set(),
        WIZARD_SOCIAL_PROFILING_KEY: True,
        WIZARD_SOCIAL_EXTERNAL_KEY: False,
        WIZARD_AUTOMATION_MODE_KEY: "flag",
        WIZARD_AI_THRESHOLD_KEY: 50,
    }
    update = _callback_update("sec_confirm_restart")

    with patch("singulr.bot.security_wizard.SessionLocal") as session_local:
        session_local.return_value.__aenter__ = AsyncMock(return_value=db_session)
        session_local.return_value.__aexit__ = AsyncMock(return_value=False)
        state = await confirm_selected(update, context)

    assert state == WizardState.PRESET
    row = await db_session.get(ChannelSecuritySettings, channel_id)
    assert row is not None
    assert row.security_preset == "balanced"


@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
@pytest.mark.parametrize("mode", ["flag", "pending", "block"])
def test_summary_never_says_refused(preset: str, mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Automation signs and listed names are held, whatever was stored."""
    monkeypatch.setenv("SOCIAL_BLOCKLIST_PATH", "blocklist.json")
    get_settings.cache_clear()
    row = ChannelSecuritySettings(
        channel_id=1,
        security_preset=preset,
        automation_flag_mode=mode,
        social_profiling_enabled=True,
        instant_ban_categories=["bot_abuse"],
    )

    summary = format_policy_summary(row)

    get_settings.cache_clear()
    assert "Automated browsers: held for you" in summary
    assert "Held for you from the list: bot abuse" in summary
    assert "refuse" not in summary.lower()


def test_questions_never_offer_to_refuse(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the sentence about earlier bans says refused; automation has one button."""
    monkeypatch.setenv("SOCIAL_BLOCKLIST_PATH", "blocklist.json")
    get_settings.cache_clear()

    levels = security_wizard._preset_question_text()
    names = security_wizard._social_question_text()
    automation = security_wizard._automation_question_text()
    buttons = security_wizard._automation_keyboard().inline_keyboard

    get_settings.cache_clear()
    assert levels.lower().count("refuse") == 1  # the earlier-ban sentence
    assert "refuse" not in (names + automation).lower()
    assert "hold people who are listed" in names
    assert [(b.text, b.callback_data) for row in buttons for b in row] == [
        ("Hold them", "sec_auto_pending")
    ]


@pytest.mark.asyncio
async def test_old_refuse_button_is_taken_and_shown_as_holding() -> None:
    """A "Refuse them" button still in a chat does not raise."""
    context = MagicMock()
    context.user_data = {WIZARD_CHANNEL_KEY: 100, WIZARD_PRESET_KEY: "balanced"}
    update = _callback_update("sec_auto_block")

    state = await automation_selected(update, context)

    assert state == WizardState.CONFIRM
    summary = update.callback_query.edit_message_text.await_args.args[0]
    assert "Automated browsers: held for you" in summary
