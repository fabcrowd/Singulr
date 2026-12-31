"""Private DM security setup wizard (/security)."""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from enum import IntEnum

from sqlalchemy import select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import BadRequest
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
)

from singulr.bot.callbacks import answer_callback
from singulr.bot.chat_setup import ROLE_CHANNEL
from singulr.bot.install_help import send_share_link
from singulr.config import get_settings
from singulr.models import ChatRole
from singulr.db import SessionLocal
from singulr.domain.ban_taxonomy import BanCategory
from singulr.models import ChannelSecuritySettings
from singulr.services.action_log import Action, admin_actor, record_action
from singulr.services.channel_policy import (
    DEFAULT_INSTANT_BAN_CATEGORIES,
    DEFAULT_NETWORK_AUTO_REJECT,
    format_policy_summary,
    has_profile_list,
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
WIZARD_FROM_SETUP_KEY = "security_wizard_from_setup"
WIZARD_MESSAGE_KEY = "security_wizard_message_id"
WIZARD_TITLE_KEY = "security_wizard_title"
WIZARD_SAVED_AT_KEY = "security_wizard_saved_at"

SETUP_POLICY_STEP_LABELS: dict[int, str] = {
    1: "Level",
    2: "Sharing",
    3: "Profile checks",
    4: "Automation",
}
CURRENT_WIZARD_VERSION = 4
# Questions; Confirm is the step after them.
WIZARD_TOTAL_QUESTIONS = 4
_TOTAL_STEPS = WIZARD_TOTAL_QUESTIONS + 1

# How long private /held and /security remember what Telegram answered about an account,
# so that a stranger's repeats cost no call. An admin removed in Telegram keeps those two
# commands for this long at most; a new one waits this long at most.
ADMIN_MEMORY_SECONDS = 5 * 60
ADMIN_MEMORY_ACCOUNTS = 1000
# Telegram's refusals that are about the account asked for.
_NO_SUCH_MEMBER = (
    "user not found",
    "member not found",
    "participant_id_invalid",
    "user_id_invalid",
)
# account id: (when it is forgotten, {chat id: administers it})
_admin_memory: OrderedDict[int, tuple[float, dict[int, bool]]] = OrderedDict()

_INSTANT_CHOICES = (
    BanCategory.IMPERSONATION,
    BanCategory.BOT_ABUSE,
    BanCategory.SCAM_FRAUD,
    BanCategory.SPAM,
    BanCategory.RAID_COORDINATION,
)


class WizardState(IntEnum):
    """Conversation states for the security wizard."""

    PRESET = 1
    NETWORK_MODE = 4
    SOCIAL = 7
    AUTOMATION = 8
    CONFIRM = 9
    CHANNEL_PICK = 10


def forget_admins() -> None:
    """Drop the remembered answers."""
    _admin_memory.clear()


async def remembers_admin(bot, channel_id: int, user_id: int) -> bool:
    """Whether the account administers the chat, asking Telegram once per period."""
    now = time.monotonic()
    entry = _admin_memory.get(user_id)
    if entry is None or entry[0] <= now:
        entry = _admin_memory[user_id] = (now + ADMIN_MEMORY_SECONDS, {})
        _admin_memory.move_to_end(user_id)
        while len(_admin_memory) > ADMIN_MEMORY_ACCOUNTS:
            _admin_memory.popitem(last=False)
    answers = entry[1]
    if channel_id not in answers:
        try:
            member = await bot.get_chat_member(channel_id, user_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("get_chat_member failed for %s: %s", channel_id, exc)
            # Only an answer about the account is kept. No answer, or the bot's own missing
            # access (which may be restored at any moment), is asked again next time.
            if not (
                isinstance(exc, BadRequest)
                and any(text in str(exc).lower() for text in _NO_SUCH_MEMBER)
            ):
                return False
            answers[channel_id] = False
        else:
            answers[channel_id] = member.status in {"administrator", "creator"}
    return answers[channel_id]


async def is_channel_admin(
    update: Update, channel_id: int, *, remembered: bool = False
) -> bool:
    """Return True when the user is an administrator of the target channel.

    ``remembered`` accepts an answer of the last few minutes; a change of settings never does.
    """
    user = update.effective_user
    if not user and update.callback_query:
        user = update.callback_query.from_user
    if not user:
        return False
    if remembered:
        return await remembers_admin(update.get_bot(), channel_id, user.id)
    try:
        member = await update.get_bot().get_chat_member(channel_id, user.id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("get_chat_member failed for %s: %s", channel_id, exc)
        return False
    return member.status in {"administrator", "creator"}


async def _guard_wizard_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Return False when callback sender is not a channel admin (ends wizard)."""
    raw_channel = context.user_data.get(WIZARD_CHANNEL_KEY)
    query = update.callback_query
    if raw_channel is None:
        if query and query.message:
            await query.message.reply_text(
                "This setup session expired (for example after a server restart). "
                "Send /security to start again."
            )
        return False
    if await is_channel_admin(update, int(raw_channel)):
        return True
    if query and query.message:
        await query.message.reply_text("Only administrators can configure security.")
    return False


async def is_old_question(query, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Refuse a tap under any question but the newest.

    The buttons name no chat and the answers belong to the chat asked about last, so an
    older question would change the wrong one.
    """
    if WIZARD_MESSAGE_KEY not in context.user_data:
        return False
    if query.message and query.message.message_id == context.user_data[WIZARD_MESSAGE_KEY]:
        return False
    if query.message:
        await query.message.reply_text(
            "That question is out of date, so nothing changed. Answer the newest one, "
            "or send /security to start again."
        )
    return True


async def _send_question(send, context: ContextTypes.DEFAULT_TYPE, text: str, markup) -> None:
    """Send a question and remember it as the only one that takes answers."""
    # Set before sending: if the send fails, no earlier question may answer for this chat.
    context.user_data[WIZARD_MESSAGE_KEY] = None
    sent = await send(text, reply_markup=markup)
    context.user_data[WIZARD_MESSAGE_KEY] = sent.message_id


def _chat_title(role: ChatRole | None) -> str:
    """How the confirm screen names the chat; one set only in the settings has no record."""
    if role is None:
        return "your chat"
    return role.title or str(role.chat_id)


def _saved_at(row: ChannelSecuritySettings | None):
    """When the chat's policy was last saved; None when it has none."""
    return row.wizard_completed_at if row is not None else None


def _preset_keyboard() -> InlineKeyboardMarkup:
    """Preset selection keyboard."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Balanced (recommended)", callback_data="sec_preset_balanced")],
            [InlineKeyboardButton("Open", callback_data="sec_preset_open")],
            [InlineKeyboardButton("Strict", callback_data="sec_preset_strict")],
        ]
    )


def _preset_question_text() -> str:
    """Step 1: what each preset does, from the rule table."""
    return (
        f"Step 1 of {_TOTAL_STEPS}. How careful should I be?\n"
        "Everyone not listed below is let in. A banned account, a banned browser, or a "
        "banned device on the same network is always refused.\n\n"
        "Open\n"
        "Held for you: automated browsers and typing scripts.\n"
        "Let in with a note: a device like a banned one that no member has, a second "
        "account in one browser, a ban from another community, several warning signs "
        "together.\n\n"
        "Balanced (recommended)\n"
        "Held for you: a device like a banned one that no member has, a second account "
        "in one browser, a ban from another community, automated browsers, many warning "
        "signs together.\n"
        "Let in with a note: a common device like a banned one, a network used by "
        "someone banned this week, a few warning signs.\n\n"
        "Strict\n"
        "Held for you: any device like a banned one, a second account in one browser, "
        "a ban from another community, a network used by someone banned this week, "
        "automated browsers.\n"
        "Let in with a note: weaker warning signs added together.\n\n"
        "Tap one."
    )


def _network_mode_question_text() -> str:
    """Step 2: sharing bans."""
    return (
        f"Step 2 of {_TOTAL_STEPS}. Share your bans?\n"
        "If you share, other communities are warned when someone you banned asks to "
        "join them. You get their warnings either way.\n\n"
        "Tap one."
    )


def _social_question_text() -> str:
    """Step 3: name and username checks."""
    text = (
        f"Step 3 of {_TOTAL_STEPS}. Check names and usernames?\n"
        "I watch for names that pose as staff, such as 'Harbor Support'."
    )
    if has_profile_list():
        text += (
            "\nA ✓ on a type means I hold people who are listed for it, for you to decide. "
            "Tap a type to change it."
        )
    return f"{text}\n\nTap Continue when done."


def _automation_question_text() -> str:
    """Step 4: automated browsers and typing scripts."""
    return (
        f"Step 4 of {_TOTAL_STEPS}. Automated browsers and typing scripts\n"
        "I hold them, and you decide each one.\n\n"
        "Tap Continue."
    )


def _network_mode_keyboard() -> InlineKeyboardMarkup:
    """Ban sharing keyboard."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Share my bans (recommended)", callback_data="sec_net_read_write"
                )
            ],
            [InlineKeyboardButton("Keep my bans private", callback_data="sec_net_read")],
        ]
    )


def _social_keyboard(
    *, profiling: bool, external: bool, instant: set[str]
) -> InlineKeyboardMarkup:
    """Profile checks, plus the choices the operator's sources make meaningful."""
    prof_label = "Name checks: ON" if profiling else "Name checks: OFF"
    rows = [[InlineKeyboardButton(prof_label, callback_data="sec_soc_toggle_prof")]]
    if profiling and get_settings().social_api_url.strip():
        ext_label = "Outside risk service: ON" if external else "Outside risk service: OFF"
        rows.append([InlineKeyboardButton(ext_label, callback_data="sec_soc_toggle_ext")])
    if profiling and has_profile_list():
        for category in _INSTANT_CHOICES:
            mark = "✓ " if category.value in instant else ""
            label = category.value.replace("_", " ").title()
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{mark}{label}", callback_data=f"sec_ib_{category.value}"
                    )
                ]
            )
    rows.append([InlineKeyboardButton("Continue", callback_data="sec_soc_done")])
    return InlineKeyboardMarkup(rows)


def _automation_keyboard() -> InlineKeyboardMarkup:
    """Go on from the automation step: they are always held."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Continue", callback_data="sec_auto_pending")]]
    )


SECURITY_WIZARD_HANDLER_NAME = "security_wizard"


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
        WIZARD_FROM_SETUP_KEY,
        WIZARD_MESSAGE_KEY,
        WIZARD_TITLE_KEY,
        WIZARD_SAVED_AT_KEY,
    )


def _clear_wizard_user_data(context: ContextTypes.DEFAULT_TYPE) -> None:
    for key in _wizard_user_data_keys():
        context.user_data.pop(key, None)


def _preview_settings(context: ContextTypes.DEFAULT_TYPE) -> ChannelSecuritySettings:
    """Build a preview row from in-progress wizard answers."""
    channel_id = int(context.user_data[WIZARD_CHANNEL_KEY])
    preset = str(context.user_data[WIZARD_PRESET_KEY])
    evasion = str(context.user_data.get(WIZARD_EVASION_KEY, "high_only"))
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
    """Enter the wizard for a specific channel at the first question."""
    async with SessionLocal() as session:
        existing = await session.get(ChannelSecuritySettings, channel_id)
        role = await session.get(ChatRole, channel_id)
    if existing is not None:
        # Settings that are not asked keep their saved values.
        _load_wizard_user_data_from_row(context, existing)
    context.user_data[WIZARD_CHANNEL_KEY] = channel_id
    context.user_data[WIZARD_TITLE_KEY] = _chat_title(role)
    context.user_data[WIZARD_SAVED_AT_KEY] = _saved_at(existing)

    await _send_question(send, context, _preset_question_text(), _preset_keyboard())
    return WizardState.PRESET


def _security_wizard_conversation_key(update: Update) -> tuple[int, ...] | None:
    """ConversationHandler key for the private /security wizard."""
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user:
        return None
    return (chat.id, user.id)


def _set_security_wizard_state(
    context: ContextTypes.DEFAULT_TYPE, update: Update, state: int
) -> None:
    """Register an in-progress /security wizard so callback buttons keep working."""
    key = _security_wizard_conversation_key(update)
    if key is None or context.application is None:
        return
    for handler_group in context.application.handlers.values():
        for handler in handler_group:
            if (
                isinstance(handler, ConversationHandler)
                and handler.name == SECURITY_WIZARD_HANDLER_NAME
            ):
                handler._conversations[key] = state  # noqa: SLF001
                return


async def security_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Start /security wizard in a private chat."""
    if not update.message or not update.effective_chat:
        return ConversationHandler.END
    if update.effective_chat.type != ChatType.PRIVATE:
        await update.message.reply_text("Open a private chat with me and run /security again.")
        return ConversationHandler.END

    _clear_wizard_user_data(context)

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
        options.insert(0, (settings.channel_id, "your chat"))
    if not options:
        await update.message.reply_text("No protected chat is set up yet.")
        return ConversationHandler.END

    admin_options = [
        (cid, title)
        for cid, title in options
        if await is_channel_admin(update, cid, remembered=True)
    ]
    if not admin_options:
        await update.message.reply_text("Only administrators can configure security.")
        return ConversationHandler.END

    if len(admin_options) == 1:
        return await _begin_wizard(update.message.reply_text, context, admin_options[0][0])

    await update.message.reply_text(
        "Which chat's security policy do you want to configure?\n"
        "Tap one of the buttons below:",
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
    await answer_callback(query)
    try:
        channel_id = int(query.data.removeprefix("sec_chan_"))
    except ValueError:
        return ConversationHandler.END
    if not await is_channel_admin(update, channel_id):
        if query.message:
            await query.message.reply_text("Only administrators can configure security.")
        return ConversationHandler.END
    if not query.message:
        return ConversationHandler.END
    return await _begin_wizard(query.message.reply_text, context, channel_id)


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


def _load_wizard_user_data_from_row(
    context: ContextTypes.DEFAULT_TYPE, row: ChannelSecuritySettings
) -> None:
    """Hydrate wizard answers from a saved channel policy row."""
    context.user_data[WIZARD_CHANNEL_KEY] = row.channel_id
    context.user_data[WIZARD_PRESET_KEY] = row.security_preset
    context.user_data[WIZARD_EVASION_KEY] = _evasion_mode_from_row(row)
    context.user_data[WIZARD_OPS_KEY] = row.admin_ops_chat_id
    context.user_data[WIZARD_NETWORK_MODE_KEY] = row.network_registry_mode
    context.user_data[WIZARD_NET_CATEGORIES_KEY] = set(
        row.network_auto_reject_categories or DEFAULT_NETWORK_AUTO_REJECT
    )
    context.user_data[WIZARD_INSTANT_BAN_KEY] = set(
        row.instant_ban_categories or DEFAULT_INSTANT_BAN_CATEGORIES
    )
    context.user_data[WIZARD_SOCIAL_PROFILING_KEY] = bool(row.social_profiling_enabled)
    context.user_data[WIZARD_SOCIAL_EXTERNAL_KEY] = bool(row.social_external_api_enabled)
    context.user_data[WIZARD_AUTOMATION_MODE_KEY] = (
        row.automation_flag_mode or get_settings().default_automation_flag_mode
    )
    context.user_data[WIZARD_AI_THRESHOLD_KEY] = (
        row.ai_pending_score_threshold
        if row.ai_pending_score_threshold is not None
        else get_settings().default_ai_pending_score_threshold
    )


async def _finish_setup_edit_if_needed(
    query,
    context: ContextTypes.DEFAULT_TYPE,
) -> int | None:
    """After a single /setup policy edit, jump straight to confirmation."""
    if not context.user_data.get(WIZARD_FROM_SETUP_KEY):
        return None
    context.user_data.pop(WIZARD_FROM_SETUP_KEY, None)
    return await _show_confirm(query, context)


def _wizard_step_markup(step: int, context: ContextTypes.DEFAULT_TYPE):
    """Keyboard for one wizard step when editing from /setup."""
    if step == 1:
        return _preset_keyboard()
    if step == 2:
        return _network_mode_keyboard()
    if step == 3:
        return _current_social_keyboard(context)
    return _automation_keyboard()


def _current_social_keyboard(context: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    """Profile-check keyboard for the answers so far."""
    return _social_keyboard(
        profiling=bool(context.user_data.get(WIZARD_SOCIAL_PROFILING_KEY, True)),
        external=bool(context.user_data.get(WIZARD_SOCIAL_EXTERNAL_KEY, False)),
        instant=set(
            context.user_data.get(WIZARD_INSTANT_BAN_KEY, DEFAULT_INSTANT_BAN_CATEGORIES)
        ),
    )


def _wizard_step_text(step: int) -> str:
    """Question text for one wizard step."""
    texts = {
        1: _preset_question_text,
        2: _network_mode_question_text,
        3: _social_question_text,
        4: _automation_question_text,
    }
    return texts[step]()


def _wizard_step_state(step: int) -> WizardState:
    """Conversation state for one wizard step."""
    mapping = {
        1: WizardState.PRESET,
        2: WizardState.NETWORK_MODE,
        3: WizardState.SOCIAL,
        4: WizardState.AUTOMATION,
    }
    return mapping[step]


async def begin_policy_edit_from_setup(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    channel_id: int,
    step: int,
) -> None:
    """Open one /security question from the /setup dashboard."""
    query = update.callback_query
    if not query or not query.message:
        return
    if step not in SETUP_POLICY_STEP_LABELS:
        return
    if not await is_channel_admin(update, channel_id):
        await query.message.reply_text("Only administrators can configure security.")
        return

    async with SessionLocal() as session:
        row = await session.get(ChannelSecuritySettings, channel_id)
        role = await session.get(ChatRole, channel_id)
    if row is None or row.wizard_completed_at is None:
        await query.message.reply_text(
            "Security policy is not configured yet. Finish the setup prompts first."
        )
        return
    # Automation is always held: a Strict chat is only told so.
    if step == 4 and row.security_preset == "strict":
        await query.message.reply_text(
            f'"{_chat_title(role)}": automated browsers and typing scripts are held for you '
            "to decide, at every level. There is nothing to choose here."
        )
        return

    _clear_wizard_user_data(context)
    _load_wizard_user_data_from_row(context, row)
    context.user_data[WIZARD_FROM_SETUP_KEY] = True
    context.user_data[WIZARD_TITLE_KEY] = _chat_title(role)
    context.user_data[WIZARD_SAVED_AT_KEY] = _saved_at(row)

    label = SETUP_POLICY_STEP_LABELS[step]
    await _send_question(
        query.message.reply_text,
        context,
        f"Change: {label}\n\n{_wizard_step_text(step)}",
        _wizard_step_markup(step, context),
    )
    _set_security_wizard_state(context, update, _wizard_step_state(step))


async def on_setup_policy_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """View or edit security policy from the /setup dashboard."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await answer_callback(query)
    if query.message.chat.type != ChatType.PRIVATE:
        return

    data = query.data
    if data.startswith("setup_wizard_"):
        try:
            channel_id = int(data.removeprefix("setup_wizard_"))
        except ValueError:
            return
        if not await is_channel_admin(update, channel_id):
            await query.message.reply_text("Only administrators can configure security.")
            return
        async with SessionLocal() as session:
            role = await session.get(ChatRole, channel_id)
        if not role or role.role != ROLE_CHANNEL:
            await query.message.reply_text("That install was not found.")
            return
        _clear_wizard_user_data(context)
        state = await _begin_wizard(query.message.reply_text, context, channel_id)
        _set_security_wizard_state(context, update, state)
        return
    if data.startswith("setup_pv_"):
        try:
            channel_id = int(data.removeprefix("setup_pv_"))
        except ValueError:
            return
        if not await is_channel_admin(update, channel_id):
            await query.message.reply_text("Only administrators can view security policy.")
            return
        async with SessionLocal() as session:
            row = await session.get(ChannelSecuritySettings, channel_id)
            role = await session.get(ChatRole, channel_id)
        if row is None or row.wizard_completed_at is None:
            await query.message.reply_text("Security policy is not configured yet.")
            return
        # The dashboard has one button per chat, so the answer says which one it is.
        await query.message.reply_text(
            f'"{_chat_title(role)}"\n{format_policy_summary(row)}'
        )
        return

    if data.startswith("setup_ed_"):
        body = data.removeprefix("setup_ed_")
        step_str, _, channel_part = body.partition("_")
        try:
            step = int(step_str)
            channel_id = int(channel_part)
        except ValueError:
            return
        await begin_policy_edit_from_setup(
            update, context, channel_id=channel_id, step=step
        )


async def preset_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    """Handle preset callback."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await answer_callback(query)
    if await is_old_question(query, context):
        return None
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END
    preset = query.data.removeprefix("sec_preset_")
    context.user_data[WIZARD_PRESET_KEY] = preset
    finished = await _finish_setup_edit_if_needed(query, context)
    if finished is not None:
        return finished
    await query.edit_message_text(
        _network_mode_question_text(),
        reply_markup=_network_mode_keyboard(),
    )
    return WizardState.NETWORK_MODE


async def network_mode_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    """Handle the ban sharing answer."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await answer_callback(query)
    if await is_old_question(query, context):
        return None
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END
    mode = query.data.removeprefix("sec_net_")
    context.user_data[WIZARD_NETWORK_MODE_KEY] = mode
    finished = await _finish_setup_edit_if_needed(query, context)
    if finished is not None:
        return finished
    await query.edit_message_text(
        _social_question_text(),
        reply_markup=_current_social_keyboard(context),
    )
    return WizardState.SOCIAL


async def social_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    """Toggle profile checks and held types, or move on."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await answer_callback(query)
    if await is_old_question(query, context):
        return None
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END

    if query.data != "sec_soc_done":
        if query.data == "sec_soc_toggle_prof":
            profiling = bool(context.user_data.get(WIZARD_SOCIAL_PROFILING_KEY, True))
            context.user_data[WIZARD_SOCIAL_PROFILING_KEY] = not profiling
        elif query.data == "sec_soc_toggle_ext":
            external = bool(context.user_data.get(WIZARD_SOCIAL_EXTERNAL_KEY, False))
            context.user_data[WIZARD_SOCIAL_EXTERNAL_KEY] = not external
        else:
            selected = set(
                context.user_data.get(WIZARD_INSTANT_BAN_KEY, DEFAULT_INSTANT_BAN_CATEGORIES)
            )
            selected ^= {query.data.removeprefix("sec_ib_")}
            context.user_data[WIZARD_INSTANT_BAN_KEY] = selected
        await query.edit_message_text(
            _social_question_text(),
            reply_markup=_current_social_keyboard(context),
        )
        return WizardState.SOCIAL

    finished = await _finish_setup_edit_if_needed(query, context)
    if finished is not None:
        return finished
    # A Strict chat skips the automation step.
    if context.user_data.get(WIZARD_PRESET_KEY) == "strict":
        return await _show_confirm(query, context)
    await query.edit_message_text(
        _automation_question_text(),
        reply_markup=_automation_keyboard(),
    )
    return WizardState.AUTOMATION


async def _show_confirm(query, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Last step: the answers, with Confirm and Start over."""
    summary = format_policy_summary(_preview_settings(context))
    title = context.user_data.get(WIZARD_TITLE_KEY)
    heading = f"Check your answers for {title}." if title else "Check your answers."
    await query.edit_message_text(
        f"Step {_TOTAL_STEPS} of {_TOTAL_STEPS}. {heading}\n\n{summary}\n\n"
        "Tap Confirm to save.",
        reply_markup=_confirm_keyboard(),
    )
    return WizardState.CONFIRM


async def automation_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    """Handle the automation answer and show confirmation."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await answer_callback(query)
    if await is_old_question(query, context):
        return None
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END

    mode = query.data.removeprefix("sec_auto_")
    context.user_data[WIZARD_AUTOMATION_MODE_KEY] = mode
    finished = await _finish_setup_edit_if_needed(query, context)
    if finished is not None:
        return finished
    return await _show_confirm(query, context)


async def confirm_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    """Confirm or restart the wizard."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await answer_callback(query)
    if await is_old_question(query, context):
        return None
    if not await _guard_wizard_admin(update, context):
        return ConversationHandler.END
    if query.data == "sec_confirm_restart":
        # The same message asks the first question again, about the same chat.
        kept = {
            key: context.user_data[key]
            for key in (
                WIZARD_CHANNEL_KEY,
                WIZARD_MESSAGE_KEY,
                WIZARD_TITLE_KEY,
                WIZARD_SAVED_AT_KEY,
            )
            if key in context.user_data
        }
        _clear_wizard_user_data(context)
        async with SessionLocal() as session:
            existing = await session.get(ChannelSecuritySettings, kept[WIZARD_CHANNEL_KEY])
        if existing is not None:
            # Settings that are not asked keep their saved values.
            _load_wizard_user_data_from_row(context, existing)
        # After the reload, so that a change made meanwhile is still noticed at Confirm.
        context.user_data.update(kept)
        await query.edit_message_text(
            _preset_question_text(),
            reply_markup=_preset_keyboard(),
        )
        return WizardState.PRESET

    channel_id = int(context.user_data[WIZARD_CHANNEL_KEY])
    preset = str(context.user_data[WIZARD_PRESET_KEY])
    evasion = str(context.user_data.get(WIZARD_EVASION_KEY, "high_only"))
    ops_chat_id = context.user_data.get(WIZARD_OPS_KEY)
    network_mode = str(context.user_data[WIZARD_NETWORK_MODE_KEY])
    categories = sorted(
        context.user_data.get(WIZARD_NET_CATEGORIES_KEY, DEFAULT_NETWORK_AUTO_REJECT)
    )
    instant = sorted(
        context.user_data.get(WIZARD_INSTANT_BAN_KEY, DEFAULT_INSTANT_BAN_CATEGORIES)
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

    async with SessionLocal() as session:
        existing = await session.get(ChannelSecuritySettings, channel_id)
        # The answers include a copy of the settings as they were when the question was asked.
        if WIZARD_SAVED_AT_KEY in context.user_data and (
            _saved_at(existing) != context.user_data[WIZARD_SAVED_AT_KEY]
        ):
            await query.edit_message_text(
                "These settings were changed while this was open. Nothing was saved. "
                "Send /setup to see them, then change them again."
            )
            _clear_wizard_user_data(context)
            return ConversationHandler.END
        first_time = existing is None or existing.wizard_completed_at is None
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
    await record_action(
        Action.SETTINGS_CHANGED,
        channel_id=channel_id,
        reason=f"Level: {preset.title()}",
        **admin_actor(query.from_user),
    )

    await query.edit_message_text(
        "Security settings saved. They apply to new join requests. "
        "Send /setup to see or change them."
    )
    _clear_wizard_user_data(context)
    if first_time and query.message:
        await _finish_setup(query.message, context, channel_id)
    return ConversationHandler.END


async def _finish_setup(message, context: ContextTypes.DEFAULT_TYPE, channel_id: int) -> None:
    """End of first setup for a chat that has no link yet. Never blocks the save."""
    try:
        async with SessionLocal() as session:
            row = await session.get(ChatRole, channel_id)
        # A registered chat got its link when Protect this chat was tapped.
        if row is not None:
            return
        await send_share_link(context.bot, message.reply_text, channel_id, "your chat")
    except Exception as exc:  # noqa: BLE001 — /setup offers the link again
        logger.warning("Could not send the invite link for %s: %s", channel_id, exc)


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
            WizardState.PRESET: [
                CallbackQueryHandler(preset_selected, pattern=r"^sec_preset_"),
            ],
            WizardState.NETWORK_MODE: [
                CallbackQueryHandler(network_mode_selected, pattern=r"^sec_net_"),
            ],
            WizardState.SOCIAL: [
                CallbackQueryHandler(social_selected, pattern=r"^sec_(soc|ib)_"),
            ],
            WizardState.AUTOMATION: [
                CallbackQueryHandler(automation_selected, pattern=r"^sec_auto_"),
            ],
            WizardState.CONFIRM: [
                CallbackQueryHandler(confirm_selected, pattern=r"^sec_confirm_"),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", security_cancel),
            CommandHandler("security", security_command),
        ],
        name="security_wizard",
        persistent=False,
    )
