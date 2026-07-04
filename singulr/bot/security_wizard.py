"""Private DM security setup wizard (/security)."""

from __future__ import annotations

import logging
from enum import IntEnum

from sqlalchemy import select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
)

from singulr.bot.chat_setup import ROLE_CHANNEL
from singulr.config import get_settings
from singulr.models import ChatRole
from singulr.db import SessionLocal
from singulr.domain.ban_taxonomy import BanCategory
from singulr.models import ChannelSecuritySettings
from singulr.services.channel_policy import (
    DEFAULT_INSTANT_BAN_CATEGORIES,
    DEFAULT_NETWORK_AUTO_REJECT,
    format_policy_summary,
    resolve_wizard_thresholds,
    upsert_channel_security_settings,
)

logger = logging.getLogger(__name__)

WIZARD_CHANNEL_KEY = "security_wizard_channel_id"
WIZARD_PRESET_KEY = "security_wizard_preset"
WIZARD_EVASION_KEY = "security_wizard_evasion"
WIZARD_OPS_KEY = "security_wizard_ops_chat_id"
WIZARD_NETWORK_MODE_KEY = "security_wizard_network_mode"
WIZARD_NET_CATEGORIES_KEY = "security_wizard_net_categories"
WIZARD_INSTANT_BAN_KEY = "security_wizard_instant_ban"
WIZARD_SOCIAL_PROFILING_KEY = "security_wizard_social_profiling"
WIZARD_SOCIAL_EXTERNAL_KEY = "security_wizard_social_external"
WIZARD_AUTOMATION_MODE_KEY = "security_wizard_automation_mode"
WIZARD_AI_THRESHOLD_KEY = "security_wizard_ai_threshold"
WIZARD_DELTA_ONLY_KEY = "security_wizard_delta_only"

CURRENT_WIZARD_VERSION = 4
WIZARD_TOTAL_QUESTIONS = 8


class WizardState(IntEnum):
    """Conversation states for the security wizard."""

    DELTA = 0
    PRESET = 1
    EVASION = 2
    OPS_CHAT = 3
    NETWORK_MODE = 4
    NETWORK_CATEGORIES = 5
    INSTANT_BAN = 6
    SOCIAL = 7
    AUTOMATION = 8
    CONFIRM = 9
    CHANNEL_PICK = 10


async def is_channel_admin(update: Update, channel_id: int) -> bool:
    """Return True when the user is an administrator of the target channel."""
    user = update.effective_user
    if not user and update.callback_query:
        user = update.callback_query.from_user
    if not user:
        return False
    try:
        member = await update.get_bot().get_chat_member(channel_id, user.id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("get_chat_member failed for %s: %s", channel_id, exc)
        return False
    return member.status in {"administrator", "creator"}


async def _guard_wizard_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Return False when callback sender is not a channel admin (ends wizard)."""
    raw_channel = context.user_data.get(WIZARD_CHANNEL_KEY)
    if raw_channel is None:
        return False
    if await is_channel_admin(update, int(raw_channel)):
        return True
    query = update.callback_query
    if query and query.message:
        await query.message.reply_text("Only channel administrators can configure security.")
    return False


def _preset_keyboard() -> InlineKeyboardMarkup:
    """Preset selection keyboard."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("A — Open", callback_data="sec_preset_open"),
                InlineKeyboardButton("B — Balanced", callback_data="sec_preset_balanced"),
            ],
            [InlineKeyboardButton("C — Strict", callback_data="sec_preset_strict")],
        ]
    )


def _evasion_keyboard() -> InlineKeyboardMarkup:
    """Ban-evasion strictness keyboard."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("A — Auto-deny high matches only", callback_data="sec_evasion_high_only")],
            [InlineKeyboardButton("B — Also flag medium matches", callback_data="sec_evasion_flag_medium")],
            [InlineKeyboardButton("C — Review almost everything", callback_data="sec_evasion_review_most")],
        ]
    )


def _ops_keyboard() -> InlineKeyboardMarkup:
    """Admin ops chat selection keyboard."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("A — Use default ops chat", callback_data="sec_ops_default"),
                InlineKeyboardButton("B — Skip ops chat", callback_data="sec_ops_skip"),
            ],
        ]
    )


def _network_mode_keyboard() -> InlineKeyboardMarkup:
    """Network registry participation keyboard."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("A — Off (local only)", callback_data="sec_net_off")],
            [InlineKeyboardButton("B — Read network bans", callback_data="sec_net_read")],
            [
                InlineKeyboardButton(
                    "C — Read + share our bans",
                    callback_data="sec_net_read_write",
                )
            ],
        ]
    )


def _instant_ban_keyboard(selected: set[str]) -> InlineKeyboardMarkup:
    """Multi-select categories for instant channel ban on verify."""
    instant_choices = (
        BanCategory.IMPERSONATION,
        BanCategory.BOT_ABUSE,
        BanCategory.SCAM_FRAUD,
        BanCategory.SPAM,
        BanCategory.RAID_COORDINATION,
    )
    rows: list[list[InlineKeyboardButton]] = []
    for category in instant_choices:
        mark = "✓ " if category.value in selected else ""
        label = category.value.replace("_", " ").title()
        rows.append(
            [
                InlineKeyboardButton(
                    f"{mark}{label}",
                    callback_data=f"sec_ib_{category.value}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("Use defaults", callback_data="sec_ib_defaults"),
            InlineKeyboardButton("Done", callback_data="sec_ib_done"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def _social_keyboard(*, profiling: bool, external: bool) -> InlineKeyboardMarkup:
    """Toggle social profiling and external API."""
    prof_label = "Account & social checks: ON" if profiling else "Account & social checks: OFF"
    ext_label = "External risk database: ON" if external else "External risk database: OFF"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(prof_label, callback_data="sec_soc_toggle_prof")],
            [InlineKeyboardButton(ext_label, callback_data="sec_soc_toggle_ext")],
            [InlineKeyboardButton("Continue", callback_data="sec_soc_done")],
        ]
    )


def _automation_keyboard() -> InlineKeyboardMarkup:
    """Automation signal handling strictness."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("A — Flag only", callback_data="sec_auto_flag")],
            [InlineKeyboardButton("B — Pending review", callback_data="sec_auto_pending")],
            [InlineKeyboardButton("C — Auto-block", callback_data="sec_auto_block")],
        ]
    )


def _categories_keyboard(selected: set[str]) -> InlineKeyboardMarkup:
    """Multi-select ban categories for network auto-reject."""
    rows: list[list[InlineKeyboardButton]] = []
    for category in BanCategory:
        mark = "✓ " if category.value in selected else ""
        label = category.value.replace("_", " ").title()
        rows.append(
            [
                InlineKeyboardButton(
                    f"{mark}{label}",
                    callback_data=f"sec_cat_{category.value}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("Use defaults", callback_data="sec_cat_defaults"),
            InlineKeyboardButton("Done", callback_data="sec_cat_done"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def _delta_keyboard() -> InlineKeyboardMarkup:
    """Upgrade prompt for admins on wizard_version < 2."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Answer new questions only",
                    callback_data="sec_delta_new",
                ),
                InlineKeyboardButton("Review all settings", callback_data="sec_delta_full"),
            ],
        ]
    )


def _wizard_user_data_keys() -> tuple[str, ...]:
    return (
        WIZARD_CHANNEL_KEY,
        WIZARD_PRESET_KEY,
        WIZARD_EVASION_KEY,
        WIZARD_OPS_KEY,
        WIZARD_NETWORK_MODE_KEY,
        WIZARD_NET_CATEGORIES_KEY,
        WIZARD_INSTANT_BAN_KEY,
        WIZARD_SOCIAL_PROFILING_KEY,
        WIZARD_SOCIAL_EXTERNAL_KEY,
        WIZARD_AUTOMATION_MODE_KEY,
        WIZARD_AI_THRESHOLD_KEY,
        WIZARD_DELTA_ONLY_KEY,
    )


def _clear_wizard_user_data(context: ContextTypes.DEFAULT_TYPE) -> None:
    for key in _wizard_user_data_keys():
        context.user_data.pop(key, None)


def _preview_settings(context: ContextTypes.DEFAULT_TYPE) -> ChannelSecuritySettings:
    """Build a preview row from in-progress wizard answers."""
    channel_id = int(context.user_data[WIZARD_CHANNEL_KEY])
    preset = str(context.user_data[WIZARD_PRESET_KEY])
    evasion = str(context.user_data[WIZARD_EVASION_KEY])
    ops_chat_id = context.user_data.get(WIZARD_OPS_KEY)
    network_mode = str(
        context.user_data.get(WIZARD_NETWORK_MODE_KEY, resolve_wizard_thresholds(preset, evasion).network_registry_mode)
    )
    categories = sorted(context.user_data.get(WIZARD_NET_CATEGORIES_KEY, set(DEFAULT_NETWORK_AUTO_REJECT)))
    instant = sorted(
        context.user_data.get(WIZARD_INSTANT_BAN_KEY, set(DEFAULT_INSTANT_BAN_CATEGORIES))
    )
    social_profiling = bool(context.user_data.get(WIZARD_SOCIAL_PROFILING_KEY, True))
    social_external = bool(context.user_data.get(WIZARD_SOCIAL_EXTERNAL_KEY, False))
    automation_mode = str(
        context.user_data.get(WIZARD_AUTOMATION_MODE_KEY, get_settings().default_automation_flag_mode)
    )
    ai_threshold = int(
        context.user_data.get(
            WIZARD_AI_THRESHOLD_KEY,
            get_settings().default_ai_pending_score_threshold,
        )
    )
    resolved = resolve_wizard_thresholds(preset, evasion)
    return ChannelSecuritySettings(
        channel_id=channel_id,
        security_preset=resolved.security_preset,
        ban_evasion_auto_deny_threshold=resolved.ban_evasion_auto_deny_threshold,
        local_similarity_flag_threshold=resolved.local_similarity_flag_threshold,
        network_registry_mode=network_mode,
        share_bans_to_network=network_mode == "read_write",
        network_auto_reject_categories=categories,
        instant_ban_categories=instant,
        social_profiling_enabled=social_profiling,
        social_external_api_enabled=social_external,
        automation_flag_mode=automation_mode,
        ai_pending_score_threshold=ai_threshold,
        admin_ops_chat_id=ops_chat_id,
    )


def _confirm_keyboard() -> InlineKeyboardMarkup:
    """Confirm or restart keyboard."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Confirm", callback_data="sec_confirm_yes"),
                InlineKeyboardButton("Start over", callback_data="sec_confirm_restart"),
            ],
        ]
    )


async def _begin_wizard(send, context: ContextTypes.DEFAULT_TYPE, channel_id: int) -> int:
    """Enter the wizard for a specific channel: delta upgrade or first question."""
    context.user_data[WIZARD_CHANNEL_KEY] = channel_id

    async with SessionLocal() as session:
        existing = await session.get(ChannelSecuritySettings, channel_id)

    if (
        existing is not None
        and existing.wizard_completed_at is not None
        and existing.wizard_version < CURRENT_WIZARD_VERSION
    ):
        await send(
            "New automation strictness settings are available.\n"
            "Answer only the new questions, or review everything from scratch:",
            reply_markup=_delta_keyboard(),
        )
        return WizardState.DELTA

    await send(
        f"Security setup (question 1 of {WIZARD_TOTAL_QUESTIONS})\nChoose a security preset:",
        reply_markup=_preset_keyboard(),
    )
    return WizardState.PRESET


async def security_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Start /security wizard in a private chat."""
    if not update.message or not update.effective_chat:
        return ConversationHandler.END
    if update.effective_chat.type != ChatType.PRIVATE:
        await update.message.reply_text("Open a private chat with me and run /security again.")
        return ConversationHandler.END

    settings = get_settings()
    options: list[tuple[int, str]] = []
    try:
        async with SessionLocal() as session:
            rows = (
                await session.scalars(select(ChatRole).where(ChatRole.role == ROLE_CHANNEL))
            ).all()
        options = [(row.chat_id, row.title or str(row.chat_id)) for row in rows]
    except Exception:  # noqa: BLE001 — registry unavailable; fall back to env channel
        options = []
    if settings.channel_id and settings.channel_id not in [cid for cid, _ in options]:
        options.insert(0, (settings.channel_id, "your channel"))
    if not options:
        await update.message.reply_text("Singulr channel is not configured yet.")
        return ConversationHandler.END

    admin_options = [
        (cid, title) for cid, title in options if await is_channel_admin(update, cid)
    ]
    if not admin_options:
        await update.message.reply_text("Only channel administrators can configure security.")
        return ConversationHandler.END

    if len(admin_options) == 1:
        return await _begin_wizard(update.message.reply_text, context, admin_options[0][0])

    await update.message.reply_text(
        "Which channel do you want to configure?",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(title, callback_data=f"sec_chan_{cid}")]
                for cid, title in admin_options
            ]
        ),
    )
    return WizardState.CHANNEL_PICK


async def channel_pick_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle channel choice when the caller administers several channels."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    try:
        channel_id = int(query.data.removeprefix("sec_chan_"))
    except ValueError:
        return ConversationHandler.END
    if not await is_channel_admin(update, channel_id):
        if query.message:
            await query.message.reply_text("Only channel administrators can configure security.")
        return ConversationHandler.END
    if not query.message:
        return ConversationHandler.END
    return await _begin_wizard(query.message.reply_text, context, channel_id)


async def delta_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle delta upgrade choice for wizard_version < 2."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END

    channel_id = int(context.user_data[WIZARD_CHANNEL_KEY])
    if query.data == "sec_delta_full":
        await query.edit_message_text(
            f"Security setup (question 1 of {WIZARD_TOTAL_QUESTIONS})\nChoose a security preset:",
            reply_markup=_preset_keyboard(),
        )
        return WizardState.PRESET

    async with SessionLocal() as session:
        existing = await session.get(ChannelSecuritySettings, channel_id)
    if existing is None:
        await query.edit_message_text(
            f"Security setup (question 1 of {WIZARD_TOTAL_QUESTIONS})\nChoose a security preset:",
            reply_markup=_preset_keyboard(),
        )
        return WizardState.PRESET

    context.user_data[WIZARD_DELTA_ONLY_KEY] = True
    context.user_data[WIZARD_PRESET_KEY] = existing.security_preset
    context.user_data[WIZARD_EVASION_KEY] = _evasion_mode_from_row(existing)
    context.user_data[WIZARD_OPS_KEY] = existing.admin_ops_chat_id
    context.user_data[WIZARD_NETWORK_MODE_KEY] = existing.network_registry_mode
    context.user_data[WIZARD_NET_CATEGORIES_KEY] = set(
        existing.network_auto_reject_categories or DEFAULT_NETWORK_AUTO_REJECT
    )
    context.user_data[WIZARD_INSTANT_BAN_KEY] = set(
        existing.instant_ban_categories or DEFAULT_INSTANT_BAN_CATEGORIES
    )
    context.user_data[WIZARD_SOCIAL_PROFILING_KEY] = bool(existing.social_profiling_enabled)
    context.user_data[WIZARD_SOCIAL_EXTERNAL_KEY] = bool(existing.social_external_api_enabled)
    context.user_data[WIZARD_AUTOMATION_MODE_KEY] = (
        existing.automation_flag_mode or get_settings().default_automation_flag_mode
    )
    context.user_data[WIZARD_AI_THRESHOLD_KEY] = (
        existing.ai_pending_score_threshold
        if existing.ai_pending_score_threshold is not None
        else get_settings().default_ai_pending_score_threshold
    )

    if existing.wizard_version >= 3:
        await query.edit_message_text(
            f"Security setup (question 8 of {WIZARD_TOTAL_QUESTIONS})\n"
            "What should happen when a bot or automated browser is detected?",
            reply_markup=_automation_keyboard(),
        )
        return WizardState.AUTOMATION

    await query.edit_message_text(
        f"Security setup (question 6 of {WIZARD_TOTAL_QUESTIONS})\n"
        "Which violation types should trigger an instant ban at verification? (tap to toggle, then Done)",
        reply_markup=_instant_ban_keyboard(
            set(existing.instant_ban_categories or DEFAULT_INSTANT_BAN_CATEGORIES)
        ),
    )
    return WizardState.INSTANT_BAN


def _evasion_mode_from_row(row: ChannelSecuritySettings) -> str:
    """Best-effort evasion mode label from stored thresholds."""
    preset_bundle = resolve_wizard_thresholds(row.security_preset, "high_only")
    if row.ban_evasion_auto_deny_threshold is None:
        return "high_only"
    delta = row.ban_evasion_auto_deny_threshold - preset_bundle.ban_evasion_auto_deny_threshold
    if delta <= -0.03:
        return "review_most"
    if delta <= -0.01:
        return "flag_medium"
    return "high_only"


async def preset_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle preset callback."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END
    preset = query.data.removeprefix("sec_preset_")
    context.user_data[WIZARD_PRESET_KEY] = preset
    await query.edit_message_text(
        f"Security setup (question 2 of {WIZARD_TOTAL_QUESTIONS})\n"
        "How strictly should we catch ban evasion?",
        reply_markup=_evasion_keyboard(),
    )
    return WizardState.EVASION


async def evasion_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle evasion strictness callback."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END
    evasion = query.data.removeprefix("sec_evasion_")
    context.user_data[WIZARD_EVASION_KEY] = evasion
    await query.edit_message_text(
        f"Security setup (question 3 of {WIZARD_TOTAL_QUESTIONS})\n"
        "Where should pending reviews and alerts be sent?",
        reply_markup=_ops_keyboard(),
    )
    return WizardState.OPS_CHAT


async def ops_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle ops chat selection and advance to network registry."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END
    settings = get_settings()
    if query.data == "sec_ops_default":
        ops_chat_id = None
        raw_channel = context.user_data.get(WIZARD_CHANNEL_KEY)
        if raw_channel is not None:
            from singulr.bot.chat_setup import get_ops_chat_for_channel

            try:
                async with SessionLocal() as session:
                    ops_chat_id = await get_ops_chat_for_channel(session, int(raw_channel))
            except Exception:  # noqa: BLE001 — registry unavailable; fall back to env
                ops_chat_id = None
        if not ops_chat_id:
            ops_chat_id = settings.admin_ops_chat_id or settings.log_channel_id or None
    else:
        ops_chat_id = None
    context.user_data[WIZARD_OPS_KEY] = ops_chat_id

    await query.edit_message_text(
        f"Security setup (question 4 of {WIZARD_TOTAL_QUESTIONS})\n"
        "Share ban data with the Singulr network?",
        reply_markup=_network_mode_keyboard(),
    )
    return WizardState.NETWORK_MODE


async def network_mode_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle network registry mode selection."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END
    mode = query.data.removeprefix("sec_net_")
    context.user_data[WIZARD_NETWORK_MODE_KEY] = mode
    context.user_data[WIZARD_NET_CATEGORIES_KEY] = set(DEFAULT_NETWORK_AUTO_REJECT)
    await query.edit_message_text(
        f"Security setup (question 5 of {WIZARD_TOTAL_QUESTIONS})\n"
        "Which violation types should be auto-rejected from the network? (tap to toggle, then Done)",
        reply_markup=_categories_keyboard(set(DEFAULT_NETWORK_AUTO_REJECT)),
    )
    return WizardState.NETWORK_CATEGORIES


async def network_categories_selected(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Toggle network auto-reject categories or finish selection."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END

    selected: set[str] = set(context.user_data.get(WIZARD_NET_CATEGORIES_KEY, set()))

    if query.data == "sec_cat_defaults":
        selected = set(DEFAULT_NETWORK_AUTO_REJECT)
        context.user_data[WIZARD_NET_CATEGORIES_KEY] = selected
        await query.edit_message_text(
            f"Security setup (question 5 of {WIZARD_TOTAL_QUESTIONS})\n"
            "Which violation types should be auto-rejected from the network? (tap to toggle, then Done)",
            reply_markup=_categories_keyboard(selected),
        )
        return WizardState.NETWORK_CATEGORIES

    if query.data == "sec_cat_done":
        if not selected:
            selected = set(DEFAULT_NETWORK_AUTO_REJECT)
            context.user_data[WIZARD_NET_CATEGORIES_KEY] = selected
        context.user_data[WIZARD_INSTANT_BAN_KEY] = set(DEFAULT_INSTANT_BAN_CATEGORIES)
        await query.edit_message_text(
            f"Security setup (question 6 of {WIZARD_TOTAL_QUESTIONS})\n"
            "Which violation types trigger an instant ban at verification? (tap to toggle, then Done)",
            reply_markup=_instant_ban_keyboard(set(DEFAULT_INSTANT_BAN_CATEGORIES)),
        )
        return WizardState.INSTANT_BAN

    category = query.data.removeprefix("sec_cat_")
    if category in selected:
        selected.remove(category)
    else:
        selected.add(category)
    context.user_data[WIZARD_NET_CATEGORIES_KEY] = selected
    await query.edit_message_text(
        f"Security setup (question 5 of {WIZARD_TOTAL_QUESTIONS})\n"
        "Which violation types should be auto-rejected from the network? (tap to toggle, then Done)",
        reply_markup=_categories_keyboard(selected),
    )
    return WizardState.NETWORK_CATEGORIES


async def instant_ban_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Toggle instant-ban categories or advance to social settings."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END

    selected: set[str] = set(context.user_data.get(WIZARD_INSTANT_BAN_KEY, set()))

    if query.data == "sec_ib_defaults":
        selected = set(DEFAULT_INSTANT_BAN_CATEGORIES)
        context.user_data[WIZARD_INSTANT_BAN_KEY] = selected
        await query.edit_message_text(
            f"Security setup (question 6 of {WIZARD_TOTAL_QUESTIONS})\n"
            "Which violation types should trigger an instant ban at verification? (tap to toggle, then Done)",
            reply_markup=_instant_ban_keyboard(selected),
        )
        return WizardState.INSTANT_BAN

    if query.data == "sec_ib_done":
        if not selected:
            selected = set(DEFAULT_INSTANT_BAN_CATEGORIES)
            context.user_data[WIZARD_INSTANT_BAN_KEY] = selected
        context.user_data.setdefault(WIZARD_SOCIAL_PROFILING_KEY, True)
        context.user_data.setdefault(WIZARD_SOCIAL_EXTERNAL_KEY, False)
        profiling = bool(context.user_data[WIZARD_SOCIAL_PROFILING_KEY])
        external = bool(context.user_data[WIZARD_SOCIAL_EXTERNAL_KEY])
        await query.edit_message_text(
            f"Security setup (question 7 of {WIZARD_TOTAL_QUESTIONS})\n"
            "Enable account history and social profile checks?",
            reply_markup=_social_keyboard(profiling=profiling, external=external),
        )
        return WizardState.SOCIAL

    category = query.data.removeprefix("sec_ib_")
    if category in selected:
        selected.remove(category)
    else:
        selected.add(category)
    context.user_data[WIZARD_INSTANT_BAN_KEY] = selected
    await query.edit_message_text(
        f"Security setup (question 6 of {WIZARD_TOTAL_QUESTIONS})\n"
        "Which violation types should trigger an instant ban at verification? (tap to toggle, then Done)",
        reply_markup=_instant_ban_keyboard(selected),
    )
    return WizardState.INSTANT_BAN


async def social_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Toggle social settings or show confirmation."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END

    profiling = bool(context.user_data.get(WIZARD_SOCIAL_PROFILING_KEY, True))
    external = bool(context.user_data.get(WIZARD_SOCIAL_EXTERNAL_KEY, False))

    if query.data == "sec_soc_toggle_prof":
        context.user_data[WIZARD_SOCIAL_PROFILING_KEY] = not profiling
        profiling = not profiling
        await query.edit_message_text(
            f"Security setup (question 7 of {WIZARD_TOTAL_QUESTIONS})\n"
            "Enable account history and social profile checks?",
            reply_markup=_social_keyboard(profiling=profiling, external=external),
        )
        return WizardState.SOCIAL

    if query.data == "sec_soc_toggle_ext":
        context.user_data[WIZARD_SOCIAL_EXTERNAL_KEY] = not external
        external = not external
        await query.edit_message_text(
            f"Security setup (question 7 of {WIZARD_TOTAL_QUESTIONS})\n"
            "Enable account history and social profile checks?",
            reply_markup=_social_keyboard(profiling=profiling, external=external),
        )
        return WizardState.SOCIAL

    await query.edit_message_text(
        f"Security setup (question 8 of {WIZARD_TOTAL_QUESTIONS})\n"
        "What should happen when a bot or automated browser is detected?",
        reply_markup=_automation_keyboard(),
    )
    return WizardState.AUTOMATION


async def automation_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle automation strictness selection and show confirmation."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END

    mode = query.data.removeprefix("sec_auto_")
    context.user_data[WIZARD_AUTOMATION_MODE_KEY] = mode
    context.user_data.setdefault(
        WIZARD_AI_THRESHOLD_KEY,
        get_settings().default_ai_pending_score_threshold,
    )

    preview = _preview_settings(context)
    summary = format_policy_summary(preview)
    channel_id = int(context.user_data[WIZARD_CHANNEL_KEY])
    await query.edit_message_text(
        f"Confirm security settings for channel {channel_id}:\n\n{summary}",
        reply_markup=_confirm_keyboard(),
    )
    return WizardState.CONFIRM


async def confirm_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Confirm or restart the wizard."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END
    if query.data == "sec_confirm_restart":
        channel_id = int(context.user_data[WIZARD_CHANNEL_KEY])
        _clear_wizard_user_data(context)
        context.user_data[WIZARD_CHANNEL_KEY] = channel_id
        await query.edit_message_text(
            f"Security setup (question 1 of {WIZARD_TOTAL_QUESTIONS})\nChoose a security preset:",
            reply_markup=_preset_keyboard(),
        )
        return WizardState.PRESET

    channel_id = int(context.user_data[WIZARD_CHANNEL_KEY])
    preset = str(context.user_data[WIZARD_PRESET_KEY])
    evasion = str(context.user_data[WIZARD_EVASION_KEY])
    ops_chat_id = context.user_data.get(WIZARD_OPS_KEY)
    network_mode = str(context.user_data[WIZARD_NETWORK_MODE_KEY])
    categories = sorted(context.user_data.get(WIZARD_NET_CATEGORIES_KEY, set()))
    instant = sorted(context.user_data.get(WIZARD_INSTANT_BAN_KEY, set()))
    social_profiling = bool(context.user_data.get(WIZARD_SOCIAL_PROFILING_KEY, True))
    social_external = bool(context.user_data.get(WIZARD_SOCIAL_EXTERNAL_KEY, False))
    automation_mode = str(
        context.user_data.get(WIZARD_AUTOMATION_MODE_KEY, get_settings().default_automation_flag_mode)
    )
    ai_threshold = int(
        context.user_data.get(
            WIZARD_AI_THRESHOLD_KEY,
            get_settings().default_ai_pending_score_threshold,
        )
    )

    async with SessionLocal() as session:
        row = await upsert_channel_security_settings(
            session,
            channel_id=channel_id,
            preset=preset,
            evasion_mode=evasion,
            admin_ops_chat_id=ops_chat_id,
            network_registry_mode=network_mode,
            network_auto_reject_categories=categories,
            instant_ban_categories=instant,
            social_profiling_enabled=social_profiling,
            social_external_api_enabled=social_external,
            automation_flag_mode=automation_mode,
            ai_pending_score_threshold=ai_threshold,
        )
        row.wizard_version = CURRENT_WIZARD_VERSION
        await session.commit()

    await query.edit_message_text("Security settings saved. New join verifications will use this policy.")
    _clear_wizard_user_data(context)
    return ConversationHandler.END


async def security_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel the wizard."""
    if update.message:
        await update.message.reply_text("Security setup cancelled.")
    _clear_wizard_user_data(context)
    return ConversationHandler.END


def build_security_wizard_handler() -> ConversationHandler:
    """Register the /security ConversationHandler."""
    return ConversationHandler(
        entry_points=[CommandHandler("security", security_command)],
        states={
            WizardState.CHANNEL_PICK: [
                CallbackQueryHandler(channel_pick_selected, pattern=r"^sec_chan_"),
            ],
            WizardState.DELTA: [
                CallbackQueryHandler(delta_selected, pattern=r"^sec_delta_"),
            ],
            WizardState.PRESET: [
                CallbackQueryHandler(preset_selected, pattern=r"^sec_preset_"),
            ],
            WizardState.EVASION: [
                CallbackQueryHandler(evasion_selected, pattern=r"^sec_evasion_"),
            ],
            WizardState.OPS_CHAT: [
                CallbackQueryHandler(ops_selected, pattern=r"^sec_ops_"),
            ],
            WizardState.NETWORK_MODE: [
                CallbackQueryHandler(network_mode_selected, pattern=r"^sec_net_"),
            ],
            WizardState.NETWORK_CATEGORIES: [
                CallbackQueryHandler(network_categories_selected, pattern=r"^sec_cat_"),
            ],
            WizardState.INSTANT_BAN: [
                CallbackQueryHandler(instant_ban_selected, pattern=r"^sec_ib_"),
            ],
            WizardState.SOCIAL: [
                CallbackQueryHandler(social_selected, pattern=r"^sec_soc_"),
            ],
            WizardState.AUTOMATION: [
                CallbackQueryHandler(automation_selected, pattern=r"^sec_auto_"),
            ],
            WizardState.CONFIRM: [
                CallbackQueryHandler(confirm_selected, pattern=r"^sec_confirm_"),
            ],
        },
        fallbacks=[CommandHandler("cancel", security_cancel)],
        name="security_wizard",
        persistent=False,
    )
